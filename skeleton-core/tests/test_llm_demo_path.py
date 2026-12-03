"""Optional Anthropic LLM demo path (task 30.1; Requirements 30.1–30.6).

The real `langchain-anthropic` package is not installed in the test environment and is not
needed: a stub module named `langchain_anthropic` is put into `sys.modules` for each test. The
stub records its constructor arguments and never opens a connection. The API key used here is a
test-only value (`sk-test-SECRET123`), and the tests check that it appears in no log entry, no
startup message, no `engine_status`, and no Dashboard snapshot.
"""
from __future__ import annotations

import io
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.test_plugin import CoreTestPlugin
from core_engine.agent.fallback import AgentMode, ModeReason
from core_engine.container import Engine
from core_engine.llm import build_chat_model
from core_engine.main import main, prepare
from core_engine.settings import BoneyardSettings
from ui_components.protocol import EngineStatusPayload

KEY = "sk-test-SECRET123"  # test-only value, not a credential
MODEL = "claude-test-model"
FAKE_TOKEN = "t" * 40  # test-only operator token for HARDWARE mode
SIM_ENV = {"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"}
LLM_ENV = {
    **SIM_ENV,
    "BONEYARD_LLM_PROVIDER": "anthropic",
    "BONEYARD_LLM_API_KEY": KEY,
    "BONEYARD_LLM_MODEL": MODEL,
}


class _EntryPoint:
    def __init__(self, name: str, target: Any) -> None:
        self.name = name
        self._target = target

    def load(self) -> Any:
        return self._target


def _eps() -> list[_EntryPoint]:
    return [_EntryPoint("app1", CoreTestPlugin), _EntryPoint("app2", CoreTestPlugin)]


class _ChatAnthropic:
    """Stand-in for `langchain_anthropic.ChatAnthropic`: records its constructor kwargs and
    supports the `bind_tools` / `bind` calls that the Foreman graph makes."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ChatAnthropic:
        return self

    def bind(self, **kwargs: Any) -> _ChatAnthropic:
        return self


@pytest.fixture
def stub_anthropic(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.ModuleType]:
    module = types.ModuleType("langchain_anthropic")
    module.ChatAnthropic = _ChatAnthropic  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "langchain_anthropic", module)
    yield module


def _run_engine(env: dict[str, str], *, after_start: Any = None) -> tuple[int, str, list[Engine], Any]:
    """Run the Core_Engine entry point with a fake Dashboard serve step. Returns the exit code,
    the captured stderr, the engines seen, and the captured structlog entries."""
    engines: list[Engine] = []
    broker = InMemoryBroker()

    async def serve(engine: Engine, host: str, port: int) -> None:
        if after_start is not None:
            after_start(engine)
        engines.append(engine)

    err = io.StringIO()
    with capture_logs() as logs:
        code = main(
            [],
            environ=env,
            entry_points=_eps(),
            serve=serve,
            transport_factories=(broker.client, broker.client),
            stderr=err,
        )
    return code, err.getvalue(), engines, logs


# --- the provider model (30.2) -----------------------------------------------------------------


def test_anthropic_model_gets_secret_key_timeout_and_no_retries(stub_anthropic: types.ModuleType) -> None:
    settings = BoneyardSettings.load(LLM_ENV)
    model = build_chat_model(settings)
    assert isinstance(model, _ChatAnthropic)
    kwargs = model.kwargs
    assert kwargs["model"] == MODEL
    assert isinstance(kwargs["api_key"], SecretStr)
    assert kwargs["api_key"].get_secret_value() == KEY
    assert kwargs["timeout"] == 15.0
    assert kwargs["max_retries"] == 0
    assert kwargs["max_tokens"] == settings.LLM_MAX_OUTPUT_TOKENS


# --- startup logs and status never carry the key (30.5) ----------------------------------------


def test_prepare_builds_the_model_and_logs_no_key(stub_anthropic: types.ModuleType) -> None:
    with capture_logs() as logs:
        _settings, _plugin, chat_model = prepare(environ=LLM_ENV, entry_points=_eps())
    assert isinstance(chat_model, _ChatAnthropic)
    assert KEY not in repr(logs)


def test_running_engine_reports_provider_and_model_without_the_key(stub_anthropic: types.ModuleType) -> None:
    code, err, engines, logs = _run_engine(LLM_ENV)
    assert code == 0, err
    (engine,) = engines

    status = engine.runner.engine_status
    assert status.agent_mode is AgentMode.LLM
    assert status.reason is ModeReason.LLM_CONFIGURED
    assert status.llm_provider == "anthropic"
    assert status.llm_model == MODEL

    payload = EngineStatusPayload.from_status(status)
    assert payload.llm_provider == "anthropic" and payload.llm_model == MODEL
    assert KEY not in payload.model_dump_json()

    # The Dashboard snapshot carries the same status, and no log line or stderr text has the key.
    assert engine.hub.snapshot_message().engine_status.llm_model == MODEL
    assert KEY not in engine.hub.snapshot_message().model_dump_json()
    assert KEY not in repr(logs)
    assert KEY not in err


# --- fallback and no-model modes report no LLM fields (30.4) -----------------------------------


def test_sim_without_key_reports_scripted_fallback_with_no_llm_fields() -> None:
    code, err, engines, _ = _run_engine(SIM_ENV)
    assert code == 0, err
    (engine,) = engines
    status = engine.runner.engine_status
    assert status.agent_mode is AgentMode.SCRIPTED_FALLBACK
    assert status.reason is ModeReason.NO_LLM_CONFIGURED
    assert status.llm_provider is None and status.llm_model is None
    payload = EngineStatusPayload.from_status(status).model_dump()
    assert payload["llm_provider"] is None and payload["llm_model"] is None


def test_hardware_without_key_reports_llm_mode_with_no_llm_fields() -> None:
    env = {"BONEYARD_RUN_MODE": "HARDWARE", "BONEYARD_APP": "app2", "BONEYARD_OPERATOR_TOKEN": FAKE_TOKEN}
    code, err, engines, _ = _run_engine(env)
    assert code == 0, err
    (engine,) = engines
    status = engine.runner.engine_status
    assert status.agent_mode is AgentMode.LLM  # no fallback in HARDWARE (26.7)
    assert status.reason is ModeReason.NO_LLM_CONFIGURED
    assert status.llm_provider is None and status.llm_model is None


def test_fallback_switch_clears_the_llm_fields(stub_anthropic: types.ModuleType) -> None:
    def switch(engine: Engine) -> None:
        # The budget-exhaustion switch (26.6) is what a run triggers; call it directly here.
        assert engine.runner.engine_status.llm_model == MODEL
        engine.runner._switch_to_fallback(ModeReason.BUDGET_EXHAUSTED)

    code, err, engines, _ = _run_engine(LLM_ENV, after_start=switch)
    assert code == 0, err
    (engine,) = engines
    status = engine.runner.engine_status
    assert status.agent_mode is AgentMode.SCRIPTED_FALLBACK
    assert status.llm_provider is None and status.llm_model is None
