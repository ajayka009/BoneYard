"""DashboardHub: fans World_State_Graph changes, trace items, and engine status out to every
Dashboard session (design "Dashboard server and ui_components", Requirements 13.2, 13.3, 13.7,
26.11).

- On each committed snapshot the hub rebuilds the view model and sends a `delta` with only the
  changed paths to every session, immediately (target 100 ms, budget 500 ms, 13.2).
- Trace items (Foreman model text, Tool_Calls, Validation_Results; `HALT` entries;
  Recovery_Pending changes and `RECOVER` rejections) get one sequence number each, are kept in a
  ring buffer of the last 500 items, and are replayed to new sessions in emission order (13.3).
  Recovery_Pending and `RECOVER`-rejection entries are derived from snapshot changes, so no
  component has to remember to report them (10.10, 10.13).
- `engine_status` is broadcast to every session on each agent-mode change (26.11).
- With the shared Demo_Scenario_Runner attached (`attach_scenarios`), `hello` and `snapshot`
  carry its catalogue in registration order and its current Scenario_Status (22.13), and every
  status change or step start is sent as `scenario_status` to every session, in order (22.14,
  22.17). A session that connects while changes are still queued skips those it already saw in
  its `hello`, so its last received status always equals the runner's.
- A 1 Hz `tick` carries the Core Clock value; the view model is rebuilt at the same time so
  Clock-derived app values (App 2 stopwatches) refresh at least once per second (19.4, 19.7).

The hub holds no transport: each session is a queue of `ServerMessage` objects that the
WebSocket server (task 10.3) drains. `hello_message()` and `snapshot_message()` build the
connect-time messages; `connect()` queues hello, snapshot, and the trace replay.
"""

from __future__ import annotations

import asyncio
import itertools
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

import structlog

from core_engine.agent.fallback import EngineStatus
from core_engine.agent.graph import TraceItem
from core_engine.agent.triggers import HoldingUnitResolver
from core_engine.clock import Clock
from core_engine.settings import RunMode
from core_engine.world_state.graph import WorldStateGraph
from core_engine.world_state.models import RecoveryPending, WorldSnapshot
from ui_components.protocol import (
    DeltaChange,
    DeltaMessage,
    EngineStatusMessage,
    EngineStatusPayload,
    HaltTraceData,
    HelloMessage,
    IDLE_SCENARIO_STATUS,
    RecoveryPendingTraceData,
    ScenarioCatalogueEntry,
    ScenarioStatusMessage,
    ScenarioStatusPayload,
    SnapshotMessage,
    TickMessage,
    TraceEntry,
    TraceMessage,
    TraceResetMessage,
    trace_entry_from_item,
)
from ui_components.viewmodels import AppViewModel, build_view, to_jsonable

__all__ = [
    "TRACE_BUFFER_SIZE",
    "DashboardHub",
    "HubConfig",
    "HubSession",
    "ScenarioSource",
    "diff_views",
]

_log = structlog.get_logger(__name__)

TRACE_BUFFER_SIZE: Final = 500
TICK_PERIOD_S: Final = 1.0


@dataclass(frozen=True)
class HubConfig:
    """Static Dashboard facts sent in `hello`."""

    app: str
    run_mode: RunMode
    aliases: Mapping[str, str]
    theme_url: str | None = None
    panels: tuple[str, ...] = ()
    control_labels: Mapping[str, str] = field(default_factory=dict)
    # Demo_Scenario_Spec catalogue in registration order (22.13). Overridden by the attached
    # scenario source's `catalogue()` when one is attached.
    demo_scenarios: tuple[ScenarioCatalogueEntry, ...] = ()


class _StatusLike(Protocol):
    def to_dict(self) -> Mapping[str, Any]: ...


class ScenarioSource(Protocol):
    """The read side of `core_engine.scenarios.runner.DemoScenarioRunner` the hub uses."""

    def catalogue(self) -> Sequence[Any]: ...  # specs with `id`, `title`, `description`
    def status(self) -> _StatusLike: ...
    def subscribe_status(self) -> Any: ...  # async iterator of statuses; has `close()`


@dataclass
class HubSession:
    """One connected Dashboard session; the server drains `queue`."""

    session_id: str
    queue: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)
    # Scenario_Status changes already reflected in this session's `hello` but not yet fanned
    # out by the hub; they are skipped for this session so it never steps back to an older one.
    scenario_skip: int = 0

    def drain(self) -> list[Any]:
        """All queued messages, without waiting (tests and the server's send loop)."""
        out = []
        while not self.queue.empty():
            out.append(self.queue.get_nowait())
        return out


def diff_views(
    old: Any, new: Any, path: tuple[str | int, ...] = ()
) -> list[DeltaChange]:
    """Changed paths from `old` to `new`. Mappings are compared key by key; any other value
    (lists included) is replaced whole. A removed key is sent with value None."""
    if isinstance(old, Mapping) and isinstance(new, Mapping):
        changes: list[DeltaChange] = []
        for k in sorted(set(old) | set(new), key=str):
            if k not in new:
                changes.append(DeltaChange(path=(*path, k), value=None))
            elif k not in old:
                changes.append(DeltaChange(path=(*path, k), value=new[k]))
            else:
                changes.extend(diff_views(old[k], new[k], (*path, k)))
        return changes
    if old == new:
        return []
    return [DeltaChange(path=path, value=new)]


class DashboardHub:
    def __init__(
        self,
        world: WorldStateGraph,
        clock: Clock,
        config: HubConfig,
        *,
        engine_status: EngineStatus,
        holding_unit: HoldingUnitResolver | None = None,
        app_viewmodel: AppViewModel | None = None,
        trace_buffer_size: int = TRACE_BUFFER_SIZE,
        killed_units: Callable[[], frozenset[str]] | None = None,
        placed_obstacles: Callable[[], frozenset[str]] | None = None,
    ) -> None:
        self._world = world
        self._clock = clock
        self._config = config
        self._engine_status = engine_status
        self._holding_unit = holding_unit
        self._app_viewmodel = app_viewmodel
        # Simulated Units the Judge has killed; read on every view build (34.4). None outside SIM.
        self._killed_units = killed_units
        self._placed_obstacles = placed_obstacles
        self._sessions: dict[str, HubSession] = {}
        self._trace: deque[TraceEntry] = deque(maxlen=trace_buffer_size)
        self._trace_seq = itertools.count(1)
        self._release_all_shown = False
        self._app_view: Any = {}
        # True when the Active_App's view model raised on the last build; the last good `app`
        # view is kept, and the UI can show an error instead of a silently stale panel.
        self._app_view_error: bool = False
        snap = world.current()
        self._rendered_snapshot: WorldSnapshot = snap
        self._view: dict[str, Any] = self._build(snap, clock.now())
        self._tasks: list[asyncio.Task[None]] = []
        self._subscription: Any = None
        self._scenarios: ScenarioSource | None = None
        self._scenario_sub: Any = None
        self._catalogue: tuple[ScenarioCatalogueEntry, ...] = tuple(config.demo_scenarios)

    # --- sessions ------------------------------------------------------------------

    @property
    def sessions(self) -> Sequence[HubSession]:
        return tuple(self._sessions.values())

    def connect(self, session_id: str) -> HubSession:
        """Register a session (connect or reconnect) and queue `hello`, the full `snapshot`
        (replaces every displayed value, 13.7), and the trace replay in emission order."""
        session = HubSession(session_id)
        pending = getattr(self._scenario_sub, "pending", None)
        if callable(pending):
            session.scenario_skip = int(pending())  # hello already shows the latest status
        self._sessions[session_id] = session
        session.queue.put_nowait(self.hello_message())
        session.queue.put_nowait(self.snapshot_message())
        for entry in self._trace:
            session.queue.put_nowait(TraceMessage(entry=entry))
        return session

    def disconnect(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def send_to(self, session_id: str, message: Any) -> None:
        """Send one message to one session (for example a `control_result`, 13.9)."""
        session = self._sessions.get(session_id)
        if session is not None:
            session.queue.put_nowait(message)

    def broadcast(self, message: Any) -> None:
        for session in self._sessions.values():
            session.queue.put_nowait(message)

    # --- connect-time messages -----------------------------------------------------

    def _engine_payload(self) -> EngineStatusPayload:
        return EngineStatusPayload.from_status(self._engine_status)

    def hello_message(self) -> HelloMessage:
        c = self._config
        return HelloMessage(
            app=c.app,
            run_mode=c.run_mode,
            aliases=dict(c.aliases),
            theme_url=c.theme_url,
            panels=c.panels,
            engine_status=self._engine_payload(),
            control_labels=dict(c.control_labels),
            demo_scenarios=self._catalogue,
            scenario_status=self.scenario_status,
        )

    def snapshot_message(self) -> SnapshotMessage:
        return SnapshotMessage(
            version=self._rendered_snapshot.version,
            view=self._view,
            engine_status=self._engine_payload(),
            demo_scenarios=self._catalogue,
            scenario_status=self.scenario_status,
        )

    # --- demo scenarios ------------------------------------------------------------

    @property
    def demo_scenarios(self) -> tuple[ScenarioCatalogueEntry, ...]:
        return self._catalogue

    @property
    def scenario_status(self) -> ScenarioStatusPayload:
        """The shared runner's current Scenario_Status (`IDLE` without a runner, 22.19)."""
        source = self._scenarios
        if source is None:
            return IDLE_SCENARIO_STATUS
        return ScenarioStatusPayload.model_validate(dict(source.status().to_dict()))

    def attach_scenarios(self, source: ScenarioSource) -> None:
        """Use the shared Demo_Scenario_Runner for the catalogue in `hello`/`snapshot` (22.13)
        and fan each of its status changes and step starts out to every session (22.14)."""
        if self._scenarios is not None and self._scenarios is not source:
            raise RuntimeError("a scenario source is already attached")
        self._scenarios = source
        self._catalogue = tuple(ScenarioCatalogueEntry.from_spec(s) for s in source.catalogue())
        if self._tasks and self._scenario_sub is None:
            self._start_scenario_loop()

    def _start_scenario_loop(self) -> None:
        assert self._scenarios is not None
        self._scenario_sub = self._scenarios.subscribe_status()
        self._tasks.append(
            asyncio.get_running_loop().create_task(
                self._scenario_loop(self._scenario_sub), name="dashboard-hub-scenarios"
            )
        )

    def on_scenario_status(self, status: _StatusLike | ScenarioStatusPayload) -> None:
        """Broadcast one Scenario_Status to every session (22.14)."""
        payload = (
            status
            if isinstance(status, ScenarioStatusPayload)
            else ScenarioStatusPayload.model_validate(dict(status.to_dict()))
        )
        message = ScenarioStatusMessage(scenario_status=payload)
        for session in self._sessions.values():
            if session.scenario_skip > 0:
                session.scenario_skip -= 1
                continue
            session.queue.put_nowait(message)

    async def _scenario_loop(self, subscription: Any) -> None:
        async for status in subscription:
            try:
                self.on_scenario_status(status)
            except Exception:
                _log.exception("dashboard_scenario_status_failed")

    @property
    def view(self) -> Mapping[str, Any]:
        """The view model most recently sent."""
        return self._view

    @property
    def engine_status(self) -> EngineStatus:
        return self._engine_status

    @property
    def trace_buffer(self) -> Sequence[TraceEntry]:
        return tuple(self._trace)

    # --- view model ----------------------------------------------------------------

    def _build(self, snapshot: WorldSnapshot, now: float) -> dict[str, Any]:
        if self._release_all_shown and not any(u.halt_latch for u in snapshot.units.values()):
            self._release_all_shown = False  # shown until no Halt_Latch is set (25.16)
        app_vm = self._app_viewmodel
        if app_vm is not None:
            try:
                self._app_view = to_jsonable(dict(app_vm(snapshot, now)))
                self._app_view_error = False
            except Exception:
                self._app_view_error = True
                _log.exception("app_viewmodel_failed", version=snapshot.version)
                # keep the last good app view rather than drop the panels
        killed = self._killed_units() if self._killed_units is not None else frozenset()
        view = build_view(
            snapshot,
            now,
            self._config.aliases,
            release_all_shown=self._release_all_shown,
            holding_unit=self._holding_unit,
            app_viewmodel=(lambda s, n: self._app_view) if app_vm is not None else None,
            killed_units=killed,
            placed_obstacles=(
                self._placed_obstacles() if self._placed_obstacles is not None else frozenset()
            ),
        )
        view["app_error"] = self._app_view_error
        return view

    def refresh(self, snapshot: WorldSnapshot | None = None) -> None:
        """Rebuild the view model for `snapshot` (default: the current snapshot) and send a
        `delta` with the changed paths. Snapshots older than the last rendered one are ignored,
        so a late change notification cannot move the view backwards."""
        snap = snapshot if snapshot is not None else self._world.current()
        if snap.version < self._rendered_snapshot.version:
            return
        previous = self._rendered_snapshot
        view = self._build(snap, self._clock.now())
        changes = diff_views(self._view, view)
        self._view = view
        self._rendered_snapshot = snap
        if snap.version != previous.version:
            self._derive_trace(previous, snap)
        if changes:
            self.broadcast(DeltaMessage(version=snap.version, changes=tuple(changes)))

    def note_halt_all_accepted(self, snapshot: WorldSnapshot | None = None) -> None:
        """Show the "Release all" control in every session (25.16). Called by the E-Stop path
        after the `SetHaltLatch` commit (`snapshot` defaults to the current one), so the
        latches are already visible; the control is removed once no Halt_Latch is set."""
        self._release_all_shown = True
        self.refresh(snapshot if snapshot is not None else self._world.current())

    # --- trace ---------------------------------------------------------------------

    def _append_trace(self, entry: TraceEntry) -> TraceEntry:
        self._trace.append(entry)
        self.broadcast(TraceMessage(entry=entry))
        return entry

    def trace_sink(self, item: TraceItem) -> None:
        """`ForemanDeps.trace` sink: Foreman model text, Tool_Calls, and Validation_Results."""
        self._append_trace(trace_entry_from_item(item, next(self._trace_seq)))

    def clear_trace(self) -> None:
        """Drop the trace history and tell every session to clear its trace pane (12.7).

        Called after a successful simulation reset (Judge, new browser session, or the
        runner's step-1 reset). The sequence counter is deliberately not reset, so entries
        emitted afterwards keep increasing ``seq`` values.
        """
        self._trace.clear()
        self.broadcast(TraceResetMessage())

    def emit_halt(
        self,
        unit_id: str,
        session: str | None,
        command_id: str,
        incident_id: str | None = None,
    ) -> TraceEntry:
        """Trace entry for a published `HALT` (25.8)."""
        data = HaltTraceData(unit_id=unit_id, session=session, command_id=command_id)  # type: ignore[arg-type]
        return self._append_trace(
            TraceEntry(
                seq=next(self._trace_seq),
                kind="halt",
                at=self._clock.now(),
                incident_id=incident_id,
                data=data.model_dump(mode="json"),
            )
        )

    def _derive_trace(self, old: WorldSnapshot, new: WorldSnapshot) -> None:
        now = self._clock.now()
        for uid in sorted(new.units):
            before = old.units.get(uid)
            after = new.units[uid]
            rp_old = before.recovery_pending if before else None
            rp_new = after.recovery_pending
            change = _recovery_change(rp_old, rp_new)
            if change is not None:
                rp = rp_new if rp_new is not None else rp_old
                assert rp is not None
                data = RecoveryPendingTraceData(
                    unit_id=uid,  # type: ignore[arg-type]
                    change=change,
                    far_node=rp.far_node,
                    blocking_unit=rp.blocking_unit,
                    blocking_status=rp.blocking_status.value if rp.blocking_status else None,
                    causes=tuple(sorted(c.value for c in rp.causes)),
                )
                self._append_trace(
                    TraceEntry(
                        seq=next(self._trace_seq),
                        kind="recovery_pending",
                        at=now,
                        data=data.model_dump(mode="json"),
                    )
                )
            rej_old = before.last_recover_rejection if before else None
            rej_new = after.last_recover_rejection
            if rej_new is not None and rej_new != rej_old:
                self._append_trace(
                    TraceEntry(
                        seq=next(self._trace_seq),
                        kind="recover_rejected",
                        at=now,
                        data={"unit_id": uid, "command_id": rej_new},
                    )
                )

    # --- engine status -------------------------------------------------------------

    def on_engine_status(self, status: EngineStatus) -> None:
        """`CycleRunner(on_engine_status=...)` callback: broadcast to every session (26.11)."""
        self._engine_status = status
        self.broadcast(EngineStatusMessage(engine_status=self._engine_payload()))

    # --- tick ----------------------------------------------------------------------

    def tick(self) -> None:
        """Send the Core Clock value and refresh Clock-derived view values."""
        self.refresh(self._world.current())
        self.broadcast(TickMessage(now=self._clock.now()))

    # --- lifecycle -----------------------------------------------------------------

    def start(self) -> None:
        if self._tasks:
            return
        # Subscribe before the task first runs so no commit between now and then is missed.
        self._subscription = self._world.subscribe_changes()
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._change_loop(), name="dashboard-hub-changes"),
            loop.create_task(self._tick_loop(), name="dashboard-hub-tick"),
        ]
        if self._scenarios is not None:
            self._start_scenario_loop()

    async def _change_loop(self) -> None:
        async for change in self._subscription:
            try:
                self.refresh(change.snapshot)
            except Exception:
                _log.exception("dashboard_refresh_failed", version=change.version)

    async def _tick_loop(self) -> None:
        while True:
            await self._clock.sleep(TICK_PERIOD_S)
            try:
                self.tick()
            except Exception:
                _log.exception("dashboard_tick_failed")

    async def aclose(self) -> None:
        if self._subscription is not None:
            self._subscription.close()
        if self._scenario_sub is not None:
            self._scenario_sub.close()
            self._scenario_sub = None
        tasks, self._tasks = self._tasks, []
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass


def _recovery_change(
    old: RecoveryPending | None, new: RecoveryPending | None
) -> str | None:
    if old is None and new is None:
        return None
    if old is None:
        return "CREATED"
    if new is None:
        return "REMOVED"
    if new == old:
        return None
    if new.timed_out and not old.timed_out:
        return "TIMED_OUT"
    return "UPDATED"
