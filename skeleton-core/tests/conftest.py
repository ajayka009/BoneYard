"""Shared pytest configuration for the skeleton-core test suite.

Hypothesis profiles (tasks.md conventions):
- ``dev`` and ``hook``: 100 examples (the Requirement 21 minimum)
- ``ci``: 300 examples

All profiles disable the per-example deadline and print the
``@reproduce_failure`` blob so the Test_Hook can report it (21.11).

asyncio mode ``auto`` is set in the root ``pyproject.toml``
(``[tool.pytest.ini_options] asyncio_mode = "auto"``).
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
