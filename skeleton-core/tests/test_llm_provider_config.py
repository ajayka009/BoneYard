"""OpenAI-compatible LLM provider configuration (task 38.1; Requirements 38.1-38.7).

The real `langchain-openai` package is not installed and is not needed: tests inject a stub
module named `langchain_openai` through `sys.modules`, following the pattern of
`test_llm_demo_path.py`. The stub records its constructor arguments and never opens a
connection. Test key and base-URL credentials are dummy values; the tests assert that they
appear in no error, log, `engine_status`, or Dashboard payload.
"""
from __future__ import annotations

import io
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.test_plugin import CoreTestPlugin
from core_engine.agent.fallback import AgentMode
from core_engine.container import Engine
from core_engine.llm import LlmConfigError, build_chat_model, llm_setting_errors
from core_engine.main import main
from core_engine.settings import BoneyardSettings, SettingsError
from pydantic import SecretStr
from structlog.testing import capture_logs
from ui_components.protocol import EngineStatusPayload

KEY = "sk-test-SECRET123"  # test-only value, not a credential
MODEL = "openai-compatible-test-model"
BASE_URL = "https://llm.example.test/v1"
BASE_URL_WITH_CREDENTIALS = "https://user:pw-SECRET456@llm.example.test/v1"
PASSWORD = "pw-SECRET456"
SIM_ENV = {"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"}
COMPAT_ENV = {
    **SIM_ENV,
    "BONEYARD_LLM_PROVIDER": "openai-compatible",
    "BONEYARD_LLM_BASE_URL": BASE_URL,
    "BONEYARD_LLM_API_KEY": KEY,
    "BONEYARD_LLM_MODEL": MODEL,
}


class _ChatOpenAI:
    """Stand-in for `langchain_openai.ChatOpenAI`: records kwargs, supports `bind_tools`."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ChatOpenAI:
        return self

    def bind(self, **kwargs: Any) -> _ChatOpenAI:
        return self


@pytest.fixture
def stub_openai(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.ModuleType]:
    module = types.ModuleType("langchain_openai")
    module.ChatOpenAI = _ChatOpenAI  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "langchain_openai", module)
    yield module


class _EntryPoint:
    def __init__(self, name: str, target: Any) -> None:
        self.name = name
        self._target = target

    def load(self) -> Any:
        return self._target


def _eps() -> list[_EntryPoint]:
    return [_EntryPoint("app1", CoreTestPlugin), _EntryPoint("app2", CoreTestPlugin)]


# --- settings: provider and base URL parsing (38.1, 38.3) -------------------------------------


def test_openai_compatible_provider_value_is_accepted() -> None:
    settings = BoneyardSettings.load(COMPAT_ENV)
    assert settings.LLM_PROVIDER is not None
    assert settings.LLM_PROVIDER.value == "openai-compatible"
    assert settings.LLM_BASE_URL == BASE_URL
    assert settings.llm_configured is True


def test_openai_compatible_without_key_stays_unconfigured() -> None:
    env = {k: v for k, v in COMPAT_ENV.items() if k != "BONEYARD_LLM_API_KEY"}
    settings = BoneyardSettings.load(env)
    assert settings.llm_configured is False


@pytest.mark.parametrize(
    "base_url",
    [
        "ftp://llm.example.test/v1",
        BASE_URL_WITH_CREDENTIALS,
        "https://",
        "not a url",
    ],
)
def test_invalid_base_url_names_the_setting_without_echoing_it(base_url: str) -> None:
    with pytest.raises(SettingsError) as info:
        BoneyardSettings.load({**COMPAT_ENV, "BONEYARD_LLM_BASE_URL": base_url})

    assert info.value.settings == ("BONEYARD_LLM_BASE_URL",)
    message = str(info.value.errors[0])
    assert message.startswith("BONEYARD_LLM_BASE_URL: ")
    assert base_url not in message
    assert "SECRET" not in message


# --- llm_setting_errors names each missing setting (38.2-38.4) --------------------------------


def test_missing_base_url_names_the_setting() -> None:
    env = {k: v for k, v in COMPAT_ENV.items() if k != "BONEYARD_LLM_BASE_URL"}
    settings = BoneyardSettings.load(env)
    errors = llm_setting_errors(settings)
    assert len(errors) == 1
    assert errors[0].startswith("BONEYARD_LLM_BASE_URL: ")


def test_missing_model_names_the_setting() -> None:
    env = {k: v for k, v in COMPAT_ENV.items() if k != "BONEYARD_LLM_MODEL"}
    settings = BoneyardSettings.load(env)
    errors = llm_setting_errors(settings)
    assert len(errors) == 1
    assert errors[0].startswith("BONEYARD_LLM_MODEL: ")
    assert KEY not in errors[0]


def test_missing_key_names_the_setting() -> None:
    env = {k: v for k, v in COMPAT_ENV.items() if k != "BONEYARD_LLM_API_KEY"}
    settings = BoneyardSettings.load(env)
    errors = llm_setting_errors(settings)
    assert len(errors) == 1
    assert errors[0].startswith("BONEYARD_LLM_API_KEY: ")


def test_all_missing_values_are_named_together() -> None:
    settings = BoneyardSettings.load({**SIM_ENV, "BONEYARD_LLM_PROVIDER": "openai-compatible"})
    errors = llm_setting_errors(settings)
    assert [e.split(":", 1)[0] for e in errors] == [
        "BONEYARD_LLM_BASE_URL",
        "BONEYARD_LLM_MODEL",
        "BONEYARD_LLM_API_KEY",
    ]


# --- build_chat_model (38.2, 38.5) ------------------------------------------------------------


def test_build_chat_model_passes_base_url_secret_key_and_limits(
    stub_openai: types.ModuleType,
) -> None:
    settings = BoneyardSettings.load(COMPAT_ENV)
    model = build_chat_model(settings)
    assert isinstance(model, _ChatOpenAI)
    kwargs = model.kwargs
    assert kwargs["model"] == MODEL
    assert kwargs["base_url"] == BASE_URL
    assert isinstance(kwargs["api_key"], SecretStr)
    assert kwargs["api_key"].get_secret_value() == KEY
    assert kwargs["timeout"] == 15.0
    assert kwargs["max_retries"] == 0
    assert kwargs["max_tokens"] == settings.LLM_MAX_OUTPUT_TOKENS


def test_missing_langchain_openai_names_the_package_and_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "langchain_openai", None)  # import raises ImportError
    settings = BoneyardSettings.load(COMPAT_ENV)
    with pytest.raises(LlmConfigError) as info:
        build_chat_model(settings)
    message = str(info.value)
    assert "langchain-openai" in message
    assert "BONEYARD_LLM_PROVIDER=openai-compatible" in message
    assert KEY not in message
    assert BASE_URL not in message


def test_anthropic_provider_gets_no_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class ChatAnthropic:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

        def bind_tools(self, tools: Any) -> ChatAnthropic:
            return self

    monkeypatch.setitem(
        sys.modules, "langchain_anthropic", types.SimpleNamespace(ChatAnthropic=ChatAnthropic)
    )
    settings = BoneyardSettings.load(
        {
            **SIM_ENV,
            "BONEYARD_LLM_PROVIDER": "anthropic",
            "BONEYARD_LLM_API_KEY": KEY,
            "BONEYARD_LLM_MODEL": "claude-test-model",
        }
    )
    model = build_chat_model(settings)
    assert isinstance(model, ChatAnthropic)
    assert "base_url" not in captured


# --- startup and engine status never expose key or base URL credentials (38.5, 38.6) ----------


def test_startup_reports_missing_settings_without_secret_values() -> None:
    env = {
        **SIM_ENV,
        "BONEYARD_LLM_PROVIDER": "openai-compatible",
        "BONEYARD_LLM_API_KEY": KEY,
        "BONEYARD_LLM_BASE_URL": BASE_URL,
    }
    engines: list[Engine] = []

    async def serve(engine: Engine, host: str, port: int) -> None:
        engines.append(engine)

    err = io.StringIO()
    with capture_logs() as logs:
        code = main(
            [],
            environ=env,
            entry_points=_eps(),
            serve=serve,
            transport_factories=(InMemoryBroker().client, InMemoryBroker().client),
            stderr=err,
        )
    assert code != 0
    assert "BONEYARD_LLM_MODEL" in err.getvalue()
    assert KEY not in err.getvalue()
    assert KEY not in repr(logs)
    assert engines == []


def test_engine_status_reports_provider_and_model_without_base_url_or_key(
    stub_openai: types.ModuleType,
) -> None:
    engines: list[Engine] = []

    async def serve(engine: Engine, host: str, port: int) -> None:
        engines.append(engine)

    err = io.StringIO()
    with capture_logs() as logs:
        code = main(
            [],
            environ={**COMPAT_ENV, "BONEYARD_LLM_BASE_URL": BASE_URL_WITH_CREDENTIALS},
            entry_points=_eps(),
            serve=serve,
            transport_factories=(InMemoryBroker().client, InMemoryBroker().client),
            stderr=err,
        )
    # Embedded credentials in the base URL are rejected by settings (38.3).
    assert code != 0
    assert KEY not in err.getvalue()
    assert BASE_URL_WITH_CREDENTIALS not in err.getvalue()
    assert PASSWORD not in err.getvalue()
    assert KEY not in repr(logs)
    assert engines == []


def test_running_engine_status_has_provider_and_model_only(
    stub_openai: types.ModuleType,
) -> None:
    engines: list[Engine] = []

    async def serve(engine: Engine, host: str, port: int) -> None:
        engines.append(engine)

    err = io.StringIO()
    with capture_logs() as logs:
        code = main(
            [],
            environ=COMPAT_ENV,
            entry_points=_eps(),
            serve=serve,
            transport_factories=(InMemoryBroker().client, InMemoryBroker().client),
            stderr=err,
        )
    assert code == 0, err.getvalue()
    (engine,) = engines
    status = engine.runner.engine_status
    assert status.agent_mode is AgentMode.LLM
    assert status.llm_provider == "openai-compatible"
    assert status.llm_model == MODEL

    payload = EngineStatusPayload.from_status(status)
    assert payload.llm_provider == "openai-compatible"
    assert payload.llm_model == MODEL
    dumped = payload.model_dump_json()
    assert KEY not in dumped
    assert BASE_URL not in dumped
    assert KEY not in engine.hub.snapshot_message().model_dump_json()
    assert KEY not in repr(logs)
    assert KEY not in err.getvalue()
