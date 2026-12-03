"""Startup validation of the Demo_Scenario_Spec catalogue (Requirement 22.2).

`validate_catalogue(specs)` returns one error message per defect, each naming the scenario and,
where it applies, the step. The Core_Engine runs it at startup in both Run_Modes and exits
non-zero before any Broker or Dashboard connection when the list is non-empty.

Step numbers in messages are the spec's own 1-based step positions (the runner's reset is not a
spec step). Defects checked: duplicate or empty `id`, empty `title`, no steps, a step with
neither `wait_for` nor `action`, a label outside 1-80 characters, and a timeout outside
1-7,200 s. Malformed entries (wrong types) are reported too, since an app could register them.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any, get_args

from core_engine.scenarios.actions import ScenarioAction
from core_engine.scenarios.spec import (
    MAX_LABEL_LEN,
    MAX_STEP_TIMEOUT_S,
    MIN_STEP_TIMEOUT_S,
    DemoScenarioSpec,
    ScenarioStep,
)

__all__ = ["CatalogueError", "validate_catalogue"]

_ACTION_TYPES = get_args(ScenarioAction)


class CatalogueError(Exception):
    """Raised by callers that want an exception; `errors` holds every message."""

    def __init__(self, errors: Iterable[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("\n".join(self.errors))


def _name(spec: DemoScenarioSpec, index: int) -> str:
    sid = spec.id if isinstance(spec.id, str) and spec.id.strip() else None
    return f"scenario {sid!r}" if sid else f"scenario #{index} (no id)"


def _step_errors(where: str, n: int, step: Any) -> list[str]:
    at = f"{where} step {n}"
    if not isinstance(step, ScenarioStep):
        return [f"{at}: is {type(step).__name__}, not a ScenarioStep"]
    errors: list[str] = []
    label = step.label
    if not isinstance(label, str):
        errors.append(f"{at}: label must be a string")
    elif not 1 <= len(label) <= MAX_LABEL_LEN:
        errors.append(f"{at}: label must be 1-{MAX_LABEL_LEN} characters (got {len(label)})")
    else:
        at = f"{at} {label!r}"
    if step.wait_for is None and step.action is None:
        errors.append(f"{at}: has neither wait_for nor action")
    if step.wait_for is not None and not callable(step.wait_for):
        errors.append(f"{at}: wait_for must be a callable predicate")
    if step.action is not None and not isinstance(step.action, _ACTION_TYPES):
        errors.append(f"{at}: action {step.action!r} is not a ScenarioAction")
    t = step.timeout_s
    if (
        isinstance(t, bool)
        or not isinstance(t, (int, float))
        or math.isnan(t)
        or not MIN_STEP_TIMEOUT_S <= t <= MAX_STEP_TIMEOUT_S
    ):
        errors.append(
            f"{at}: timeout_s must be {MIN_STEP_TIMEOUT_S:g}-{MAX_STEP_TIMEOUT_S:g} s (got {t!r})"
        )
    return errors


def validate_catalogue(specs: Iterable[Any]) -> list[str]:
    """Every defect of the catalogue; empty when it is valid."""
    errors: list[str] = []
    seen: dict[str, int] = {}
    for index, spec in enumerate(specs, start=1):
        if not isinstance(spec, DemoScenarioSpec):
            errors.append(f"scenario #{index}: is {type(spec).__name__}, not a DemoScenarioSpec")
            continue
        where = _name(spec, index)
        if not isinstance(spec.id, str) or not spec.id.strip():
            errors.append(f"{where}: id must be a non-empty string")
        elif spec.id in seen:
            errors.append(f"{where}: duplicate id (also scenario #{seen[spec.id]})")
        else:
            seen[spec.id] = index
        if not isinstance(spec.title, str) or not spec.title.strip():
            errors.append(f"{where}: title must be non-empty")
        if not isinstance(spec.description, str):
            errors.append(f"{where}: description must be a string")
        steps = spec.steps
        if not isinstance(steps, tuple):
            errors.append(f"{where}: steps must be a sequence of ScenarioStep")
            continue
        if not steps:
            errors.append(f"{where}: has no steps")
        for n, step in enumerate(steps, start=1):
            errors.extend(_step_errors(where, n, step))
    return errors
