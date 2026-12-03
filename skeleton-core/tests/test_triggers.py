"""Unit tests for Foreman trigger detection and the TriggerQueue (task 7.2, Req 4.1, 4.9)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from core_engine.agent.triggers import (
    FOREMAN_TRIGGER_KINDS,
    BatteryThresholdDetector,
    Trigger,
    TriggerQueue,
    battery_crossings,
    concerned_incident,
    is_foreman_trigger,
    recovery_blocked_trigger,
    retry_trigger,
    unit_available_trigger,
    unit_released_trigger,
)
from core_engine.world_state.models import Incident, IncidentStatus, WorldSnapshot, initial_snapshot


@dataclass(frozen=True)
class Rec:
    action_id: str
    incident_id: str | None


def _with_battery(s: WorldSnapshot, **levels: int) -> WorldSnapshot:
    units = dict(s.units)
    for uid, level in levels.items():
        units[uid] = units[uid].model_copy(update={"battery_pct": level})
    return s.model_copy(update={"units": units})


def _with_incidents(s: WorldSnapshot, *incidents: Incident) -> WorldSnapshot:
    return s.model_copy(update={"incidents": {i.incident_id: i for i in incidents}})


def _inc(iid: str, status: IncidentStatus = IncidentStatus.OPEN, at: float = 0.0) -> Incident:
    return Incident(incident_id=iid, sector="D2", trigger="SHORT", created_at=at, status=status)


# --- trigger kinds -------------------------------------------------------------


def test_all_req_4_1_sources_are_foreman_triggers() -> None:
    expected = {
        "NEW_INCIDENT", "FAULT_OBSTACLE", "STATUS_OFFLINE", "POSITION_LOST", "ROUTE_COMPLETE",
        "RECOVERED", "HALTED", "CMD_REJECTED", "RECOVERY_BLOCKED", "UNIT_RELEASED", "STALE",
        "BATTERY_THRESHOLD", "UNIT_AVAILABLE", "RETRY",
    }
    assert FOREMAN_TRIGGER_KINDS == expected


def test_constructors_build_valid_triggers() -> None:
    for t in (
        recovery_blocked_trigger("unit1", 1.0, node="C2"),
        unit_released_trigger("unit2", 2.0),
        unit_available_trigger("INC-x-1", 3.0),
        retry_trigger("INC-x-1", 4.0),
    ):
        assert is_foreman_trigger(t)


def test_cmd_rejected_counts_only_for_approved_commands() -> None:
    index = {"r-000001": Rec("a1", "INC-x-1")}
    known = Trigger("CMD_REJECTED", 0.0, unit_id="unit1", command_id="r-000001")
    unknown = Trigger("CMD_REJECTED", 0.0, unit_id="unit1", command_id="r-999999")
    assert is_foreman_trigger(known, index)
    assert not is_foreman_trigger(unknown, index)
    assert not is_foreman_trigger(Trigger("CMD_REJECTED", 0.0, unit_id="unit1"))


def test_unit_trigger_without_unit_is_not_a_trigger() -> None:
    assert not is_foreman_trigger(Trigger("STALE", 0.0))
    assert not is_foreman_trigger(Trigger("RETRY", 0.0))


# --- battery thresholds ----------------------------------------------------------


def test_battery_crossings_boundaries() -> None:
    assert battery_crossings(36, 35, [35]) == ()  # exactly 35 is not below
    assert battery_crossings(35, 34, [35]) == (35,)
    assert battery_crossings(34, 20, [35]) == ()  # already below
    assert battery_crossings(80, 10, [15, 35, 50]) == (50, 35, 15)
    assert battery_crossings(10, 80, [35]) == ()  # upward


def test_detector_emits_only_on_downward_crossings() -> None:
    det = BatteryThresholdDetector([35])
    s0 = initial_snapshot()
    assert det.observe(s0, 0.0) == []  # baseline
    assert det.observe(_with_battery(s0, unit1=40), 1.0) == []
    out = det.observe(_with_battery(s0, unit1=34), 2.0)
    assert out == [Trigger("BATTERY_THRESHOLD", 2.0, unit_id="unit1", threshold=35)]
    assert det.observe(_with_battery(s0, unit1=20), 3.0) == []
    assert det.observe(s0, 4.0) == []  # reset to 100
    assert len(det.observe(_with_battery(s0, unit1=30, unit2=0), 5.0)) == 2


def test_detector_without_thresholds_never_fires() -> None:
    det = BatteryThresholdDetector([])
    s0 = initial_snapshot()
    det.observe(s0, 0.0)
    assert det.observe(_with_battery(s0, unit1=0), 1.0) == []


@pytest.mark.parametrize("bad", [[-1], [101], [3.5], [True]])
def test_detector_rejects_bad_thresholds(bad: list) -> None:
    with pytest.raises(ValueError):
        BatteryThresholdDetector(bad)


# --- Concerned_Incident ------------------------------------------------------------


def test_new_incident_concerns_the_created_incident() -> None:
    s = _with_incidents(initial_snapshot(), _inc("INC-x-1"))
    assert concerned_incident(Trigger("NEW_INCIDENT", 0.0, incident_id="INC-x-1"), s) == "INC-x-1"
    assert concerned_incident(Trigger("NEW_INCIDENT", 0.0, incident_id="INC-x-9"), s) is None


def test_unit_trigger_uses_command_record() -> None:
    s = _with_incidents(initial_snapshot(), _inc("INC-x-1"))
    index = {"r-000001": Rec("a1", "INC-x-1"), "r-000002": Rec("a2", None)}
    t = Trigger("ROUTE_COMPLETE", 0.0, unit_id="unit2", command_id="r-000001", node="D2")
    assert concerned_incident(t, s, index) == "INC-x-1"
    t2 = Trigger("HALTED", 0.0, unit_id="unit2", command_id="r-000002")
    assert concerned_incident(t2, s, index) is None


def test_unit_trigger_uses_holding_unit() -> None:
    s = _with_incidents(initial_snapshot(), _inc("INC-x-1"))
    holder = lambda snap, inc: "unit1"  # noqa: E731
    t = Trigger("STATUS_OFFLINE", 0.0, unit_id="unit1")
    assert concerned_incident(t, s, {}, holding_unit=holder) == "INC-x-1"
    assert concerned_incident(Trigger("STALE", 0.0, unit_id="unit2"), s, {}, holding_unit=holder) is None
    assert concerned_incident(t, s, {}) is None  # no resolver: no Holding_Unit known


def test_terminal_incidents_are_never_concerned_for_unit_or_internal_triggers() -> None:
    s = _with_incidents(
        initial_snapshot(),
        _inc("INC-x-1", IncidentStatus.COMPLETE),
        _inc("INC-x-2", IncidentStatus.CANCELLED),
    )
    index = {"r-000001": Rec("a1", "INC-x-1")}
    holder = lambda snap, inc: "unit1"  # noqa: E731
    t = Trigger("CMD_REJECTED", 0.0, unit_id="unit1", command_id="r-000001")
    assert concerned_incident(t, s, index, holding_unit=holder) is None
    assert concerned_incident(retry_trigger("INC-x-1", 0.0), s) is None
    assert concerned_incident(unit_available_trigger("INC-x-2", 0.0), s) is None


def test_retry_and_unit_available_name_their_open_incident() -> None:
    s = _with_incidents(initial_snapshot(), _inc("INC-x-1", IncidentStatus.NEEDS_OPERATOR))
    assert concerned_incident(retry_trigger("INC-x-1", 0.0), s) == "INC-x-1"
    assert concerned_incident(unit_available_trigger("INC-x-1", 0.0), s) == "INC-x-1"


# --- TriggerQueue -----------------------------------------------------------------------


async def test_queue_is_fifo_and_peek_keeps_head() -> None:
    q = TriggerQueue()
    ts = [Trigger("STALE", float(i), unit_id="unit1") for i in range(5)]
    q.put_many(ts)
    assert q.peek() is ts[0] and len(q) == 5
    assert [await q.get() for _ in range(5)] == ts
    assert not q and q.peek() is None
    with pytest.raises(IndexError):
        q.pop_nowait()


async def test_queue_get_waits_for_put() -> None:
    q = TriggerQueue()
    task = asyncio.create_task(q.get())
    await asyncio.sleep(0)
    assert not task.done()
    t = retry_trigger("INC-x-1", 1.0)
    q.put(t)
    assert await asyncio.wait_for(task, 1.0) is t
