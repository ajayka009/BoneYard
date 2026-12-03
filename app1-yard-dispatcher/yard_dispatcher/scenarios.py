"""App 1 (Yard_Dispatcher) demo presets (task 19.1; Requirements 23.1, 23.2, 23.6).

Each preset is a `DemoScenarioSpec` that `YardDispatcherPlugin.demo_scenarios()` returns in
registration order. The Demo_Scenario_Runner adds step 1 ("Resetting simulation") itself, so the
steps here start at the alert.

The presets inject triggers and faults only, through the core action vocabulary (`TriggerAlert`,
`PlaceObstacle`, `Kill`). They never publish, never submit a Tool_Call, and never choose a
dispatch. Each `wait_for` is a pure function of the snapshot, built from the core predicates and
the App 1 Manifest state. The Foreman_Agent (or the Scripted_Fallback_Policy) makes every dispatch
decision through the Policy_Gate and Command_Publisher.

Steps with a `wait_for` use a 120 s timeout (23.6). Steps without one keep the 30 s default, which
never elapses because they have no wait.
"""

from __future__ import annotations

from typing import Final

from core_engine.scenarios.actions import Kill, PlaceObstacle, TriggerAlert
from core_engine.scenarios.predicates import incident_is, unit_last_node_in, unit_on_edge
from core_engine.scenarios.spec import DemoScenarioSpec, ScenarioStep
from core_engine.world_state.models import WorldSnapshot

__all__ = [
    "D2_OBSTACLE_FAILOVER",
    "LWT_POWER_LOSS",
    "WAIT_TIMEOUT_S",
    "app1_presets",
]

#: Timeout of every step that has a `wait_for` (23.6).
WAIT_TIMEOUT_S: Final = 120.0

_LOCO_1: Final = "unit1"
_OBSTACLE_EDGE: Final = "B2_C2"


def _unit1_at_or_on_obstacle_approach(s: WorldSnapshot) -> bool:
    """unit1 has reached B2 or is traversing B2_C2 (the design's step 3 predicate)."""
    return unit_last_node_in(s, _LOCO_1, {"B2"}) or unit_on_edge(s, _LOCO_1, _OBSTACLE_EDGE)


def _unit1_reached_power_loss_point(s: WorldSnapshot) -> bool:
    """unit1 has reached A2 or B2, the points where the LWT demo cuts its power (23.2)."""
    return unit_last_node_in(s, _LOCO_1, {"A2", "B2"})


def _scenario_complete(s: WorldSnapshot) -> bool:
    """The Scenario_Incident is COMPLETE (its Manifest is delivered at D2)."""
    return incident_is(s, "COMPLETE")


#: Requirement 23.1. Heavy manifest, obstacle on B2_C2, failover to unit2, delivery at D2.
D2_OBSTACLE_FAILOVER: Final = DemoScenarioSpec(
    id="d2_obstacle_failover",
    title="D2 Heavy Manifest & Obstacle Failover",
    description=(
        "Long-press D2 alert creates a HEAVY manifest; an obstacle on B2_C2 faults Loco-01 "
        "and custody fails over to Loco-02."
    ),
    steps=(
        ScenarioStep(label="Trigger HEAVY manifest alert at D2", action=TriggerAlert("LONG")),
        ScenarioStep(
            label="Place obstacle on B2_C2",
            wait_for=_unit1_at_or_on_obstacle_approach,
            action=PlaceObstacle(_OBSTACLE_EDGE),
            timeout_s=WAIT_TIMEOUT_S,
        ),
        ScenarioStep(
            label="Wait for delivery to complete",
            wait_for=_scenario_complete,
            timeout_s=WAIT_TIMEOUT_S,
        ),
    ),
)

#: Requirement 23.2. Standard manifest, Loco-01 loses power, Loco-02 takes custody on a bypass.
LWT_POWER_LOSS: Final = DemoScenarioSpec(
    id="lwt_power_loss",
    title="LWT Power-Loss Failover",
    description=(
        "Loco-01 loses power en route; its Last Will marks it OFFLINE and Loco-02 takes "
        "custody on a bypass route."
    ),
    steps=(
        ScenarioStep(label="Trigger STANDARD manifest alert at D2", action=TriggerAlert("SHORT")),
        ScenarioStep(
            label="Cut power to Loco-01",
            wait_for=_unit1_reached_power_loss_point,
            action=Kill(_LOCO_1),
            timeout_s=WAIT_TIMEOUT_S,
        ),
        ScenarioStep(
            label="Wait for delivery to complete",
            wait_for=_scenario_complete,
            timeout_s=WAIT_TIMEOUT_S,
        ),
    ),
)


def app1_presets() -> tuple[DemoScenarioSpec, ...]:
    """The App 1 catalogue in registration order (23.1, 23.2)."""
    return (D2_OBSTACLE_FAILOVER, LWT_POWER_LOSS)
