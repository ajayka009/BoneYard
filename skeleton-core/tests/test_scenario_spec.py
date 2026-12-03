"""Unit tests for scenario specs, predicates, catalogue validation, and the plugin hook
(task 13.1; Requirements 22.1, 22.2)."""

from __future__ import annotations

import io
from typing import Any

import pytest

from boneyard_testkit.test_plugin import CoreTestPlugin
from core_engine.main import EXIT_CONFIG_ERROR, main
from core_engine.plugin import PluginError, demo_scenarios_of
from core_engine.scenarios.actions import Kill, PlaceObstacle, TriggerAlert
from core_engine.scenarios.port import ControlResult, ScenarioActionPort
from core_engine.scenarios.predicates import (
    incident_is,
    scenario_incident,
    unit_last_node_in,
    unit_on_edge,
)
from core_engine.scenarios.spec import (
    DEFAULT_STEP_TIMEOUT_S,
    DemoScenarioSpec,
    RunStatus,
    ScenarioStatus,
    ScenarioStep,
)
from core_engine.scenarios.validation import validate_catalogue
from core_engine.world_state.models import (
    Incident,
    IncidentStatus,
    UnitStatus,
    initial_snapshot,
)


def _spec(sid: str = "demo", *steps: ScenarioStep, title: str = "Demo") -> DemoScenarioSpec:
    steps = steps or (ScenarioStep("Trigger alert", action=TriggerAlert("SHORT")),)
    return DemoScenarioSpec(id=sid, title=title, description="d", steps=steps)


# --- models -----------------------------------------------------------------------------


def test_step_defaults_and_spec_totals() -> None:
    step = ScenarioStep("x", action=Kill("unit1"))
    assert step.timeout_s == DEFAULT_STEP_TIMEOUT_S == 30.0 and step.wait_for is None
    spec = DemoScenarioSpec("a", "A", "", [step, step])  # list stored as tuple
    assert spec.steps == (step, step) and spec.total_steps == 3


def test_scenario_status_idle_and_error_rule() -> None:
    idle = ScenarioStatus.idle()
    assert idle.to_dict() == {
        "scenario_id": None, "title": None, "status": "IDLE",
        "step_index": 0, "total_steps": 0, "step_label": "",
    }
    failed = ScenarioStatus("a", "A", RunStatus.FAILED, 2, 3, "x", error="Step 2 'x': timed out")
    assert failed.is_terminal and failed.to_dict()["error"].startswith("Step 2")
    with pytest.raises(ValueError):
        ScenarioStatus("a", "A", RunStatus.RUNNING, 1, 3, "x", error="nope")
    with pytest.raises(ValueError):
        ScenarioStatus("a", "A", RunStatus.FAILED, 1, 3, "x")


def test_control_result_constructors() -> None:
    assert ControlResult.ok().accepted and not ControlResult.ok().skipped
    assert ControlResult.skip().skipped and not ControlResult.skip().accepted
    assert ControlResult.rejected("BAD_ARGUMENT", "m").reason_code == "BAD_ARGUMENT"
    with pytest.raises(ValueError):
        ControlResult(True, True, "ACCEPTED", "")

    class Port:
        async def execute(self, action: Any, *, origin: Any, guard: Any) -> ControlResult:
            return ControlResult.ok()

    assert isinstance(Port(), ScenarioActionPort)


# --- predicates -------------------------------------------------------------------------


def _incident(iid: str, at: float, status: IncidentStatus = IncidentStatus.OPEN) -> Incident:
    return Incident(incident_id=iid, sector="D2", trigger="SHORT", created_at=at, status=status)


def test_scenario_incident_is_earliest_created() -> None:
    s = initial_snapshot()
    assert scenario_incident(s) is None and not incident_is(s, IncidentStatus.OPEN)
    s = s.model_copy(update={"incidents": {
        "INC-b": _incident("INC-b", 5.0, IncidentStatus.COMPLETE),
        "INC-a": _incident("INC-a", 5.0),
        "INC-c": _incident("INC-c", 1.0, IncidentStatus.NEEDS_OPERATOR),
    }})
    assert scenario_incident(s).incident_id == "INC-c"
    assert incident_is(s, IncidentStatus.NEEDS_OPERATOR, "AGENT_TIMEOUT")
    assert not incident_is(s, "COMPLETE")


def test_unit_predicates() -> None:
    s = initial_snapshot()
    assert unit_last_node_in(s, "unit1", {"A1", "B2"}) and not unit_last_node_in(s, "unit2", ["A1"])
    assert not unit_last_node_in(s, "unit9", ["A1"])
    u1 = s.units["unit1"].model_copy(update={"node": "B2", "edge": "B2_C2", "status": UnitStatus.MOVING})
    s = s.model_copy(update={"units": {**s.units, "unit1": u1}})
    assert unit_on_edge(s, "unit1", "B2_C2") and not unit_on_edge(s, "unit2", "B2_C2")


# --- catalogue validation ----------------------------------------------------------------


def test_valid_catalogue_has_no_errors() -> None:
    wait = ScenarioStep("Wait", wait_for=lambda s: True, timeout_s=120)
    both = ScenarioStep("x" * 80, wait_for=lambda s: True, action=PlaceObstacle("B2_C2"), timeout_s=7200)
    assert validate_catalogue([_spec("a"), _spec("b", wait, both)]) == []
    assert validate_catalogue([]) == []


@pytest.mark.parametrize(
    ("catalogue", "expected"),
    [
        ([_spec("a"), _spec("a")], ["scenario 'a': duplicate id (also scenario #1)"]),
        ([_spec("")], ["scenario #1 (no id): id must be a non-empty string"]),
        ([_spec("a", title=" ")], ["scenario 'a': title must be non-empty"]),
        ([DemoScenarioSpec("a", "A", "", ())], ["scenario 'a': has no steps"]),
        ([_spec("a", ScenarioStep("Idle"))], ["scenario 'a' step 1 'Idle': has neither wait_for nor action"]),
        ([_spec("a", ScenarioStep("", action=Kill("unit1")))],
         ["scenario 'a' step 1: label must be 1-80 characters (got 0)"]),
        ([_spec("a", ScenarioStep("y" * 81, action=Kill("unit1")))],
         ["scenario 'a' step 1: label must be 1-80 characters (got 81)"]),
        ([_spec("a", ScenarioStep("t", action=Kill("unit1"), timeout_s=0.5))],
         ["scenario 'a' step 1 't': timeout_s must be 1-7200 s (got 0.5)"]),
        ([_spec("a", ScenarioStep("t", action=Kill("unit1"), timeout_s=7200.1))],
         ["scenario 'a' step 1 't': timeout_s must be 1-7200 s (got 7200.1)"]),
        (["nope"], ["scenario #1: is str, not a DemoScenarioSpec"]),
    ],
)
def test_each_defect_is_named(catalogue: list[Any], expected: list[str]) -> None:
    assert validate_catalogue(catalogue) == expected


def test_every_defect_is_reported_with_scenario_and_step() -> None:
    ok = ScenarioStep("ok", action=Kill("unit1"))
    errors = validate_catalogue([
        _spec("a", ok, ScenarioStep("bad"), ScenarioStep("t", action=Kill("u"), timeout_s=float("nan"))),
        _spec("a", title=""),
    ])
    assert len(errors) == 4
    assert "scenario 'a' step 2 'bad'" in errors[0]
    assert "scenario 'a' step 3 't'" in errors[1]
    assert errors[2:] == ["scenario 'a': duplicate id (also scenario #1)", "scenario 'a': title must be non-empty"]


# --- plugin hook and startup ---------------------------------------------------------------


def test_demo_scenarios_of_returns_catalogue_in_order() -> None:
    specs = (_spec("b"), _spec("a"))
    assert demo_scenarios_of(CoreTestPlugin(demo_scenarios=specs)) == specs
    assert demo_scenarios_of(CoreTestPlugin()) == ()


def test_demo_scenarios_of_reports_defects_and_hook_errors() -> None:
    with pytest.raises(PluginError, match="Active_App 'Core_Test_App': Demo_Scenario_Spec scenario 'a': has no steps"):
        demo_scenarios_of(CoreTestPlugin(demo_scenarios=[DemoScenarioSpec("a", "A", "", ())]))

    class Broken(CoreTestPlugin):
        def demo_scenarios(self) -> Any:
            raise RuntimeError("boom")

    with pytest.raises(PluginError, match="demo_scenarios\\(\\) failed: RuntimeError: boom"):
        demo_scenarios_of(Broken())


class _EP:
    def __init__(self, name: str, target: Any) -> None:
        self.name, self._t = name, target

    def load(self) -> Any:
        return self._t


class _BadCatalogue(CoreTestPlugin):
    def demo_scenarios(self) -> Any:
        return [_spec("x", ScenarioStep("Idle")), _spec("x")]


@pytest.mark.parametrize("mode", ["SIM", "HARDWARE"])
def test_invalid_catalogue_exits_before_any_connection(mode: str) -> None:
    env = {"BONEYARD_RUN_MODE": mode, "BONEYARD_APP": "app1", "BONEYARD_OPERATOR_TOKEN": "t" * 40}
    err = io.StringIO()
    calls: list[int] = []

    def factory() -> Any:
        calls.append(1)
        raise AssertionError("no connection expected")

    async def serve(*a: Any) -> None:
        raise AssertionError("no Dashboard expected")

    code = main([], environ=env, entry_points=[_EP("app1", _BadCatalogue)], serve=serve,
                transport_factories=(factory, factory), stderr=err)
    out = err.getvalue()
    assert code == EXIT_CONFIG_ERROR and calls == []
    assert "scenario 'x' step 1 'Idle': has neither wait_for nor action" in out
    assert "scenario 'x': duplicate id" in out
