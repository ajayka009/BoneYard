"""Tests for `BONEYARD_BROKER_MODE=embedded` in the Core_Engine entry point (task 26.5;
Requirements 27.3, 27.6, 27.7, 27.8).

The fake plugin, entry point, and `serve` stub follow `tests/test_main.py`. No test opens a
network connection: the embedded broker is in-process, and the Dashboard `serve` step returns
at once.
"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from boneyard_testkit.test_plugin import CoreTestPlugin
from core_engine.clock import SystemClock
from core_engine.container import Engine
from core_engine.main import main, make_transport_factories, prepare
from core_engine.mqtt.embedded import EmbeddedBroker, EmbeddedTransport
from core_engine.settings import BoneyardSettings, BrokerMode

SIM_ENV = {"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"}
EMBEDDED_ENV = {**SIM_ENV, "BONEYARD_BROKER_MODE": "embedded"}


class _EntryPoint:
    def __init__(self, name: str, target: Any) -> None:
        self.name = name
        self._target = target

    def load(self) -> Any:
        return self._target


def _eps() -> list[_EntryPoint]:
    return [_EntryPoint("app1", CoreTestPlugin), _EntryPoint("app2", CoreTestPlugin)]


class _Recorder:
    def __init__(self) -> None:
        self.engines: list[Engine] = []

    async def __call__(self, engine: Engine, host: str, port: int) -> None:
        assert engine.core_transport.is_connected  # started before serving
        self.engines.append(engine)


async def _noop_serve(engine: Engine, host: str, port: int) -> None:
    return None


def test_embedded_factories_share_one_broker_and_deliver_between_clients() -> None:
    settings = BoneyardSettings.load(EMBEDDED_ENV)
    device, core = make_transport_factories(settings, SystemClock())

    broker = device.__self__  # the bound method's owner
    assert isinstance(broker, EmbeddedBroker)
    assert core.__self__ is broker

    async def scenario() -> tuple[bytes, bool]:
        sub = device()
        pub = core()
        assert isinstance(sub, EmbeddedTransport) and isinstance(pub, EmbeddedTransport)
        await sub.connect("sim-unit1")
        await sub.subscribe("fleet/units/unit1/telemetry", 1)
        await sub.subscribe("fleet/units/unit1/cmd", 1)
        await pub.connect("boneyard-core")
        await pub.publish("fleet/units/unit1/telemetry", b"telemetry", 1)
        msg = await asyncio.wait_for(anext(sub.messages()), 1)
        # The Core_Engine's id is the only one the ACL lets write command topics (27.5).
        await pub.publish("fleet/units/unit1/cmd", b"cmd", 1)
        await sub.publish("fleet/units/unit1/cmd", b"forged", 1)
        await asyncio.sleep(0)
        cmd_seen = sub.pending_count() == 1  # only the core's cmd, not the device's forgery
        return msg.payload, cmd_seen

    payload, cmd_seen = asyncio.run(scenario())
    assert payload == b"telemetry"
    assert cmd_seen


def test_hosted_embedded_skips_broker_conf_and_url_checks(tmp_path: Path) -> None:
    # The hosted conf file does not exist and the broker URL is not loopback. Both would be
    # startup errors in external mode, but embedded mode has no broker file or URL (27.6).
    env = {
        **EMBEDDED_ENV,
        "BONEYARD_HOSTED": "true",
        "BONEYARD_BROKER_URL": "mqtt://10.0.0.5:1883",
    }
    settings, plugin, chat_model = prepare(
        environ=env,
        entry_points=_eps(),
        hosted_broker_conf=tmp_path / "absent.conf",
    )
    assert settings.BROKER_MODE is BrokerMode.EMBEDDED
    assert settings.HOSTED is True
    assert chat_model is None


def test_sim_embedded_runs_without_transport_factories() -> None:
    rec = _Recorder()
    err = io.StringIO()
    code = main(
        ["--port", "8124"],
        environ=EMBEDDED_ENV,
        entry_points=_eps(),
        serve=rec,
        stderr=err,
    )
    assert code == 0, err.getvalue()
    (engine,) = rec.engines
    assert isinstance(engine.core_transport, EmbeddedTransport)
    assert engine.core_transport.client_id == "boneyard-core"
    assert engine.simulator is not None
    assert not engine.core_transport.is_connected  # stopped after serve returned


def test_dashboard_listening_log_names_embedded_mode() -> None:
    with capture_logs() as logs:
        code = main(
            [],
            environ=EMBEDDED_ENV,
            entry_points=_eps(),
            serve=_noop_serve,
            stderr=io.StringIO(),
        )
    assert code == 0
    (entry,) = [e for e in logs if e["event"] == "dashboard_listening"]
    assert entry["broker_mode"] == "embedded"
    assert "broker_host" not in entry and "broker_port" not in entry


def test_dashboard_listening_log_names_external_endpoint_without_credentials() -> None:
    from boneyard_testkit.broker import InMemoryBroker

    broker = InMemoryBroker()
    env = {
        **SIM_ENV,
        "BONEYARD_BROKER_URL": "mqtt://broker.lan:1884",
        "BONEYARD_BROKER_USER": "boneyard-core",
        "BONEYARD_BROKER_PASSWORD": "not-a-real-password",
    }
    with capture_logs() as logs:
        code = main(
            [],
            environ=env,
            entry_points=_eps(),
            serve=_noop_serve,
            transport_factories=(broker.client, broker.client),
            stderr=io.StringIO(),
        )
    assert code == 0
    (entry,) = [e for e in logs if e["event"] == "dashboard_listening"]
    assert entry["broker_mode"] == "external"
    assert entry["broker_host"] == "broker.lan" and entry["broker_port"] == 1884
    assert "not-a-real-password" not in repr(logs)
