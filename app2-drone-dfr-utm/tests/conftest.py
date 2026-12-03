"""Shared pytest configuration for the App 2 (Drone_DFR_UTM) suite.

Hypothesis profiles follow the tasks.md conventions: ``dev`` and ``hook`` run 100 examples and
``ci`` runs 300. All profiles disable the per-example deadline and print the
``@reproduce_failure`` blob (21.11). The suite runs with no LLM, no network, and no devices
(21.8), so it uses only ``boneyard_testkit`` doubles.
"""

from __future__ import annotations

import pytest
from hypothesis import settings

settings.register_profile("dev", max_examples=100, deadline=None, print_blob=True)
settings.register_profile("hook", max_examples=100, deadline=None, print_blob=True)
settings.register_profile("ci", max_examples=300, deadline=None, print_blob=True)


def pytest_configure(config: pytest.Config) -> None:
    # `--hypothesis-profile=<name>` wins; otherwise default to `dev`.
    if not config.getoption("hypothesis_profile", default=None):
        settings.load_profile("dev")
