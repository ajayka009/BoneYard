"""The runner's only outbound interface (design "Demo_Scenario_Runner", Requirement 22.15).

`ControlService` implements `ScenarioActionPort` with the same handlers that serve the
Judge_Control_Bar and Operator controls (wired in task 13.3). The runner calls `execute` with
`origin="RUNNER"` and a `guard` that the port evaluates inside the control lock immediately
before running the handler. A false guard means the run was cancelled or finished meanwhile:
the port executes nothing and returns a `skipped` result (22.11).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from core_engine.scenarios.actions import ScenarioAction

__all__ = ["ControlResult", "ScenarioActionPort"]


@dataclass(frozen=True)
class ControlResult:
    accepted: bool
    skipped: bool  # guard was false; nothing executed
    reason_code: str  # ACCEPTED, BAD_ARGUMENT, ...
    message: str

    def __post_init__(self) -> None:
        if self.skipped and self.accepted:
            raise ValueError("a skipped ControlResult cannot be accepted")

    @classmethod
    def ok(cls, message: str = "") -> ControlResult:
        return cls(True, False, "ACCEPTED", message)

    @classmethod
    def rejected(cls, reason_code: str, message: str) -> ControlResult:
        return cls(False, False, reason_code, message)

    @classmethod
    def skip(cls, message: str = "guard false; action not executed") -> ControlResult:
        return cls(False, True, "SKIPPED", message)


@runtime_checkable
class ScenarioActionPort(Protocol):
    async def execute(
        self,
        action: ScenarioAction,
        *,
        origin: Literal["RUNNER"],
        guard: Callable[[], bool],
    ) -> ControlResult: ...
