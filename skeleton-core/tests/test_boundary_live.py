"""Live Boundary_Check over the real repository (Requirement 20.5)."""

from __future__ import annotations

from pathlib import Path

from core_engine.boundary.check import run_boundary_check

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_repository_has_no_boundary_violations() -> None:
    violations = run_boundary_check(REPO_ROOT)
    assert not violations, "Boundary_Check violations:\n" + "\n".join(str(v) for v in violations)
