"""Demo_Scenario_Spec models (design "Demo_Scenario_Runner" models, Requirement 22.1).

An Active_App registers its one-click demos as `DemoScenarioSpec` values through
`AppPlugin.demo_scenarios()`. Each spec is an ordered tuple of `ScenarioStep`s. A step waits on
an optional pure predicate over a `WorldSnapshot` and then performs an optional
`ScenarioAction`. The runner adds step 1 ("Resetting simulation") itself, so it is never part of
a spec.

`ScenarioStatus` is the runner state broadcast to every Dashboard session (22.14). It is held by
the runner, not in the World_State_Graph.

These are plain data. Structural checks (label length, timeout range, non-empty ids) are done by
`core_engine.scenarios.validation.validate_catalogue` at startup, so that one report can name
every defect (22.2) instead of failing on the first constructor error.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from core_engine.scenarios.actions import ScenarioAction
from core_engine.world_state.models import WorldSnapshot

__all__ = [
    "DEFAULT_STEP_TIMEOUT_S",
    "MAX_LABEL_LEN",
    "MAX_STEP_TIMEOUT_S",
    "MIN_STEP_TIMEOUT_S",
    "RESET_STEP_LABEL",
    "TERMINAL_RUN_STATUSES",
    "DemoScenarioSpec",
    "RunStatus",
    "ScenarioPredicate",
    "ScenarioStatus",
    "ScenarioStep",
]

DEFAULT_STEP_TIMEOUT_S: Final = 30.0
MIN_STEP_TIMEOUT_S: Final = 1.0
MAX_STEP_TIMEOUT_S: Final = 7_200.0
MAX_LABEL_LEN: Final = 80
RESET_STEP_LABEL: Final = "Resetting simulation"  # step 1 of every run (22.3)

ScenarioPredicate = Callable[[WorldSnapshot], bool]


@dataclass(frozen=True)
class ScenarioStep:
    """One Scenario_Step: 1-80 character label, optional `wait_for`, optional `action`, and a
    step timeout of 1-7,200 s measured on the Clock from the step's start (22.7)."""

    label: str
    wait_for: ScenarioPredicate | None = None
    action: ScenarioAction | None = None
    timeout_s: float = DEFAULT_STEP_TIMEOUT_S


@dataclass(frozen=True)
class DemoScenarioSpec:
    """A declarative demo scenario. A list of steps is stored as a tuple."""

    id: str
    title: str
    description: str
    steps: tuple[ScenarioStep, ...]

    def __post_init__(self) -> None:
        if isinstance(self.steps, list):
            object.__setattr__(self, "steps", tuple(self.steps))

    @property
    def total_steps(self) -> int:
        """Steps of a run: the runner's reset plus the spec's steps."""
        return 1 + len(self.steps)


class RunStatus(StrEnum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


TERMINAL_RUN_STATUSES: Final = frozenset(
    {RunStatus.COMPLETED, RunStatus.CANCELLED, RunStatus.FAILED}
)


@dataclass(frozen=True)
class ScenarioStatus:
    """Runner state sent as `scenario_status` (22.14).

    When `IDLE`: `scenario_id` and `title` are None, `step_index` and `total_steps` are 0, and
    `step_label` is empty. `error` is set only when `FAILED`.
    """

    scenario_id: str | None
    title: str | None
    status: RunStatus
    step_index: int  # 1-based; 0 when IDLE
    total_steps: int  # 1 (reset) + len(spec.steps); 0 when IDLE
    step_label: str
    error: str | None = None

    def __post_init__(self) -> None:
        if (self.error is not None) != (self.status is RunStatus.FAILED):
            raise ValueError("ScenarioStatus.error is present exactly when status is FAILED")

    @classmethod
    def idle(cls) -> ScenarioStatus:
        return cls(None, None, RunStatus.IDLE, 0, 0, "")

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_RUN_STATUSES

    def to_dict(self) -> dict[str, object]:
        """JSON form for the Dashboard; `error` only when FAILED."""
        out: dict[str, object] = {
            "scenario_id": self.scenario_id,
            "title": self.title,
            "status": self.status.value,
            "step_index": self.step_index,
            "total_steps": self.total_steps,
            "step_label": self.step_label,
        }
        if self.error is not None:
            out["error"] = self.error
        return out
