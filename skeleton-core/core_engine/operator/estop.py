"""Operator E-Stop, Unit_Recover, and Unit_Release controls (Requirement 25; design
"ControlService and Operator controls", D18 B).

- `unit.halt(u)` / `fleet.halt_all()`: the E-Stop fast path. It never takes the control lock
  and never waits for a running reasoning cycle, so a Judge reset holding the lock for up to 2 s
  cannot delay a `HALT` (25.1). It first commits `SetHaltLatch([u, ...])`, so the latch is set
  before any `HALT` is published (25.9), then submits one `__halt__(u)` system action per Unit
  through the Policy_Gate (`_decide_halt`, 5.13) and the Command_Publisher, which takes its
  `publish_lock` for `HALT` too but never refuses a `HALT` for a latch (5.17, 6.8). Target:
  published within 200 ms of receipt. Each published `HALT` gets a trace entry with the Unit,
  the Operator session, and the command id (25.8). An accepted `fleet.halt_all` shows the
  "Release all" control in every session after the latch commit (25.16).
- `unit.recover(u)`: submits `__recover__(u)` through the gate, validated like the automatic
  `RECOVER` of 10.3 (Halt_Latch, `FAULTED`, not Stale, Edge unlocked, far Node free). A gate
  rejection or publisher refusal returns its reason code and message; nothing is published (25.5).
- `unit.release(u)` / `fleet.release_all()`: one `ReleaseHaltLatch` update, no command, logged
  with the session, the Units, and the Clock time; one `UNIT_RELEASED` trigger per released Unit
  (25.10, 25.11). `fleet.release_all` with nothing latched is accepted and changes nothing;
  `unit.release` of an unlatched Unit is `BAD_ARGUMENT` (25.12).

Unknown or missing `unit_id`s are `BAD_ARGUMENT` with nothing published (25.3, 25.12). The
operator token in `HARDWARE` and the rate-limit exemption of the E-Stop controls are applied by
the Dashboard server before a control reaches this module (25.7, 25.13, 26.13).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any, Final, Protocol

import structlog

from core_engine.actions.builtins import HALT, RECOVER
from core_engine.actions.models import ReasonCode
from core_engine.clock import Clock
from core_engine.grid import HOME
from core_engine.world_state.graph import ReleaseHaltLatch, SetHaltLatch, WorldStateGraph
from core_engine.world_state.models import WorldSnapshot
from ui_components.server import ControlOutcome

__all__ = ["EStopHandlers", "HALT_BUDGET_S", "HaltTrace", "SystemSubmitter"]

_log = structlog.get_logger(__name__)

#: Requirement 25.1: `HALT` published within 200 ms of the control being received.
HALT_BUDGET_S: Final = 0.2

FLEET: Final = tuple(sorted(HOME))


class _SystemOutcome(Protocol):
    reason_code: ReasonCode
    message: str
    command_ids: tuple[str, ...]

    @property
    def published(self) -> bool: ...


class SystemSubmitter(Protocol):
    """The part of the SystemActionScheduler the E-Stop path needs (gate + publisher)."""

    async def submit(
        self,
        tool: str,
        args: Mapping[str, Any],
        *,
        incident_id: str | None = None,
        session: str | None = None,
    ) -> _SystemOutcome: ...


class HaltTrace(Protocol):
    """The part of the DashboardHub the E-Stop and reset paths need."""

    def emit_halt(
        self, unit_id: str, session: str | None, command_id: str, incident_id: str | None = None
    ) -> Any: ...

    def note_halt_all_accepted(self, snapshot: WorldSnapshot | None = None) -> None: ...

    def clear_trace(self) -> None: ...


def _bad(message: str) -> ControlOutcome:
    return ControlOutcome(False, ReasonCode.BAD_ARGUMENT, message)


def _unit_error(unit_id: object) -> str | None:
    if not isinstance(unit_id, str) or not unit_id:
        return "unit_id is missing"
    if unit_id not in HOME:
        return f"unit_id {unit_id!r} is not unit1 or unit2"
    return None


class EStopHandlers:
    def __init__(
        self,
        world: WorldStateGraph,
        clock: Clock,
        *,
        system_actions: SystemSubmitter | None = None,
        hub: HaltTrace | None = None,
    ) -> None:
        self._world = world
        self._clock = clock
        self._system = system_actions
        self._hub = hub

    # --- E-Stop fast path (no control lock) ------------------------------------------------

    async def halt(self, unit_id: object, session: str) -> ControlOutcome:
        """`unit.halt(unit_id)` (25.1)."""
        problem = _unit_error(unit_id)
        if problem is not None:
            return _bad(problem)
        return await self._halt((unit_id,), session, fleet=False)  # type: ignore[arg-type]

    async def halt_all(self, session: str) -> ControlOutcome:
        """`fleet.halt_all()` (25.2)."""
        return await self._halt(FLEET, session, fleet=True)

    async def _halt(self, unit_ids: tuple[str, ...], session: str, *, fleet: bool) -> ControlOutcome:
        received = self._clock.now()
        # 25.9: the latch is committed before any HALT is published.
        r = await self._world.submit(SetHaltLatch(unit_ids, session))  # type: ignore[arg-type]
        if not r.ok:
            return _bad(r.error or f"Halt_Latch for {', '.join(unit_ids)} refused")
        if fleet and self._hub is not None:
            try:
                self._hub.note_halt_all_accepted(self._world.current())
            except Exception:
                _log.exception("note_halt_all_failed")
        if self._system is None:
            _log.error("estop_no_system_actions", unit_ids=list(unit_ids), session=session)
            return ControlOutcome(
                False, ReasonCode.PUBLISH_FAILED, "Halt_Latch set; no command path to publish HALT"
            )
        sa = self._system
        outcomes = await asyncio.gather(
            *(sa.submit(HALT, {"unit_id": u}, session=session) for u in unit_ids)
        )
        elapsed = self._clock.now() - received
        published: list[str] = []
        failed: list[tuple[str, _SystemOutcome]] = []
        for unit, out in zip(unit_ids, outcomes, strict=True):
            if out.published and out.command_ids:
                command_id = out.command_ids[0]
                published.append(f"{unit} ({command_id})")
                if self._hub is not None:
                    try:
                        self._hub.emit_halt(unit, session, command_id)
                    except Exception:
                        _log.exception("emit_halt_failed", unit_id=unit)
            else:
                failed.append((unit, out))
        _log.info(
            "estop",
            unit_ids=list(unit_ids),
            session=session,
            published=published,
            failed=[(u, str(o.reason_code)) for u, o in failed],
            elapsed_s=elapsed,
            at=self._clock.now(),
        )
        if elapsed > HALT_BUDGET_S:
            _log.warning("estop_slow", elapsed_s=elapsed, budget_s=HALT_BUDGET_S)
        if failed:
            unit, out = failed[0]
            return ControlOutcome(
                False, out.reason_code, f"Halt_Latch set; HALT to {unit} not published: {out.message}"
            )
        return ControlOutcome(True, ReasonCode.ACCEPTED, "HALT published to " + ", ".join(published))

    # --- Unit_Recover and Unit_Release (under the control lock, held by the caller) ----------

    async def recover(self, unit_id: object, session: str) -> ControlOutcome:
        """`unit.recover(unit_id)` (25.5)."""
        problem = _unit_error(unit_id)
        if problem is not None:
            return _bad(problem)
        if self._system is None:
            return ControlOutcome(False, ReasonCode.PUBLISH_FAILED, "no command path to publish RECOVER")
        out = await self._system.submit(RECOVER, {"unit_id": unit_id}, session=session)
        _log.info(
            "unit_recover",
            unit_id=unit_id,
            session=session,
            reason_code=str(out.reason_code),
            at=self._clock.now(),
        )
        if not out.published:
            return ControlOutcome(False, out.reason_code, out.message)
        ids = ", ".join(out.command_ids)
        return ControlOutcome(True, ReasonCode.ACCEPTED, f"RECOVER published to {unit_id} ({ids})")

    async def release(self, unit_id: object, session: str) -> ControlOutcome:
        """`unit.release(unit_id)` (25.10, 25.12)."""
        problem = _unit_error(unit_id)
        if problem is not None:
            return _bad(problem)
        unit = self._world.current().units[unit_id]  # type: ignore[index]
        if not unit.halt_latch:
            return _bad(f"{unit_id} has no Halt_Latch set")
        return await self._release((unit_id,), session)  # type: ignore[arg-type]

    async def release_all(self, session: str) -> ControlOutcome:
        """`fleet.release_all()` (25.11)."""
        latched = tuple(u for u, s in sorted(self._world.current().units.items()) if s.halt_latch)
        if not latched:
            _log.info("halt_latch_release_all_noop", session=session, at=self._clock.now())
            return ControlOutcome(True, ReasonCode.ACCEPTED, "No Halt_Latch set; nothing to release")
        return await self._release(latched, session)

    async def _release(self, unit_ids: tuple[str, ...], session: str) -> ControlOutcome:
        r = await self._world.submit(ReleaseHaltLatch(unit_ids, session))  # type: ignore[arg-type]
        if not r.ok:
            return _bad(r.error or f"release of {', '.join(unit_ids)} refused")
        released = [u for u in unit_ids if not r.snapshot.units[u].halt_latch]  # type: ignore[index]
        _log.info("halt_latch_released", unit_ids=released, session=session, at=self._clock.now())
        return ControlOutcome(True, ReasonCode.ACCEPTED, "Halt_Latch released for " + ", ".join(released))
