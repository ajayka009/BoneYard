"""Foreman trigger detection and the FIFO TriggerQueue (Requirements 4.1, 4.9).

Trigger sources (4.1):

- raised by World_State_Graph commits (`WorldStateGraph.subscribe_triggers()`): `NEW_INCIDENT`,
  `FAULT_OBSTACLE`, `STATUS_OFFLINE`, `POSITION_LOST`, `ROUTE_COMPLETE`, `RECOVERED`, `HALTED`,
  `CMD_REJECTED` (only for a command of an approved action), and `STALE`;
- `BATTERY_THRESHOLD`, detected here by `BatteryThresholdDetector` from committed snapshots when
  a Unit's battery falls from at or above an app-registered threshold to below it;
- `RECOVERY_BLOCKED` (10.9, raised by the RecoveryCoordinator) and `UNIT_RELEASED` (25.10,
  25.11, raised by the Unit_Release controls), built with the constructors below;
- the internal `UNIT_AVAILABLE` (4.7 watcher) and `RETRY` (24.1 Incident_Retry).

`concerned_incident` resolves the Concerned_Incident of a trigger (glossary). It is a pure
function of the trigger, the snapshot, the Command_Publisher's
`command_id -> (action_id, incident_id)` record, and an optional Holding_Unit resolver. The
Holding_Unit is app state (the App 1 Custody_Unit, the App 2 Overwatch_Station's assigned Unit),
so the core takes it as a callable instead of reading extension state.

This module does not start cycles, keep the Rejection_Streak, or apply the stuck-Incident rule;
that is the CycleRunner's job (task 7.4).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Final, Protocol

from core_engine.world_state.models import Incident, WorldSnapshot
from core_engine.world_state.predicates import is_open
from core_engine.world_state.reducer import Trigger, TriggerKind

__all__ = [
    "FOREMAN_TRIGGER_KINDS",
    "INCIDENT_TRIGGER_KINDS",
    "UNIT_TRIGGER_KINDS",
    "BatteryThresholdDetector",
    "CommandIndexLike",
    "HoldingUnitResolver",
    "Trigger",
    "TriggerKind",
    "TriggerQueue",
    "battery_crossings",
    "battery_trigger",
    "concerned_incident",
    "is_foreman_trigger",
    "recovery_blocked_trigger",
    "retry_trigger",
    "unit_available_trigger",
    "unit_released_trigger",
]

UNIT_TRIGGER_KINDS: Final[frozenset[str]] = frozenset(
    {
        "FAULT_OBSTACLE",
        "STATUS_OFFLINE",
        "POSITION_LOST",
        "ROUTE_COMPLETE",
        "RECOVERED",
        "HALTED",
        "CMD_REJECTED",
        "STALE",
        "BATTERY_THRESHOLD",
        "RECOVERY_BLOCKED",
        "UNIT_RELEASED",
    }
)
"""Triggers about a Unit; their Concerned_Incident is found through the Unit or its command."""

INCIDENT_TRIGGER_KINDS: Final[frozenset[str]] = frozenset({"NEW_INCIDENT", "RETRY", "UNIT_AVAILABLE"})
"""Triggers that name their Incident directly in `incident_id`."""

FOREMAN_TRIGGER_KINDS: Final[frozenset[str]] = UNIT_TRIGGER_KINDS | INCIDENT_TRIGGER_KINDS


class _CommandRecordLike(Protocol):
    @property
    def incident_id(self) -> str | None: ...


CommandIndexLike = Mapping[str, _CommandRecordLike]
"""The Command_Publisher's `command_index` (`command_id -> CommandRecord`)."""

HoldingUnitResolver = Callable[[WorldSnapshot, Incident], "str | None"]
"""Returns the Holding_Unit of an Incident in a snapshot, or None (app-provided)."""


# --- trigger constructors -----------------------------------------------------


def battery_trigger(unit_id: str, threshold: int, at: float) -> Trigger:
    return Trigger("BATTERY_THRESHOLD", at, unit_id=unit_id, threshold=threshold)


def recovery_blocked_trigger(unit_id: str, at: float, *, node: str | None = None) -> Trigger:
    """`RECOVERY_BLOCKED` for the faulted Unit; `node` is the blocked far Node (10.9)."""
    return Trigger("RECOVERY_BLOCKED", at, unit_id=unit_id, node=node)


def unit_released_trigger(unit_id: str, at: float) -> Trigger:
    return Trigger("UNIT_RELEASED", at, unit_id=unit_id)


def unit_available_trigger(incident_id: str, at: float, *, unit_id: str | None = None) -> Trigger:
    """Internal trigger of the `WAITING_FOR_UNIT` watcher (4.7)."""
    return Trigger("UNIT_AVAILABLE", at, unit_id=unit_id, incident_id=incident_id)


def retry_trigger(incident_id: str, at: float) -> Trigger:
    """Internal trigger enqueued by a successful Incident_Retry (24.1)."""
    return Trigger("RETRY", at, incident_id=incident_id)


def is_foreman_trigger(trigger: Trigger, command_index: CommandIndexLike | None = None) -> bool:
    """True when `trigger` starts a reasoning cycle under 4.1.

    A `CMD_REJECTED` counts only for a command of an approved action. When `command_index` is
    given, its command id must be in the index; the reducer already raises `CMD_REJECTED` only
    for known commands, so this is a second check.
    """
    if trigger.kind not in FOREMAN_TRIGGER_KINDS:
        return False
    if trigger.kind == "CMD_REJECTED":
        if trigger.command_id is None:
            return False
        if command_index is not None and trigger.command_id not in command_index:
            return False
    if trigger.kind in UNIT_TRIGGER_KINDS and trigger.unit_id is None:
        return False
    if trigger.kind in INCIDENT_TRIGGER_KINDS and trigger.incident_id is None:
        return False
    return True


# --- battery threshold detection ---------------------------------------------


def battery_crossings(previous: int, current: int, thresholds: Iterable[int]) -> tuple[int, ...]:
    """Thresholds T, in descending order, with `previous >= T > current` (downward crossing)."""
    return tuple(sorted({t for t in thresholds if previous >= t > current}, reverse=True))


class BatteryThresholdDetector:
    """Emits `BATTERY_THRESHOLD` triggers from a stream of committed snapshots (4.1).

    The first snapshot observed sets each Unit's baseline and emits nothing. After that, a
    trigger is emitted for threshold T exactly when a Unit's battery moves from `>= T` to `< T`
    between two observed snapshots. Rises (for example a reset to 100%) emit nothing.
    """

    def __init__(self, thresholds: Sequence[int]) -> None:
        bad = [t for t in thresholds if isinstance(t, bool) or not isinstance(t, int) or not 0 <= t <= 100]
        if bad:
            raise ValueError(f"battery thresholds must be integers 0-100, got {bad!r}")
        self._thresholds: tuple[int, ...] = tuple(sorted(set(thresholds)))
        self._last: dict[str, int] = {}

    @property
    def thresholds(self) -> tuple[int, ...]:
        return self._thresholds

    def observe(self, snapshot: WorldSnapshot, at: float) -> list[Trigger]:
        out: list[Trigger] = []
        for unit_id in sorted(snapshot.units):
            level = snapshot.units[unit_id].battery_pct
            prev = self._last.get(unit_id)
            self._last[unit_id] = level
            if prev is None:
                continue
            out.extend(battery_trigger(unit_id, t, at) for t in battery_crossings(prev, level, self._thresholds))
        return out


# --- Concerned_Incident -------------------------------------------------------


def _open_incident(snapshot: WorldSnapshot, incident_id: str | None) -> Incident | None:
    if incident_id is None:
        return None
    incident = snapshot.incidents.get(incident_id)
    return incident if incident is not None and is_open(incident) else None


def concerned_incident(
    trigger: Trigger,
    snapshot: WorldSnapshot,
    command_index: CommandIndexLike | None = None,
    *,
    holding_unit: HoldingUnitResolver | None = None,
) -> str | None:
    """The Concerned_Incident id of `trigger` in `snapshot`, or None.

    - `NEW_INCIDENT`: the Incident the alert created, if it is in the snapshot.
    - `RETRY`, `UNIT_AVAILABLE`: the named Incident, while it is an Open_Incident.
    - Unit triggers: the Open_Incident for which the event's command was issued (looked up by
      `command_id` in `command_index`); otherwise the Open_Incident whose Holding_Unit is the
      trigger's Unit, per `holding_unit` (earliest-created first); otherwise None.

    A `COMPLETE` or `CANCELLED` Incident is never returned for a Unit or internal trigger.
    """
    kind = trigger.kind
    if kind == "NEW_INCIDENT":
        return trigger.incident_id if trigger.incident_id in snapshot.incidents else None
    if kind in ("RETRY", "UNIT_AVAILABLE"):
        found = _open_incident(snapshot, trigger.incident_id)
        return found.incident_id if found is not None else None
    if kind not in UNIT_TRIGGER_KINDS or trigger.unit_id is None:
        return None

    if trigger.command_id is not None and command_index is not None:
        record = command_index.get(trigger.command_id)
        found = _open_incident(snapshot, record.incident_id if record is not None else None)
        if found is not None:
            return found.incident_id

    if holding_unit is not None:
        for incident in sorted(snapshot.incidents.values(), key=lambda i: (i.created_at, i.incident_id)):
            if is_open(incident) and holding_unit(snapshot, incident) == trigger.unit_id:
                return incident.incident_id
    return None


# --- TriggerQueue -------------------------------------------------------------


class TriggerQueue:
    """FIFO queue of Foreman triggers (4.9). Triggers are kept in arrival order and never
    dropped; `peek` lets the CycleRunner keep the head queued while it waits (26.10)."""

    def __init__(self) -> None:
        self._items: deque[Trigger] = deque()
        self._nonempty = asyncio.Event()

    def __len__(self) -> int:
        return len(self._items)

    def __bool__(self) -> bool:
        return bool(self._items)

    def __iter__(self) -> Iterator[Trigger]:
        return iter(tuple(self._items))

    def put(self, trigger: Trigger) -> None:
        self._items.append(trigger)
        self._nonempty.set()

    def put_front(self, trigger: Trigger) -> None:
        """Queue `trigger` ahead of the others. Used to re-run a trigger that arrived before
        every queued one (the fallback switch, 26.6), so arrival order is kept."""
        self._items.appendleft(trigger)
        self._nonempty.set()

    def put_many(self, triggers: Iterable[Trigger]) -> None:
        for t in triggers:
            self.put(t)

    def peek(self) -> Trigger | None:
        return self._items[0] if self._items else None

    def pop_nowait(self) -> Trigger:
        """Remove and return the head; raises `IndexError` when empty."""
        item = self._items.popleft()
        if not self._items:
            self._nonempty.clear()
        return item

    async def wait_nonempty(self) -> None:
        while not self._items:
            self._nonempty.clear()
            await self._nonempty.wait()

    async def get(self) -> Trigger:
        """Wait for and remove the head trigger."""
        await self.wait_nonempty()
        return self.pop_nowait()

    def snapshot(self) -> tuple[Trigger, ...]:
        return tuple(self._items)
