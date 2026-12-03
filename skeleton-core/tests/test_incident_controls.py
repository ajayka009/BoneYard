"""Tests for Incident_Retry and Incident_Cancel (task 11.5; Requirements 1.13, 24.1-24.3,
24.6-24.8).

The mutation tests drive the WorldStateGraph actor directly. The service tests run the full SIM
stack (InMemoryBroker, FakeClock, no LLM) through `ScenarioHarness`.
"""

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import BaseModel

from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scenario import ScenarioHarness
from core_engine.actions.models import ReasonCode
from core_engine.agent import streak
from core_engine.operator.controls import ControlService
from core_engine.settings import RunMode
from core_engine.world_state import graph as wsg
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.graph import WorldStateGraph
from core_engine.world_state.models import (
    AgentTimeoutCause,
    Incident,
    IncidentStatus,
    StreakEntry,
    WorldStateExtension,
    initial_snapshot,
)
from ui_components.protocol import CONTROL_MODELS
from ui_components.server import ControlSession

SIM = ControlSession("s1", RunMode.SIM, False)


class _Cancelled(BaseModel, frozen=True):
    ids: tuple[str, ...] = ()


class _CancelExt(WorldStateExtension):
    key: ClassVar[str] = "test.cancelled"
    state_model: ClassVar[type[BaseModel]] = _Cancelled

    def initial(self) -> BaseModel:
        return _Cancelled()

    def on_incident_cancel(self, draft: WorldDraft, incident_id: str) -> None:
        s = draft.ext(self.key)
        draft.set_ext(self.key, _Cancelled(ids=(*s.ids, incident_id)))  # type: ignore[attr-defined]


def _incident(iid: str, status: IncidentStatus, **extra: Any) -> Incident:
    return Incident(incident_id=iid, sector="D2", trigger="SHORT", created_at=0.0, status=status, **extra)


def _graph(*incidents: Incident) -> WorldStateGraph:
    ext = _CancelExt()
    snap = initial_snapshot([ext]).model_copy(update={"incidents": {i.incident_id: i for i in incidents}})
    return WorldStateGraph(FakeClock(), [ext], initial=snap)


_REJECTIONS = tuple(StreakEntry(kind="REJECTION", source="GATE", at=float(k)) for k in range(3))


# --- mutations --------------------------------------------------------------------------------


async def test_retry_sets_open_or_in_progress_and_restarts_the_streak() -> None:
    g = _graph(
        _incident("I1", IncidentStatus.NEEDS_OPERATOR, streak_log=_REJECTIONS),
        _incident("I2", IncidentStatus.AGENT_TIMEOUT, timeout_cause=AgentTimeoutCause.LLM_ERROR),
    )
    r1 = await g.submit(wsg.IncidentRetry("I1", "op-1"))
    assert r1.ok and r1.committed
    i1 = g.current().incidents["I1"]
    assert i1.status is IncidentStatus.OPEN  # no Holding_Unit
    assert streak.rejection_streak(i1.streak_log) == 0
    assert [e.kind for e in i1.streak_log] == ["RETRY"]
    assert any(
        l.event == "INCIDENT_RETRY" and l.fields["previous"] == "NEEDS_OPERATOR" and l.fields["session"] == "op-1"
        for l in r1.logs
    )

    r2 = await g.submit(wsg.IncidentRetry("I2", "op-1", holding_unit=lambda s, i: "unit2"))
    i2 = g.current().incidents["I2"]
    assert r2.ok and i2.status is IncidentStatus.IN_PROGRESS and i2.timeout_cause is None
    await g.aclose()


async def test_retry_refused_outside_needs_operator_and_agent_timeout() -> None:
    statuses = [s for s in IncidentStatus if s not in (IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT)]
    g = _graph(*(_incident(f"I-{s}", s) for s in statuses))
    before = g.current()
    for s in statuses:
        assert not (await g.submit(wsg.IncidentRetry(f"I-{s}", "op"))).ok, s
    assert not (await g.submit(wsg.IncidentRetry("nope", "op"))).ok
    assert g.current() is before
    await g.aclose()


async def test_cancel_sets_cancelled_with_record_and_runs_hooks_in_one_update() -> None:
    g = _graph(_incident("I1", IncidentStatus.IN_PROGRESS))
    units_before = g.current().units
    v0 = g.current().version
    r = await g.submit(wsg.IncidentCancel("I1", "Dock blocked", "op-7"))
    assert r.ok and r.committed and g.current().version == v0 + 1
    inc = g.current().incidents["I1"]
    assert inc.status is IncidentStatus.CANCELLED
    assert inc.cancellation is not None
    assert (inc.cancellation.reason, inc.cancellation.session) == ("Dock blocked", "op-7")
    assert g.current().ext["test.cancelled"].ids == ("I1",)  # type: ignore[attr-defined]
    assert g.current().units == units_before  # 24.6: no Unit change
    await g.aclose()


async def test_cancel_refusals_change_nothing_and_terminal_stays_terminal() -> None:
    g = _graph(
        _incident("C", IncidentStatus.COMPLETE),
        _incident("X", IncidentStatus.CANCELLED),
        _incident("O", IncidentStatus.OPEN),
    )
    before = g.current()
    for iid, reason in (("C", "r"), ("X", "r"), ("nope", "r"), ("O", ""), ("O", "   "), ("O", "x" * 201)):
        assert not (await g.submit(wsg.IncidentCancel(iid, reason, "op"))).ok, (iid, reason)
    # 1.13: no mutation changes a terminal Incident
    assert not (await g.submit(wsg.SetIncidentStatus("X", IncidentStatus.OPEN))).ok
    assert not (await g.submit(wsg.IncidentRetry("X", "op"))).ok
    assert g.current() is before
    assert (await g.submit(wsg.IncidentCancel("O", "x" * 200, "op"))).ok
    await g.aclose()


# --- ControlService through the full SIM stack --------------------------------------------


async def _raise_incident(h: ScenarioHarness) -> str:
    svc: ControlService = h.engine.controls
    await h.advance(1.0)
    out = await svc.handle(CONTROL_MODELS["sim.trigger_alert"](type="sim.trigger_alert", trigger="SHORT"), SIM)
    assert out.accepted
    await h.wait_until(lambda s: bool(s.incidents), what="incident created")
    return h.incidents()[-1].incident_id


async def test_retry_control_accepts_stuck_incident_and_queues_a_cycle() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        iid = await _raise_incident(h)
        await h.runner.wait_idle()

        not_stuck = await svc.retry_incident(iid, session="s1")
        assert not_stuck.reason_code is ReasonCode.BAD_ARGUMENT and iid in not_stuck.message
        unknown = await svc.retry_incident("INC-nope", session="s1")
        assert unknown.reason_code is ReasonCode.BAD_ARGUMENT and "INC-nope" in unknown.message

        assert (await h.world.submit(wsg.SetIncidentStatus(iid, IncidentStatus.NEEDS_OPERATOR))).ok
        cycles_before = len(h.runner.outcomes)
        out = await svc.retry_incident(iid, session="s1")
        assert out.accepted, out.message
        inc = h.snapshot().incidents[iid]
        assert inc.status in (IncidentStatus.OPEN, IncidentStatus.IN_PROGRESS, IncidentStatus.WAITING_FOR_UNIT)
        assert streak.rejection_streak(inc.streak_log) == 0
        await h.runner.wait_idle()
        assert len(h.runner.outcomes) > cycles_before  # the RETRY trigger started a cycle


async def test_cancel_control_sends_wayside_complete_and_no_unit_command() -> None:
    async with ScenarioHarness() as h:
        svc: ControlService = h.engine.controls
        iid = await _raise_incident(h)
        await h.runner.wait_idle()
        await h.wait_until(lambda s: h.simulator.wayside.led == "RED", what="LED red")
        units_before = h.snapshot().units
        unit_cmds_before = len(h.cmd_messages("fleet/units/+/cmd"))
        sector_cmds_before = len(h.cmd_messages("fleet/sectors/+/cmd"))

        bad = await svc.cancel_incident(iid, "   ", session="s1")
        assert bad.reason_code is ReasonCode.BAD_ARGUMENT and "reason" in bad.message

        out = await svc.cancel_incident(iid, "Dock blocked by maintenance crew", session="s1")
        assert out.accepted, out.message
        inc = h.snapshot().incidents[iid]
        assert inc.status is IncidentStatus.CANCELLED and inc.cancellation is not None
        assert len(h.cmd_messages("fleet/sectors/+/cmd")) == sector_cmds_before + 1
        assert len(h.cmd_messages("fleet/units/+/cmd")) == unit_cmds_before
        assert {u: (s.status, s.node, s.edge, s.flight_level_ft) for u, s in h.snapshot().units.items()} == {
            u: (s.status, s.node, s.edge, s.flight_level_ft) for u, s in units_before.items()
        }
        await h.wait_until(lambda s: h.simulator.wayside.led == "GREEN", what="LED green")

        again = await svc.cancel_incident(iid, "again", session="s1")
        assert again.reason_code is ReasonCode.BAD_ARGUMENT and "CANCELLED" in again.message

        # A new alert can be raised for the Sector (8.3, 8.4, 1.7).
        await svc.handle(CONTROL_MODELS["sim.trigger_alert"](type="sim.trigger_alert", trigger="LONG"), SIM)
        await h.wait_until(lambda s: len(s.incidents) == 2, what="second incident")
