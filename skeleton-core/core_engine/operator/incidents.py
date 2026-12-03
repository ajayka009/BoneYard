"""Operator Incident resolution: `incident.retry` and `incident.cancel` (Requirement 24; design
"ControlService and Operator controls", D18 A).

Both handlers run under the ControlService's control lock (the caller holds it) and are logged
with the Operator session, the Incident id, the previous status, and the Clock time.

- `retry(incident_id)`: accepted only from `NEEDS_OPERATOR` or `AGENT_TIMEOUT`. The
  `IncidentRetry` mutation sets `IN_PROGRESS` when the Incident has a Holding_Unit and `OPEN`
  otherwise, and writes a `RETRY` ledger entry (Rejection_Streak 0), in one update. A `RETRY`
  trigger is then queued, so a reasoning cycle starts within 1 s, subject to the
  Cycle_Rate_Limit (24.1, 26.10).
- `cancel(incident_id, reason)`: accepted only for an Open_Incident with a reason of 1-200
  characters that is not only whitespace. Any reasoning cycle whose Concerned_Incident is this
  Incident is ended first, without publishing its pending Tool_Calls; then the
  `IncidentCancel` mutation sets `CANCELLED` with the reason, session, and Clock time together
  with the app effects (24.4, 24.5). No Unit command is published and no Unit state changes.
  `__sector_complete__` for the Incident's Sector is then submitted through the Policy_Gate and
  Command_Publisher (the SystemActionScheduler), so the wayside LED turns green (24.6).

Every other attempt is `BAD_ARGUMENT` naming the identifier, status, or reason; it changes
nothing and starts no cycle (24.2, 24.7). No control sets `COMPLETE` (24.8). The operator token
in `HARDWARE` is checked by the Dashboard server before a control reaches this module (24.9).
"""

from __future__ import annotations

from typing import Protocol

import structlog

from core_engine.actions.models import ReasonCode
from core_engine.agent.triggers import HoldingUnitResolver, retry_trigger
from core_engine.clock import Clock
from core_engine.world_state.graph import (
    IncidentCancel,
    IncidentRetry,
    WorldStateGraph,
    cancel_reason_error,
)
from core_engine.world_state.models import IncidentStatus
from core_engine.world_state.predicates import is_open
from core_engine.world_state.reducer import Trigger
from ui_components.server import ControlOutcome

__all__ = ["IncidentCycles", "IncidentHandlers", "RETRYABLE", "SectorCompleter"]

_log = structlog.get_logger(__name__)

RETRYABLE = frozenset({IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT})


class IncidentCycles(Protocol):
    """The part of the CycleRunner Incident resolution needs."""

    def enqueue(self, trigger: Trigger) -> None: ...

    async def cancel_for_incident(self, incident_id: str, reason: str = "incident_cancel") -> None: ...


class _SystemOutcome(Protocol):
    @property
    def published(self) -> bool: ...

    reason_code: ReasonCode
    message: str


class SectorCompleter(Protocol):
    """The part of the SystemActionScheduler Incident_Cancel needs."""

    async def request_sector_complete(
        self, sector: str = "D2", *, incident_id: str | None = None, session: str | None = None
    ) -> _SystemOutcome: ...


def _bad(message: str) -> ControlOutcome:
    return ControlOutcome(False, ReasonCode.BAD_ARGUMENT, message)


class IncidentHandlers:
    def __init__(
        self,
        world: WorldStateGraph,
        clock: Clock,
        *,
        cycles: IncidentCycles | None = None,
        system_actions: SectorCompleter | None = None,
        holding_unit: HoldingUnitResolver | None = None,
    ) -> None:
        self._world = world
        self._clock = clock
        self._cycles = cycles
        self._system_actions = system_actions
        self._holding_unit = holding_unit

    async def retry(self, incident_id: object, session: str) -> ControlOutcome:
        if not isinstance(incident_id, str) or not incident_id:
            return _bad("incident_id is missing")
        incident = self._world.current().incidents.get(incident_id)
        if incident is None:
            return _bad(f"incident_id {incident_id!r} is not a known Incident")
        if incident.status not in RETRYABLE:
            return _bad(
                f"{incident_id} is {incident.status}; retry needs NEEDS_OPERATOR or AGENT_TIMEOUT"
            )
        r = await self._world.submit(IncidentRetry(incident_id, session, self._holding_unit))
        if not r.ok:
            return _bad(r.error or f"retry of {incident_id} refused")
        new = r.snapshot.incidents[incident_id]
        _log.info(
            "incident_retry",
            incident_id=incident_id,
            previous=str(incident.status),
            status=str(new.status),
            session=session,
            at=self._clock.now(),
        )
        if self._cycles is not None:
            self._cycles.enqueue(retry_trigger(incident_id, self._clock.now()))
        else:
            _log.warning("incident_retry_no_cycle_runner", incident_id=incident_id)
        return ControlOutcome(
            True, ReasonCode.ACCEPTED, f"{incident_id} retried ({incident.status} -> {new.status})"
        )

    async def cancel(self, incident_id: object, reason: object, session: str) -> ControlOutcome:
        if not isinstance(incident_id, str) or not incident_id:
            return _bad("incident_id is missing")
        incident = self._world.current().incidents.get(incident_id)
        if incident is None:
            return _bad(f"incident_id {incident_id!r} is not a known Incident")
        if not is_open(incident):
            return _bad(f"{incident_id} is {incident.status}; only an Open_Incident can be cancelled")
        problem = cancel_reason_error(reason)
        if problem is not None:
            return _bad(problem)
        assert isinstance(reason, str)

        # 24.6: end the cycle concerning this Incident before the status changes, so none of
        # its pending Tool_Calls is published.
        if self._cycles is not None:
            await self._cycles.cancel_for_incident(incident_id, "incident_cancel")
        r = await self._world.submit(IncidentCancel(incident_id, reason, session))
        if not r.ok:
            return _bad(r.error or f"cancel of {incident_id} refused")
        _log.info(
            "incident_cancelled",
            incident_id=incident_id,
            previous=str(incident.status),
            reason=reason,
            session=session,
            at=self._clock.now(),
        )

        # 24.6: the wayside LED turns green and a new alert can be raised.
        sector = incident.sector
        if self._system_actions is None:
            _log.warning("incident_cancel_no_system_actions", incident_id=incident_id)
            return ControlOutcome(True, ReasonCode.ACCEPTED, f"{incident_id} cancelled")
        out = await self._system_actions.request_sector_complete(
            sector, incident_id=incident_id, session=session
        )
        if not out.published:
            _log.warning(
                "incident_cancel_complete_not_published",
                incident_id=incident_id,
                sector=sector,
                reason_code=str(out.reason_code),
                message=out.message,
            )
            return ControlOutcome(
                True,
                ReasonCode.ACCEPTED,
                f"{incident_id} cancelled; wayside COMPLETE to {sector} not published "
                f"({out.reason_code})",
            )
        return ControlOutcome(
            True, ReasonCode.ACCEPTED, f"{incident_id} cancelled; COMPLETE sent to {sector}"
        )
