"""Unit tests for the Dashboard formatting helpers, view models, and DashboardHub (task 10.2).

Property tests 35-37 are tasks 10.6-10.8; these are example and edge-case tests.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import SectorAlert
from core_engine.agent.fallback import AgentMode, EngineStatus, ModeReason
from core_engine.agent.graph import TraceItem
from core_engine.settings import RunMode
from core_engine.world_state.graph import ApplySectorAlert, WorldStateGraph
from core_engine.world_state.models import (
    AgentTimeoutCause,
    Incident,
    IncidentStatus,
    LockReason,
    RecoveryCause,
    RecoveryPending,
    UnitStatus,
    WorldSnapshot,
    initial_snapshot,
)
from ui_components.formatting import block_color, flight_level_badge, is_bingo, mmss
from ui_components.hub import DashboardHub, HubConfig, diff_views
from ui_components.protocol import (
    DeltaMessage,
    EngineStatusMessage,
    HelloMessage,
    SnapshotMessage,
    TickMessage,
    TraceMessage,
)
from ui_components.viewmodels import HALT_LATCHED_BADGE, build_controls, build_view

ALIASES = {"unit1": "Loco-01", "unit2": "Loco-02"}
LLM_STATUS = EngineStatus(AgentMode.LLM, ModeReason.LLM_CONFIGURED, 0.0)


def _snap(version: int = 1, **unit_updates: dict) -> WorldSnapshot:
    s = initial_snapshot()
    units = dict(s.units)
    for uid, upd in unit_updates.items():
        units[uid] = units[uid].model_copy(update=upd)
    return s.model_copy(update={"version": version, "units": units})


def _incident(iid: str, status: IncidentStatus, at: float = 1.0, **kw) -> Incident:
    return Incident(incident_id=iid, sector="D2", trigger="SHORT", created_at=at, status=status, **kw)


# --- formatting ---------------------------------------------------------------------


def test_mmss() -> None:
    assert mmss(0) == "00:00"
    assert mmss(59) == "00:59"
    assert mmss(60) == "01:00"
    assert mmss(3599) == "59:59"
    assert mmss(3665) == "61:05"  # minutes continue past 59
    assert mmss(6000) == "100:00"
    assert mmss(61.9) == "01:01"
    with pytest.raises(ValueError):
        mmss(-1)


def test_flight_level_badge() -> None:
    assert flight_level_badge(None) == "GND"
    assert flight_level_badge(150) == "FL150"
    assert flight_level_badge(300) == "FL300"
    assert flight_level_badge(200) == "FL200"
    assert flight_level_badge(0) == "FL0"


def test_is_bingo_boundary() -> None:
    assert is_bingo(34, 35)
    assert not is_bingo(35, 35)
    assert not is_bingo(100)
    assert is_bingo(0)


def test_block_color_priority() -> None:
    assert block_color(locked=True, reserved=True) == "red"
    assert block_color(locked=True, reserved=False) == "red"
    assert block_color(locked=False, reserved=True) == "cyan"
    assert block_color(locked=False, reserved=False) == "emerald"


# --- view models --------------------------------------------------------------------


def test_map_view_contents() -> None:
    s = _snap(
        unit1={"flight_level_ft": 150, "stale": True, "battery_pct": 42, "edge": "A1_A2"},
    ).model_copy(update={"locked_edges": {"B2_C2": LockReason.FAULT_OBSTACLE}})
    v = build_view(s, 0.0, ALIASES)
    json.dumps(v)  # JSON-serializable
    assert len(v["nodes"]) == 16
    assert len(v["edges"]) == 24
    assert v["edges"]["B2_C2"] == {
        "a": "B2", "b": "C2", "locked": True, "lock_reason": "FAULT_OBSTACLE", "color": "red"
    }
    assert v["edges"]["A1_A2"]["locked"] is False and "color" not in v["edges"]["A1_A2"]
    u1, u2 = v["units"]["unit1"], v["units"]["unit2"]
    assert u1["alias"] == "Loco-01" and u1["stale"] is True and u1["battery_pct"] == 42
    assert u1["flight_level_ft"] == 150 and u1["edge"] == "A1_A2"
    assert "flight_level_ft" not in u2  # shown only when not null
    assert u1["badges"] == [] and u1["halt_latched"] is False


def test_incident_views_open_only_with_timeout_cause() -> None:
    s = _snap().model_copy(
        update={
            "incidents": {
                "I1": _incident("I1", IncidentStatus.COMPLETE),
                "I2": _incident(
                    "I2", IncidentStatus.AGENT_TIMEOUT, timeout_cause=AgentTimeoutCause.TOKEN_CAP
                ),
                "I3": _incident("I3", IncidentStatus.CANCELLED),
            }
        }
    )
    v = build_view(s, 0.0, ALIASES)
    assert list(v["incidents"]) == ["I2"]
    assert v["incidents"]["I2"]["status"] == "AGENT_TIMEOUT"
    assert v["incidents"]["I2"]["timeout_cause"] == "TOKEN_CAP"


def test_operator_controls() -> None:
    s = _snap(
        unit1={"status": UnitStatus.FAULTED, "halt_latch": True, "edge": "A1_A2"},
    ).model_copy(
        update={
            "incidents": {
                "I1": _incident("I1", IncidentStatus.NEEDS_OPERATOR),
                "I2": _incident("I2", IncidentStatus.COMPLETE),
            }
        }
    )
    c = build_controls(s, ALIASES)
    assert c["estop"]["type"] == "fleet.halt_all"
    assert [x["unit_id"] for x in c["unit_halt"]] == ["unit1", "unit2"]
    assert [x["unit_id"] for x in c["unit_recover"]] == ["unit1"]
    assert [x["unit_id"] for x in c["unit_release"]] == ["unit1"]
    assert c["release_all"] is None
    assert [x["incident_id"] for x in c["incident_cancel"]] == ["I1"]
    assert c["incident_cancel"][0]["requires_reason"] is True
    assert [x["incident_id"] for x in c["incident_retry"]] == ["I1"]
    assert build_controls(s, ALIASES, release_all_shown=True)["release_all"]["type"] == (
        "fleet.release_all"
    )
    v = build_view(s, 0.0, ALIASES)
    assert v["units"]["unit1"]["badges"] == [HALT_LATCHED_BADGE]


def test_in_progress_incident_has_cancel_but_no_retry() -> None:
    s = _snap().model_copy(update={"incidents": {"I1": _incident("I1", IncidentStatus.IN_PROGRESS)}})
    c = build_controls(s, ALIASES)
    assert len(c["incident_cancel"]) == 1 and c["incident_retry"] == []


def test_unit_restore_control_for_every_awaiting_restore_unit() -> None:
    s = _snap(unit2={"status": UnitStatus.AWAITING_RESTORE, "node": "C3"})
    c = build_controls(s, ALIASES)
    assert c["unit_restore"] == [
        {
            "type": "op.restore_unit",
            "label": "Restore Loco-02 at C3",
            "enabled": True,
            "unit_id": "unit2",
            "node": "C3",
        }
    ]
    assert build_controls(_snap(), ALIASES)["unit_restore"] == []


def test_placed_obstacles_mark_their_edges() -> None:
    v = build_view(_snap(), 0.0, ALIASES, placed_obstacles=frozenset({"B2_C2"}))
    assert v["edges"]["B2_C2"]["obstacle"] is True
    assert "obstacle" not in v["edges"]["A1_A2"]
    assert build_view(_snap(), 0.0, ALIASES)["edges"]["B2_C2"].get("obstacle") is None
    json.dumps(v)  # still plain JSON


def _pending(timed_out: bool, causes: set[RecoveryCause], blocker: str | None = "unit2",
             blocker_status: UnitStatus | None = UnitStatus.OFFLINE) -> RecoveryPending:
    return RecoveryPending(
        far_node="C2",
        blocking_unit=blocker,
        blocking_status=blocker_status,
        causes=frozenset(causes),
        since=5.0,
        timed_out=timed_out,
    )


def test_recovery_pending_badge_and_timeout_options() -> None:
    rp = _pending(True, {RecoveryCause.BLOCKED_FAR_NODE, RecoveryCause.HALT_LATCHED})
    s = _snap(
        unit1={"status": UnitStatus.FAULTED, "edge": "B2_C2", "node": "B2",
               "halt_latch": True, "recovery_pending": rp, "last_recover_rejection": "r-1"},
        unit2={"status": UnitStatus.OFFLINE, "node": "C2"},
    ).model_copy(update={"incidents": {"I1": _incident("I1", IncidentStatus.IN_PROGRESS)}})
    holding = lambda snap, inc: "unit1"  # noqa: E731
    v = build_view(s, 0.0, ALIASES, holding_unit=holding)
    badge = v["units"]["unit1"]["recovery_pending"]
    assert badge["causes"] == ["BLOCKED_FAR_NODE", "HALT_LATCHED"]
    assert badge["blocking_unit"] == "unit2" and badge["blocking_alias"] == "Loco-02"
    assert badge["blocking_status"] == "OFFLINE" and badge["marker"] == "RECOVERY_TIMEOUT"
    assert v["units"]["unit1"]["last_recover_rejection"] == "r-1"
    opts = v["controls"]["recovery_options"]["unit1"]
    types = [o["type"] for o in opts]
    assert types == ["op.restore_unit", "unit.halt", "incident.cancel", "unit.release"]
    assert opts[0]["enabled"] is False  # Restore_Unit enabled only in AWAITING_RESTORE
    assert opts[2]["incident_id"] == "I1"

    s2 = s.model_copy(
        update={"units": {**s.units, "unit2": s.units["unit2"].model_copy(
            update={"status": UnitStatus.AWAITING_RESTORE})}}
    )
    opts2 = build_controls(s2, ALIASES, holding_unit=holding)["recovery_options"]["unit1"]
    assert opts2[0]["enabled"] is True


def test_recovery_options_only_when_timed_out_and_blocker_idle() -> None:
    rp = _pending(False, {RecoveryCause.BLOCKED_FAR_NODE}, blocker_status=UnitStatus.IDLE)
    s = _snap(unit1={"status": UnitStatus.FAULTED, "edge": "B2_C2", "recovery_pending": rp},
              unit2={"node": "C2"})
    assert build_controls(s, ALIASES)["recovery_options"] == {}
    s = _snap(unit1={"status": UnitStatus.FAULTED, "edge": "B2_C2",
                     "recovery_pending": rp.model_copy(update={"timed_out": True})},
              unit2={"node": "C2"})
    opts = build_controls(s, ALIASES)["recovery_options"]["unit1"]
    assert [o["type"] for o in opts] == ["unit.halt"]  # no restore, no incident, no release


def test_app_viewmodel_included() -> None:
    v = build_view(_snap(), 7.0, ALIASES, app_viewmodel=lambda s, now: {"now": now, "s": {3, 1}})
    assert v["app"] == {"now": 7.0, "s": [1, 3]}


def test_sim_killed_flag_defaults_false_and_follows_killed_units() -> None:
    s = _snap()
    v = build_view(s, 0.0, ALIASES)
    assert v["units"]["unit1"]["sim_killed"] is False
    assert v["units"]["unit2"]["sim_killed"] is False
    v = build_view(s, 0.0, ALIASES, killed_units=frozenset({"unit2"}))
    assert v["units"]["unit2"]["sim_killed"] is True
    assert v["units"]["unit1"]["sim_killed"] is False
    json.dumps(v)  # still plain JSON


async def test_hub_reads_killed_units_on_each_rebuild() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    killed = {"unit1"}
    hub = _hub(world, clock, killed_units=lambda: frozenset(killed))
    assert hub.view["units"]["unit1"]["sim_killed"] is True
    killed.clear()  # the simulator reconnected the Unit
    hub.refresh(_snap(1))
    assert hub.view["units"]["unit1"]["sim_killed"] is False
    await world.aclose()


# --- diff ---------------------------------------------------------------------------


def test_diff_views() -> None:
    old = {"a": 1, "b": {"x": 1, "y": 2}, "c": [1, 2]}
    new = {"a": 1, "b": {"x": 5}, "c": [1, 3], "d": True}
    ch = {(c.path, json.dumps(c.value)) for c in diff_views(old, new)}
    assert ch == {
        (("b", "x"), "5"),
        (("b", "y"), "null"),
        (("c",), "[1, 3]"),
        (("d",), "true"),
    }
    assert diff_views(old, old) == []


# --- hub ----------------------------------------------------------------------------


def _hub(world: WorldStateGraph, clock: FakeClock, **kw) -> DashboardHub:
    cfg = HubConfig(app="TestApp", run_mode=RunMode.SIM, aliases=ALIASES,
                    theme_url="/app/theme.css", panels=("/app/panels.js",))
    return DashboardHub(world, clock, cfg, engine_status=LLM_STATUS, **kw)


async def test_hub_connect_sends_hello_snapshot_and_trace_replay() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    hub = _hub(world, clock)
    hub.trace_sink(TraceItem("model_text", 0.0, None, {"text": "hi"}))
    s = hub.connect("s1")
    msgs = s.drain()
    assert isinstance(msgs[0], HelloMessage) and msgs[0].app == "TestApp"
    assert msgs[0].engine_status.agent_mode is AgentMode.LLM
    assert isinstance(msgs[1], SnapshotMessage) and len(msgs[1].view["edges"]) == 24
    assert isinstance(msgs[2], TraceMessage) and msgs[2].entry.data == {"text": "hi"}
    await world.aclose()


async def test_hub_pushes_delta_on_commit() -> None:
    clock = FakeClock(10.0)
    world = WorldStateGraph(clock)
    hub = _hub(world, clock)
    hub.start()
    s1, s2 = hub.connect("s1"), hub.connect("s2")
    s1.drain(), s2.drain()
    await world.submit(ApplySectorAlert(SectorAlert(sector="D2", trigger="SHORT", ts_ms=1), 10.0))
    for _ in range(5):
        await asyncio.sleep(0)
    for sess in (s1, s2):
        deltas = [m for m in sess.drain() if isinstance(m, DeltaMessage)]
        assert len(deltas) == 1
        paths = {c.path[0] for c in deltas[0].changes}
        assert "incidents" in paths and "controls" in paths
    inc = next(iter(hub.view["incidents"].values()))
    assert inc["status"] == "OPEN"
    await hub.aclose()
    await world.aclose()


async def test_hub_ignores_older_snapshot_and_unchanged_view() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    hub = _hub(world, clock)
    s = hub.connect("s")
    s.drain()
    hub.refresh(_snap(version=5, unit1={"battery_pct": 50}))
    hub.refresh(_snap(version=3, unit1={"battery_pct": 10}))  # older: ignored
    hub.refresh(_snap(version=6, unit1={"battery_pct": 50}))  # same view: no delta
    deltas = [m for m in s.drain() if isinstance(m, DeltaMessage)]
    assert len(deltas) == 1 and deltas[0].version == 5
    assert hub.view["units"]["unit1"]["battery_pct"] == 50
    await world.aclose()


async def test_hub_engine_status_broadcast() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    hub = _hub(world, clock)
    s1, s2 = hub.connect("a"), hub.connect("b")
    s1.drain(), s2.drain()
    st = EngineStatus(AgentMode.SCRIPTED_FALLBACK, ModeReason.NO_LLM_CONFIGURED, 1.0)
    hub.on_engine_status(st)
    for sess in (s1, s2):
        (m,) = sess.drain()
        assert isinstance(m, EngineStatusMessage)
        assert m.engine_status.agent_mode is AgentMode.SCRIPTED_FALLBACK
    assert hub.snapshot_message().engine_status.reason is ModeReason.NO_LLM_CONFIGURED
    await world.aclose()


async def test_hub_trace_ring_buffer_order_and_halt_entry() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    hub = _hub(world, clock, trace_buffer_size=3)
    for i in range(4):
        hub.trace_sink(TraceItem("model_text", float(i), None, {"text": str(i)}))
    e = hub.emit_halt("unit2", "sess-1", "r-000040")
    assert e.kind == "halt" and e.data == {"unit_id": "unit2", "session": "sess-1",
                                           "command_id": "r-000040"}
    seqs = [t.seq for t in hub.trace_buffer]
    assert seqs == sorted(seqs) and len(seqs) == 3 and seqs[-1] == e.seq
    replay = [m.entry.seq for m in hub.connect("x").drain() if isinstance(m, TraceMessage)]
    assert replay == seqs
    await world.aclose()


async def test_hub_derives_recovery_pending_trace() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    hub = _hub(world, clock)
    s = hub.connect("s")
    s.drain()
    rp = _pending(False, {RecoveryCause.BLOCKED_FAR_NODE}, blocker_status=UnitStatus.IDLE)
    faulted = {"status": UnitStatus.FAULTED, "edge": "B2_C2"}
    hub.refresh(_snap(1, unit1={**faulted, "recovery_pending": rp}))
    hub.refresh(_snap(2, unit1={**faulted, "recovery_pending": rp.model_copy(
        update={"blocking_status": UnitStatus.MOVING})}))
    hub.refresh(_snap(3, unit1={**faulted, "recovery_pending": rp.model_copy(
        update={"blocking_status": UnitStatus.MOVING, "timed_out": True})}))
    hub.refresh(_snap(4, unit1={**faulted, "last_recover_rejection": "r-9"}))
    entries = [m.entry for m in s.drain() if isinstance(m, TraceMessage)]
    assert [(e.kind, e.data.get("change")) for e in entries] == [
        ("recovery_pending", "CREATED"),
        ("recovery_pending", "UPDATED"),
        ("recovery_pending", "TIMED_OUT"),
        ("recovery_pending", "REMOVED"),
        ("recover_rejected", None),
    ]
    assert entries[1].data["blocking_status"] == "MOVING"
    await world.aclose()


async def test_hub_release_all_shown_until_no_latch() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    hub = _hub(world, clock)
    assert hub.view["controls"]["release_all"] is None
    hub.note_halt_all_accepted(_snap(1, unit1={"halt_latch": True}, unit2={"halt_latch": True}))
    assert hub.view["controls"]["release_all"]["type"] == "fleet.release_all"
    hub.refresh(_snap(2, unit1={"halt_latch": True}))
    assert hub.view["controls"]["release_all"] is not None
    hub.refresh(_snap(3))
    assert hub.view["controls"]["release_all"] is None
    hub.refresh(_snap(4, unit1={"halt_latch": True}))  # a single unit.halt: not shown again
    assert hub.view["controls"]["release_all"] is None
    await world.aclose()


async def test_hub_tick_refreshes_clock_values() -> None:
    clock = FakeClock(0.0)
    world = WorldStateGraph(clock)
    hub = _hub(world, clock, app_viewmodel=lambda s, now: {"stopwatch": mmss(now)})
    hub.start()
    s = hub.connect("s")
    s.drain()
    await clock.advance_and_settle(1.0)
    msgs = s.drain()
    ticks = [m for m in msgs if isinstance(m, TickMessage)]
    deltas = [m for m in msgs if isinstance(m, DeltaMessage)]
    assert ticks and ticks[-1].now == 1.0
    assert any(c.path == ("app", "stopwatch") and c.value == "00:01"
               for d in deltas for c in d.changes)
    await hub.aclose()
    await world.aclose()


async def test_hub_app_viewmodel_failure_keeps_last_value() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    calls = {"n": 0}

    def vm(s, now):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("boom")
        return {"x": 1}

    hub = _hub(world, clock, app_viewmodel=vm)
    hub.refresh(_snap(1))
    assert hub.view["app"] == {"x": 1}
    await world.aclose()


async def test_hub_app_error_flag_follows_app_viewmodel_failures() -> None:
    clock = FakeClock()
    world = WorldStateGraph(clock)
    calls = {"n": 0}

    def vm(s, now):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return {"x": calls["n"]}

    hub = _hub(world, clock, app_viewmodel=vm)
    assert hub.view["app"] == {"x": 1} and hub.view["app_error"] is False
    hub.refresh(_snap(1))
    assert hub.view["app"] == {"x": 1}  # last good app view kept
    assert hub.view["app_error"] is True
    hub.refresh(_snap(2))
    assert hub.view["app"] == {"x": 3} and hub.view["app_error"] is False
    await world.aclose()
