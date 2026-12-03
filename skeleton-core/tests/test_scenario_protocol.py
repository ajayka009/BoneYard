"""Tests for the scenario messages of the Dashboard protocol, hub, and server (task 13.4;
Requirements 11.5, 11.7, 22.12, 22.13, 22.14, 22.17).

The end-to-end tests drive the real `/ws` handler through `ScenarioHarness` (InMemoryBroker,
FakeClock, no LLM).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scenario import ScenarioHarness
from boneyard_testkit.test_plugin import CoreTestPlugin
from core_engine.actions.models import ReasonCode
from core_engine.scenarios.actions import TriggerAlert
from core_engine.scenarios.spec import DemoScenarioSpec, RunStatus, ScenarioStatus, ScenarioStep
from core_engine.settings import BoneyardSettings, RunMode
from ui_components.protocol import (
    CONTROL_ALLOW_LIST,
    SIM_CONTROLS,
    ControlResultMessage,
    HelloMessage,
    ScenarioStatusMessage,
    ScenarioStatusPayload,
    SimCancelScenarioControl,
    SimRunScenarioControl,
    parse_control,
)
from ui_components.ratelimit import SessionRateLimiter
from ui_components.server import ControlPipeline, SessionState

ALERT = DemoScenarioSpec(
    id="alert_then_incident",
    title="Alert creates an Incident",
    description="Raise a SHORT alert and wait for the Incident.",
    steps=(
        ScenarioStep("Trigger D2 alert", action=TriggerAlert("SHORT")),
        ScenarioStep("Wait for the Incident", wait_for=lambda s: len(s.incidents) == 1),
    ),
)
NEVER = DemoScenarioSpec(
    id="never",
    title="Waits forever",
    description="Second step never holds.",
    steps=(ScenarioStep("Never holds", wait_for=lambda s: False, timeout_s=7200),),
)


def _plugin(settings: BoneyardSettings) -> CoreTestPlugin:
    return CoreTestPlugin(settings, demo_scenarios=(ALERT, NEVER))


# --- protocol models -------------------------------------------------------------------------


def test_scenario_controls_are_sim_only_controls() -> None:
    assert {"sim.run_scenario", "sim.cancel_scenario"} <= SIM_CONTROLS
    assert {"sim.run_scenario", "sim.cancel_scenario"} <= CONTROL_ALLOW_LIST[RunMode.SIM]
    assert not {"sim.run_scenario", "sim.cancel_scenario"} & CONTROL_ALLOW_LIST[RunMode.HARDWARE]


def test_run_scenario_accepts_any_json_id_for_the_runner_to_judge() -> None:
    # Missing, non-string, and unknown ids reach the runner, which answers BAD_ARGUMENT (22.4).
    for raw in ({"type": "sim.run_scenario"}, {"type": "sim.run_scenario", "scenario_id": 42},
                {"type": "sim.run_scenario", "scenario_id": "d2"}):
        parsed = parse_control(raw)
        assert isinstance(parsed, SimRunScenarioControl), raw
    assert parse_control({"type": "sim.run_scenario"}).scenario_id is None  # type: ignore[union-attr]
    assert isinstance(parse_control({"type": "sim.cancel_scenario"}), SimCancelScenarioControl)
    bad = parse_control({"type": "sim.cancel_scenario", "x": 1})
    assert not isinstance(bad, SimCancelScenarioControl)


def test_scenario_status_payload_serialization() -> None:
    idle = ScenarioStatusPayload.from_status(ScenarioStatus.idle())
    assert json.loads(idle.model_dump_json()) == {
        "scenario_id": None, "title": None, "status": "IDLE",
        "step_index": 0, "total_steps": 0, "step_label": "",
    }
    failed = ScenarioStatusPayload.from_status(
        ScenarioStatus("s", "T", RunStatus.FAILED, 2, 3, "Wait", "Step 2 'Wait': timed out after 5 s")
    )
    assert json.loads(failed.model_dump_json())["error"].startswith("Step 2")
    with pytest.raises(ValidationError):
        ScenarioStatusPayload(status="RUNNING", error="x")
    msg = ScenarioStatusMessage(scenario_status=idle)
    assert json.loads(msg.model_dump_json())["type"] == "scenario_status"


def test_control_result_omits_absent_scenario_status() -> None:
    r = ControlResultMessage(accepted=True, control={"type": "x"}, reason_code=ReasonCode.ACCEPTED,
                             message="ok")
    assert "scenario_status" not in json.loads(r.model_dump_json())


def test_hello_defaults_to_empty_catalogue_and_idle_status() -> None:
    hello = HelloMessage(app="A", run_mode=RunMode.SIM, aliases={}, theme_url=None,
                         engine_status={"agent_mode": "LLM", "reason": "LLM_CONFIGURED"})  # type: ignore[arg-type]
    data = json.loads(hello.model_dump_json())
    assert data["demo_scenarios"] == []
    assert data["scenario_status"]["status"] == "IDLE"


# --- pipeline stages -------------------------------------------------------------------------


def _pipeline(run_mode: RunMode, limit: int = 10) -> ControlPipeline:
    from pydantic import SecretStr

    return ControlPipeline(
        run_mode=run_mode,
        operator_token=SecretStr("t" * 40) if run_mode is RunMode.HARDWARE else None,
        limiter=SessionRateLimiter(limit),
        clock=FakeClock(),
    )


@pytest.mark.parametrize("ctype", ["sim.run_scenario", "sim.cancel_scenario"])
def test_hardware_rejects_scenario_controls_sim_disabled(ctype: str) -> None:
    p = _pipeline(RunMode.HARDWARE)
    state = SessionState("s1", authenticated=True)
    out = p.screen(json.dumps({"type": ctype, "scenario_id": "never"}), state)
    assert out.result is not None and out.result.reason_code is ReasonCode.SIM_DISABLED


def test_scenario_controls_count_toward_the_rate_limit() -> None:
    p = _pipeline(RunMode.SIM, limit=2)
    state = SessionState("s1")
    frames = [json.dumps({"type": "sim.cancel_scenario"})] * 3
    results = [p.screen(f, state) for f in frames]
    assert results[0].control is not None and results[1].control is not None
    assert results[2].result is not None and results[2].result.reason_code is ReasonCode.RATE_LIMITED


# --- end to end over /ws -----------------------------------------------------------------------


def _statuses(client: Any) -> list[dict[str, Any]]:
    return [m["scenario_status"] for m in client.messages("scenario_status")]


async def test_hello_and_snapshot_carry_catalogue_and_status() -> None:
    async with ScenarioHarness(_plugin) as h:
        c = await h.connect_ws()
        hello = await c.wait_for(lambda m: m["type"] == "hello")
        snap = await c.wait_for(lambda m: m["type"] == "snapshot")
        expected = [
            {"id": "alert_then_incident", "title": "Alert creates an Incident",
             "description": "Raise a SHORT alert and wait for the Incident."},
            {"id": "never", "title": "Waits forever", "description": "Second step never holds."},
        ]
        for m in (hello, snap):
            assert m["demo_scenarios"] == expected
            assert m["scenario_status"]["status"] == "IDLE"
            assert "error" not in m["scenario_status"]


async def test_run_scenario_broadcasts_status_to_every_session() -> None:
    async with ScenarioHarness(_plugin) as h:
        a = await h.connect_ws()
        b = await h.connect_ws()
        a.send({"type": "sim.run_scenario", "scenario_id": "alert_then_incident"})
        res = await a.wait_for(lambda m: m["type"] == "control_result")
        assert res["accepted"] and res["reason_code"] == "ACCEPTED"
        await a.wait_for(lambda m: m["type"] == "scenario_status"
                         and m["scenario_status"]["status"] == "COMPLETED", timeout_s=20)
        await b.wait_for(lambda m: m["type"] == "scenario_status"
                         and m["scenario_status"]["status"] == "COMPLETED", timeout_s=5)
        sa, sb = _statuses(a), _statuses(b)
        assert sa == sb
        assert [s["step_index"] for s in sa] == [1, 2, 3, 3]
        assert sa[0]["step_label"] == "Resetting simulation"
        assert all(s["total_steps"] == 3 for s in sa)
        assert sa[-1] == h.engine.scenarios.status().to_dict()
        assert not b.messages("control_result")  # the control_result goes to the sender only


async def test_cancel_scenario_result_carries_status_and_late_session_never_steps_back() -> None:
    async with ScenarioHarness(_plugin) as h:
        a = await h.connect_ws()
        a.send({"type": "sim.cancel_scenario"})
        res = await a.wait_for(lambda m: m["type"] == "control_result")
        assert res["accepted"] and res["message"] == "No scenario running"
        assert res["scenario_status"]["status"] == "IDLE"

        a.send({"type": "sim.run_scenario", "scenario_id": "never"})
        await a.wait_for(lambda m: m["type"] == "scenario_status"
                         and m["scenario_status"]["step_index"] == 2)
        late = await h.connect_ws()
        hello = await late.wait_for(lambda m: m["type"] == "hello")
        assert hello["scenario_status"]["status"] == "RUNNING"
        assert hello["scenario_status"]["step_index"] == 2
        a.send({"type": "sim.cancel_scenario"})
        res2 = await a.wait_for(lambda m: m["type"] == "control_result"
                                and m["message"] == "Scenario never cancelled")
        assert res2["scenario_status"]["status"] == "CANCELLED"
        await late.wait_for(lambda m: m["type"] == "scenario_status"
                            and m["scenario_status"]["status"] == "CANCELLED")
        await h.settle()
        late_steps = [s["step_index"] for s in _statuses(late)]
        assert late_steps == sorted(late_steps)
        assert _statuses(late)[-1] == h.engine.scenarios.status().to_dict()


async def test_bad_scenario_id_over_ws_is_bad_argument() -> None:
    async with ScenarioHarness(_plugin) as h:
        c = await h.connect_ws()
        c.send({"type": "sim.run_scenario", "scenario_id": "nope"})
        res = await c.wait_for(lambda m: m["type"] == "control_result")
        assert res["reason_code"] == "BAD_ARGUMENT" and "nope" in res["message"]
        c.send({"type": "sim.run_scenario", "scenario_id": 42})
        res = await c.wait_for(lambda m: m["type"] == "control_result" and m is not res)
        assert res["reason_code"] == "BAD_ARGUMENT" and res["message"] == "scenario_id must be a string"
        assert h.engine.scenarios.status().status is RunStatus.IDLE
