"""BONEYARD_BROKER_MODE setting (Requirements 27.1, 27.2)."""
from __future__ import annotations

import pytest

from core_engine.settings import BoneyardSettings, BrokerMode, SettingsError

SIM_ENV = {"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"}
HARDWARE_ENV = {
    "BONEYARD_RUN_MODE": "HARDWARE",
    "BONEYARD_APP": "app1",
    "BONEYARD_OPERATOR_TOKEN": "x" * 40,
}


def test_absent_broker_mode_defaults_to_external() -> None:
    settings = BoneyardSettings.load(dict(SIM_ENV))

    assert settings.BROKER_MODE is BrokerMode.EXTERNAL


def test_embedded_broker_mode_loads_in_sim() -> None:
    settings = BoneyardSettings.load({**SIM_ENV, "BONEYARD_BROKER_MODE": "embedded"})

    assert settings.BROKER_MODE is BrokerMode.EMBEDDED


def test_external_broker_mode_loads_in_hardware() -> None:
    settings = BoneyardSettings.load({**HARDWARE_ENV, "BONEYARD_BROKER_MODE": "external"})

    assert settings.BROKER_MODE is BrokerMode.EXTERNAL


def test_embedded_broker_mode_is_refused_in_hardware() -> None:
    with pytest.raises(SettingsError) as info:
        BoneyardSettings.load({**HARDWARE_ENV, "BONEYARD_BROKER_MODE": "embedded"})

    assert info.value.settings == ("BONEYARD_BROKER_MODE",)
    assert str(info.value.errors[0]) == (
        "BONEYARD_BROKER_MODE: embedded is only allowed with BONEYARD_RUN_MODE=SIM"
    )


def test_unknown_broker_mode_names_the_setting() -> None:
    with pytest.raises(SettingsError) as info:
        BoneyardSettings.load({**SIM_ENV, "BONEYARD_BROKER_MODE": "mosquitto"})

    assert info.value.settings == ("BONEYARD_BROKER_MODE",)
    assert "must be one of: external, embedded" in str(info.value.errors[0])
