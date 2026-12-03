"""Smoke test: every package of the design's repository structure is importable."""

from __future__ import annotations

import importlib

import pytest
from hypothesis import settings

PACKAGES = [
    "contracts",
    "core_engine",
    "core_engine.world_state",
    "core_engine.planning",
    "core_engine.gate",
    "core_engine.actions",
    "core_engine.agent",
    "core_engine.publishing",
    "core_engine.mqtt",
    "core_engine.operator",
    "core_engine.scenarios",
    "core_engine.boundary",
    "ui_components",
    "virtual_hardware",
    "mavlink_bridge",
    "boneyard_testkit",
    "boneyard_testkit.core_props",
    "boneyard_testkit.runner_props",
    "boneyard_testkit.d18_props",
    "boneyard_testkit.strategies",
]


@pytest.mark.parametrize("name", PACKAGES)
def test_package_importable(name: str) -> None:
    assert importlib.import_module(name) is not None


def test_mavlink_bridge_needs_no_pymavlink() -> None:
    # Requirement 9.17: the core runs without the optional `mavlink` extra.
    importlib.import_module("mavlink_bridge")


def test_default_hypothesis_profile() -> None:
    assert settings().max_examples >= 100
    assert settings().deadline is None
