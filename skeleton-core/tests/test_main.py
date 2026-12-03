"""Tests for the Core_Engine entry point, the hosted self-check, and LLM provider construction
(task 11.3; Requirements 11.1–11.6, 11.10, 26.6, 26.7).

No test reads real credentials or opens an outbound connection: settings come from explicit
mappings, the plugin comes from a fake entry point, MQTT clients are `InMemoryBroker` clients,
and the Dashboard `serve` step is a fake that returns at once.
"""
from __future__ import annotations

import io
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.test_plugin import CoreTestPlugin
from core_engine.container import Engine
from core_engine.hosted import (
    DEFAULT_HOSTED_BROKER_CONF,
    check_hosted_broker_conf,
    check_hosted_broker_conf_text,
    check_hosted_broker_url,
)
from core_engine.llm import LlmConfigError, build_chat_model
from core_engine.main import (
    EXIT_CONFIG_ERROR,
    broker_endpoint,
    main,
    make_transport_factories,
)
from core_engine.clock import SystemClock
from core_engine.mqtt.transport import AiomqttTransport, ReconnectingTransport
from core_engine.settings import BoneyardSettings

FAKE_TOKEN = "t" * 40  # test-only value, not a credential


class _EntryPoint:
    def __init__(self, name: str, target: Any) -> None:
        self.name = name
        self._target = target

    def load(self) -> Any:
        return self._target


def _eps(plugin_cls: Any = CoreTestPlugin) -> list[_EntryPoint]:
    return [_EntryPoint("app1", plugin_cls), _EntryPoint("app2", plugin_cls)]


class _CountingFactories:
    def __init__(self) -> None:
        self.broker = InMemoryBroker()
        self.calls = 0

    def make(self) -> Any:
        self.calls += 1
        return self.broker.client()

    @property
    def pair(self) -> tuple[Any, Any]:
        return (self.make, self.make)


class _Recorder:
    def __init__(self) -> None:
        self.engines: list[Engine] = []
        self.binds: list[tuple[str, int]] = []

    async def __call__(self, engine: Engine, host: str, port: int) -> None:
        assert engine.core_transport.is_connected  # started before serving
        self.engines.append(engine)
        self.binds.append((host, port))


def _run(env: dict[str, str], argv: list[str] | None = None, *, eps: Any = None,
         factories: _CountingFactories | None = None) -> tuple[int, str, _Recorder, _CountingFactories]:
    rec = _Recorder()
    f = factories or _CountingFactories()
    err = io.StringIO()
    code = main(
        argv or [],
        environ=env,
        entry_points=eps if eps is not None else _eps(),
        serve=rec,
        transport_factories=f.pair,
        stderr=err,
    )
    return code, err.getvalue(), rec, f


SIM_ENV = {"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"}


# --- end-to-end startup ---------------------------------------------------------------------


def test_sim_starts_engine_with_simulator_and_serves_dashboard() -> None:
    code, err, rec, f = _run(SIM_ENV, ["--port", "8123"])
    assert code == 0, err
    (engine,) = rec.engines
    assert engine.simulator is not None
    assert rec.binds == [("127.0.0.1", 8123)]
    assert f.calls >= 2  # Core_Engine client plus simulator device clients
    assert not engine.core_transport.is_connected  # stopped after serve returned


def test_hardware_starts_without_simulator() -> None:
    env = {"BONEYARD_RUN_MODE": "HARDWARE", "BONEYARD_APP": "app2", "BONEYARD_OPERATOR_TOKEN": FAKE_TOKEN}
    code, err, rec, f = _run(env)
    assert code == 0, err
    (engine,) = rec.engines
    assert engine.simulator is None
    assert f.calls == 1  # only the Core_Engine client
    assert FAKE_TOKEN not in err


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({}, ["BONEYARD_RUN_MODE", "BONEYARD_APP"]),
        ({"BONEYARD_RUN_MODE": "HARDWARE", "BONEYARD_APP": "app1"}, ["BONEYARD_OPERATOR_TOKEN"]),
        ({"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app3", "BONEYARD_VERTICAL_CONFLICT_BAND_FT": "2000"},
         ["BONEYARD_APP", "BONEYARD_VERTICAL_CONFLICT_BAND_FT"]),
    ],
)
def test_invalid_settings_exit_before_any_connection(env: dict[str, str], named: list[str]) -> None:
    code, err, rec, f = _run(env)
    assert code == EXIT_CONFIG_ERROR
    for name in named:
        assert name in err
    assert rec.engines == [] and f.calls == 0


def test_short_operator_token_is_not_echoed() -> None:
    secret = "short-secret-value"
    code, err, _, f = _run({**SIM_ENV, "BONEYARD_OPERATOR_TOKEN": secret})
    assert code == EXIT_CONFIG_ERROR
    assert "BONEYARD_OPERATOR_TOKEN" in err and secret not in err
    assert f.calls == 0


def test_hosted_hardware_is_refused() -> None:
    env = {"BONEYARD_RUN_MODE": "HARDWARE", "BONEYARD_APP": "app1", "BONEYARD_HOSTED": "true",
           "BONEYARD_OPERATOR_TOKEN": FAKE_TOKEN}
    code, err, rec, f = _run(env)
    assert code == EXIT_CONFIG_ERROR
    assert "HARDWARE mode is not permitted in the hosted deployment" in err
    assert f.calls == 0


def test_hosted_sim_with_the_shipped_conf_starts() -> None:
    code, err, rec, _ = _run({**SIM_ENV, "BONEYARD_HOSTED": "true"})
    assert code == 0, err
    assert rec.engines[0].simulator is not None


def test_hosted_refuses_bridge_conf_and_external_endpoints(tmp_path: Path) -> None:
    conf = tmp_path / "hosted.conf"
    conf.write_text("listener 1883 0.0.0.0\nconnection upstream\naddress broker.example.org:1883\n")
    env = {**SIM_ENV, "BONEYARD_HOSTED": "true", "BONEYARD_BROKER_URL": "mqtt://10.0.0.5:1883"}
    code, err, rec, f = _run(env, ["--hosted-broker-conf", str(conf), "--host", "0.0.0.0"])
    assert code == EXIT_CONFIG_ERROR
    assert "connection upstream" in err
    assert "non-loopback address '0.0.0.0'" in err
    assert "BONEYARD_BROKER_URL" in err
    assert "--host" in err
    assert f.calls == 0


def test_plugin_setting_errors_are_reported() -> None:
    class _Bad(CoreTestPlugin):
        def __init__(self, settings: Any) -> None:
            super().__init__(settings, setting_errors=["BONEYARD_OVERWATCH_DURATION_S: out of range"])

    code, err, _, f = _run(SIM_ENV, eps=_eps(_Bad))
    assert code == EXIT_CONFIG_ERROR
    assert "BONEYARD_OVERWATCH_DURATION_S" in err and f.calls == 0


def test_missing_fallback_policy_names_the_active_app() -> None:
    class _NoPolicy(CoreTestPlugin):
        def scripted_fallback_policy(self) -> Any:
            return None

    code, err, _, f = _run(SIM_ENV, eps=_eps(_NoPolicy))
    assert code == EXIT_CONFIG_ERROR
    assert "app1" in err and "Scripted_Fallback_Policy" in err and f.calls == 0


# --- hosted self-check ------------------------------------------------------------------------


def test_shipped_hosted_conf_passes() -> None:
    assert check_hosted_broker_conf(DEFAULT_HOSTED_BROKER_CONF) == []


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("connection cloud\n", "bridge 'connection cloud'"),
        ("addresses a:1883\n", "bridge 'addresses'"),
        ("listener 1883\n", "binds every interface"),
        ("listener 1883 192.168.1.10\n", "non-loopback address"),
        ("port 1883\n", "'port' default listener"),
        ("port 1883\nbind_address 0.0.0.0\n", "'port' default listener"),
        ("bind_interface eth0\n", "bind_interface 'eth0'"),
        ("include_dir /etc/mosquitto/conf.d\n", "include_dir"),
    ],
)
def test_hosted_conf_violations(text: str, fragment: str) -> None:
    violations = check_hosted_broker_conf_text("listener 1883 127.0.0.1\n" + text, "x.conf")
    assert violations and any(fragment in str(v) for v in violations)
    assert all(v.line == 2 or "'port' default" in v.detail for v in violations)


@pytest.mark.parametrize(
    "text",
    [
        "listener 1883 127.0.0.1\n# connection commented-out\n",
        "listener 1883 localhost\nlistener 1884 ::1\nlistener 0 /run/mosquitto.sock\n",
        "port 1883\nbind_address 127.0.0.1\n",
        "",
    ],
)
def test_hosted_conf_loopback_only_passes(text: str) -> None:
    assert check_hosted_broker_conf_text(text) == []


def test_missing_hosted_conf_is_a_violation(tmp_path: Path) -> None:
    (v,) = check_hosted_broker_conf(tmp_path / "absent.conf")
    assert "cannot read" in v.detail


def test_hosted_broker_url_must_be_loopback() -> None:
    assert check_hosted_broker_url("mqtt://127.0.0.1:1883") == []
    assert check_hosted_broker_url("mqtt://localhost:1883") == []
    assert check_hosted_broker_url("mqtts://broker.example.org:8883")


# --- MQTT client construction -----------------------------------------------------------------


def test_transport_factories_use_configured_endpoint_without_connecting() -> None:
    settings = BoneyardSettings.load({
        **SIM_ENV,
        "BONEYARD_BROKER_URL": "mqtt://broker.lan:1884",
        "BONEYARD_BROKER_USER": "boneyard-core",
        "BONEYARD_BROKER_PASSWORD": "not-a-real-password",
    })
    device, core = make_transport_factories(settings, SystemClock())
    t = device()
    assert isinstance(t, AiomqttTransport) and not t.is_connected
    assert (t._hostname, t._port, t._username, t._password) == (
        "broker.lan", 1884, "boneyard-core", "not-a-real-password")
    assert isinstance(core(), ReconnectingTransport)


def test_broker_endpoint_defaults() -> None:
    assert broker_endpoint("mqtt://127.0.0.1").port == 1883
    e = broker_endpoint("mqtts://broker.lan")
    assert e.port == 8883 and e.tls


# --- LLM provider construction ----------------------------------------------------------------


def _llm_settings(**extra: str) -> BoneyardSettings:
    return BoneyardSettings.load({**SIM_ENV, **extra})


def test_no_llm_configured_builds_no_model() -> None:
    assert build_chat_model(_llm_settings()) is None
    assert build_chat_model(_llm_settings(BONEYARD_LLM_PROVIDER="openai")) is None  # no key


def test_missing_provider_package_is_a_startup_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "langchain_anthropic", None)  # import raises ImportError
    s = _llm_settings(BONEYARD_LLM_PROVIDER="anthropic", BONEYARD_LLM_API_KEY="fake-key",
                      BONEYARD_LLM_MODEL="some-model")
    with pytest.raises(LlmConfigError, match="langchain-anthropic"):
        build_chat_model(s)


def test_provider_model_gets_secret_key_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class ChatOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

        def bind_tools(self, tools: Any) -> Any:
            return self

    monkeypatch.setitem(sys.modules, "langchain_openai", types.SimpleNamespace(ChatOpenAI=ChatOpenAI))
    s = _llm_settings(BONEYARD_LLM_PROVIDER="openai", BONEYARD_LLM_API_KEY="fake-key",
                      BONEYARD_LLM_MODEL="m", BONEYARD_LLM_MAX_OUTPUT_TOKENS="512")
    model = build_chat_model(s)
    assert isinstance(model, ChatOpenAI)
    assert isinstance(captured["api_key"], SecretStr)
    assert captured["max_tokens"] == 512 and captured["timeout"] == 15.0 and captured["max_retries"] == 0


def test_configured_provider_without_model_is_refused_at_startup() -> None:
    env = {**SIM_ENV, "BONEYARD_LLM_PROVIDER": "openai", "BONEYARD_LLM_API_KEY": "fake-key"}
    code, err, _, f = _run(env)
    assert code == EXIT_CONFIG_ERROR
    assert "BONEYARD_LLM_MODEL" in err and "fake-key" not in err and f.calls == 0
