"""App 2 (Drone_DFR_UTM) demo presets (task 22.1; Requirements 23.3-23.6).

`DroneDfrUtmPlugin.demo_scenarios()` returns the three presets from `drone_dfr_presets()` in
registration order. The Demo_Scenario_Runner adds step 1 ("Resetting simulation") itself, so the
steps here start at the alert.

The presets use the core action vocabulary only: `TriggerAlert`, `PlaceObstacle`, `Kill`, and
`SetBattery`. They never publish, never submit a Tool_Call, and never choose a dispatch. The
Foreman_Agent (or the Scripted_Fallback_Policy) makes every dispatch decision through the
UTM_Gate and Command_Publisher.

Every `wait_for` is a pure function of one WorldSnapshot. It uses the core predicates and the App 2
Overwatch_Station state (`overwatch_established_with`), and it reads no clock and no state outside
the snapshot.

Timeouts: a step with a `wait_for` uses 120 s (23.6). The final step of each preset waits for the
Overwatch_Duration to elapse, so it uses `OVERWATCH_DURATION_S + 120` (23.6). The Overwatch_Duration
comes from the settings, so the catalogue is built by `drone_dfr_presets(overwatch_duration_s)`.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from core_engine.scenarios.actions import Kill, PlaceObstacle, SetBattery, TriggerAlert
from core_engine.scenarios.predicates import (
    incident_is,
    scenario_incident,
    unit_last_node_in,
    unit_on_edge,
)
from core_engine.scenarios.spec import DemoScenarioSpec, ScenarioStep
from core_engine.world_state.models import WorldSnapshot

from drone_dfr_utm.overwatch import overwatch_established
from drone_dfr_utm.state import overwatch_of

__all__ = [
    "DAA_EDGE",
    "WAIT_TIMEOUT_S",
    "bingo_fuel_relief",
    "d2_daa_failover",
    "drone_dfr_presets",
    "lwt_c2_failover",
    "overwatch_established_with",
]

#: Timeout of every step that has a `wait_for` and no Overwatch_Duration (23.6).
WAIT_TIMEOUT_S: Final[float] = 120.0

#: Margin added to the Overwatch_Duration for the final step (23.6).
OVERWATCH_MARGIN_S: Final[float] = 120.0

#: The Edge of the DAA conflict and the TFR in the D2 flow (D2 step 3).
DAA_EDGE: Final = "B2_C2"

_SCOUT: Final = "unit1"  # DFR-Scout-01
_RELIEF: Final = "unit2"  # DFR-Relief-02
_SECTOR_LABEL: Final = "CAD_911"


def overwatch_established_with(
    s: WorldSnapshot, unit_id: str, levels: Iterable[int]
) -> bool:
    """The Scenario_Incident's Overwatch_Station is assigned to `unit_id`, and that Unit is
    Overwatch_Established at one of `levels` (glossary; design "App demo scenario presets").

    Pure: it reads only the snapshot. False when there is no Scenario_Incident or no station for
    it, and False for an unknown Unit.
    """
    incident = scenario_incident(s)
    if incident is None:
        return False
    station = overwatch_of(s).stations.get(incident.incident_id)
    if station is None or station.assigned_unit != unit_id:
        return False
    unit = s.units.get(unit_id)
    if unit is None or unit.flight_level_ft not in set(levels):
        return False
    return overwatch_established(unit, incident.sector)


def _scout_reached_daa_approach(s: WorldSnapshot) -> bool:
    """unit1 has reached B2, or is traversing B2_C2 (D2 step 3, 23.3)."""
    return unit_last_node_in(s, _SCOUT, {"B2"}) or unit_on_edge(s, _SCOUT, DAA_EDGE)


def _scenario_complete(s: WorldSnapshot) -> bool:
    """The Scenario_Incident is COMPLETE, which is when overwatch has accumulated (18.8)."""
    return incident_is(s, "COMPLETE")


def _overwatch_on_scout(s: WorldSnapshot) -> bool:
    """Overwatch_Established with unit1 assigned at FL150 or FL300 (23.4)."""
    return overwatch_established_with(s, _SCOUT, (150, 300))


def _overwatch_on_scout_at_150(s: WorldSnapshot) -> bool:
    """Overwatch_Established with unit1 assigned at FL150 (23.5)."""
    return overwatch_established_with(s, _SCOUT, (150,))


def _alert_step() -> ScenarioStep:
    """The first step after the reset: the CAD_911 alert. It has no wait, so its 30 s default
    timeout never elapses."""
    return ScenarioStep(
        label=f"Trigger {_SECTOR_LABEL} alert at D2",
        action=TriggerAlert("SHORT"),
    )


def _finish_step(overwatch_duration_s: float) -> ScenarioStep:
    """The final step: wait for the Overwatch_Duration to complete the Incident (23.6)."""
    return ScenarioStep(
        label="Wait for overwatch to complete",
        wait_for=_scenario_complete,
        timeout_s=overwatch_duration_s + OVERWATCH_MARGIN_S,
    )


def d2_daa_failover(overwatch_duration_s: float) -> DemoScenarioSpec:
    """Requirement 23.3. A CAD 911 call launches DFR-Scout-01 at FL150. A DAA conflict on B2_C2
    forces a TFR, and DFR-Relief-02 takes the station via FL300."""
    return DemoScenarioSpec(
        id="d2_daa_failover",
        title="DFR Sortie & DAA Conflict Failover",
        description=(
            "CAD 911 call launches DFR-Scout-01 at FL150; a DAA conflict on B2_C2 forces a "
            "TFR and DFR-Relief-02 takes the station via FL300."
        ),
        steps=(
            _alert_step(),
            ScenarioStep(
                label=f"Injecting DAA conflict on {DAA_EDGE}",
                wait_for=_scout_reached_daa_approach,
                action=PlaceObstacle(DAA_EDGE),
                timeout_s=WAIT_TIMEOUT_S,
            ),
            _finish_step(overwatch_duration_s),
        ),
    )


def lwt_c2_failover(overwatch_duration_s: float) -> DemoScenarioSpec:
    """Requirement 23.4. DFR-Scout-01 loses its C2 link while on station; its Last Will triggers
    failover to DFR-Relief-02 at FL300."""
    return DemoScenarioSpec(
        id="lwt_c2_failover",
        title="C2-Link Loss (LWT) Overwatch Failover",
        description=(
            "DFR-Scout-01 loses its C2 link on station; its Last Will triggers failover to "
            "DFR-Relief-02 at FL300."
        ),
        steps=(
            _alert_step(),
            ScenarioStep(
                label="Cut C2 link to DFR-Scout-01",
                wait_for=_overwatch_on_scout,
                action=Kill(_SCOUT),
                timeout_s=WAIT_TIMEOUT_S,
            ),
            _finish_step(overwatch_duration_s),
        ),
    )


def bingo_fuel_relief(overwatch_duration_s: float) -> DemoScenarioSpec:
    """Requirement 23.5. DFR-Scout-01 drops below bingo fuel on station; DFR-Relief-02 stacks at
    FL300, takes the station, and Scout-01 returns to base."""
    return DemoScenarioSpec(
        id="bingo_fuel_relief",
        title="Bingo-Fuel Planned Relief",
        description=(
            "DFR-Scout-01 drops below bingo fuel on station; DFR-Relief-02 stacks at FL300, "
            "takes the station, and Scout-01 returns to base."
        ),
        steps=(
            _alert_step(),
            ScenarioStep(
                label="Drop DFR-Scout-01 to bingo fuel",
                wait_for=_overwatch_on_scout_at_150,
                action=SetBattery(_SCOUT, 34),
                timeout_s=WAIT_TIMEOUT_S,
            ),
            _finish_step(overwatch_duration_s),
        ),
    )


def drone_dfr_presets(overwatch_duration_s: float) -> tuple[DemoScenarioSpec, ...]:
    """The App 2 catalogue in registration order (23.3, 23.4, 23.5), with the final-step timeouts
    set from the configured Overwatch_Duration (23.6)."""
    return (
        d2_daa_failover(overwatch_duration_s),
        lwt_c2_failover(overwatch_duration_s),
        bingo_fuel_relief(overwatch_duration_s),
    )
