"""Scenario_Action command objects (design "Demo_Scenario_Runner" models, Requirement 22.15).

These frozen dataclasses are the shared command objects of the Judge_Control_Bar, the Operator
controls, and the Demo_Scenario_Runner. `ControlService` builds one from each WebSocket
control and runs it through one handler per action, so a scenario step and the equivalent
Judge or Operator control get the same validation and the same effect (D17 (e)).

This module holds data only. It imports nothing from the rest of the Core_Engine, so the
runner may import it under the `RUNNER_ISOLATION` boundary rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypeAlias

__all__ = [
    "ClearObstacle",
    "Kill",
    "PlaceObstacle",
    "Reset",
    "RestoreUnit",
    "ScenarioAction",
    "SetBattery",
    "TriggerAlert",
]


@dataclass(frozen=True)
class Reset:
    """Simulation reset (12.7)."""


@dataclass(frozen=True)
class TriggerAlert:
    """D2 button press, `SHORT` or `LONG`."""

    trigger: Literal["SHORT", "LONG"]


@dataclass(frozen=True)
class PlaceObstacle:
    """Simulated obstacle (App 2: DAA conflict) on an Edge (12.5)."""

    edge_id: str


@dataclass(frozen=True)
class ClearObstacle:
    """Operator Clear_Obstacle (10.1); in SIM also removes a placed obstacle."""

    edge_id: str


@dataclass(frozen=True)
class Kill:
    """Simulated power or C2 loss (12.6)."""

    unit_id: str


@dataclass(frozen=True)
class SetBattery:
    """Judge-set battery level, an integer 0-100 (12.10)."""

    unit_id: str
    level: int


@dataclass(frozen=True)
class RestoreUnit:
    """Operator Restore_Unit (10.7)."""

    unit_id: str
    node: str


ScenarioAction: TypeAlias = (
    Reset | TriggerAlert | PlaceObstacle | ClearObstacle | Kill | SetBattery | RestoreUnit
)
