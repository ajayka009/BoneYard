"""Tests for the composition root and the ScenarioHarness (task 9.3, Requirements 21.7, 21.8).

Full SIM stack on an InMemoryBroker and a FakeClock with a fake plugin; no LLM, no network,
no credentials.
"""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest
from pydantic import BaseModel

from boneyard_testkit.scenario import (
    FakeClock,
    InMemoryBroker,
    ScenarioHarness,
    ScenarioTimeout,
    ScriptedChatModel,
    harness_settings,
    scripted_call,
)
from boneyard_testkit.test_plugin import CoreTestPlugin
from core_engine.agent.fallback import AgentMode
from core_engine.container import build_engine, dashboard_urls
from core_engine.plugin import DashboardExtension, EventHandler, PanelSpec, Ticker
from core_engine.settings import BoneyardSettings
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.models import UnitStatus, WorldStateExtension


class _Counter(BaseModel, frozen=True):
    ticks: int = 0
    incidents_seen: int = 0


class _CounterExt(WorldStateExtension):
    key: ClassVar[str] = "test.counter"
    state_model: ClassVar[type[BaseModel]] = _Counter

    def initial(self) -> BaseModel:
        return _Counter()

    def on_tick(self, draft: WorldDraft, now: float) -> None:
        s = draft.ext(self.key)
        draft.set_ext(self.key, s.model_copy(update={"ticks": s.ticks + 1}))  # type: ignore[attr-defined]


def _count_incident(draft: WorldDraft, trigger: object) -> None:
    s = draft.ext(_CounterExt.key)
    draft.set_ext(_CounterExt.key, s.model_copy(update={"incidents_seen": s.incidents_seen + 1}))  # type: ignore[attr-defined]


def _unit1_at_d2(s: object) -> bool:
    u = s.units["unit1"]  # type: ignore[attr-defined]
    return u.node == "D2" and u.status is UnitStatus.IDLE


async def test_fallback_stack_dispatches_alert_end_to_end() -> None:
    async with ScenarioHarness() as h:
        assert h.runner.agent_mode is AgentMode.SCRIPTED_FALLBACK  # no LLM configured (26.6)
        assert await h.simulator.trigger_alert("SHORT")
        await h.wait_incident_status("IN_PROGRESS", "OPEN")
        await h.wait_until(_unit1_at_d2, what="unit1 at D2")
        routes = h.cmd_messages("fleet/units/unit1/cmd")
        assert len(routes) == 1
        assert h.approved_tool_calls() and h.approved_tool_calls()[0]["reason_code"] == "APPROVED"
        assert h.ungated_entries() == []
        assert h.engine.budget.run_used == 0  # the fallback counts no tokens


async def test_scripted_chat_model_drives_the_llm_slot() -> None:
    model = ScriptedChatModel(
        script=lambda t, s: [scripted_call("dispatch_unit", unit_id="unit2", destination="A3")]
        if t.kind == "NEW_INCIDENT"
        else []
    )
    async with ScenarioHarness(chat_model=model) as h:
        assert h.runner.agent_mode is AgentMode.LLM
        await h.simulator.trigger_alert("LONG")
        await h.wait_until(lambda s: s.units["unit2"].node == "A3", what="unit2 at A3")
        assert model.request_count >= 1
        assert h.engine.budget.run_used > 0
        assert h.ungated_entries() == []


async def test_registry_is_shared_by_world_gate_and_resolver() -> None:
    settings = harness_settings()
    plugin = CoreTestPlugin(settings)
    broker = InMemoryBroker()
    engine = build_engine(settings, plugin, broker.client, FakeClock(), None, web_dist=None)
    assert engine.world._tools is engine.registry  # noqa: SLF001
    assert engine.gate._registry is engine.registry  # noqa: SLF001
    assert engine.resolver.registry is engine.registry
    assert engine.simulator is not None


async def test_tickers_and_event_handlers_are_wired() -> None:
    plugin = CoreTestPlugin(
        extensions=[_CounterExt()],
        tickers=[Ticker("test.counter", 0.25)],
        event_handlers=[EventHandler("count", _count_incident, frozenset({"NEW_INCIDENT"}))],
    )
    async with ScenarioHarness(plugin) as h:
        await h.advance(1.0)
        assert h.snapshot().ext["test.counter"].ticks >= 3  # type: ignore[attr-defined]
        await h.simulator.trigger_alert("SHORT")
        await h.wait_until(lambda s: s.ext["test.counter"].incidents_seen == 1)  # type: ignore[attr-defined]


async def test_last_will_marks_a_killed_unit_offline() -> None:
    async with ScenarioHarness() as h:
        await h.advance(1.0)
        await h.simulator.kill("unit2")
        await h.wait_until(lambda s: s.units["unit2"].status is UnitStatus.OFFLINE)


async def test_websocket_hello_and_control_service(tmp_path: Path) -> None:
    ext = DashboardExtension(
        theme_css=tmp_path / "theme.css",
        panels=(PanelSpec("by-test-panel", "ui/dist/panels.js"),),
        ui_dist=tmp_path,
        control_labels={"sim.place_obstacle": "Inject test conflict"},
    )
    async with ScenarioHarness(CoreTestPlugin(dashboard=ext)) as h:
        ws = await h.connect_ws()
        hello = await ws.wait_for(lambda m: m.get("type") == "hello")
        assert hello["run_mode"] == "SIM"
        assert hello["aliases"] == {"unit1": "Test-01", "unit2": "Test-02"}
        assert hello["theme_url"] == "/app/theme.css"
        assert hello["panels"] == ["/app/panels.js"]
        assert hello["control_labels"] == {"sim.place_obstacle": "Inject test conflict"}
        assert hello["engine_status"]["agent_mode"] == "SCRIPTED_FALLBACK"
        await ws.wait_for(lambda m: m.get("type") == "snapshot")
        assert h.engine.controls is h.engine.dashboard._handler  # noqa: SLF001
        ws.send({"type": "sim.reset"})
        result = await ws.wait_for(lambda m: m.get("type") == "control_result")
        assert result["accepted"] is True and result["reason_code"] == "ACCEPTED"
        ws.send({"type": "sim.trigger_alert", "trigger": "SHORT"})
        result = await ws.wait_for(
            lambda m: m.get("type") == "control_result" and m["control"]["type"] == "sim.trigger_alert"
        )
        assert result["accepted"] is True and result["reason_code"] == "ACCEPTED"
        await h.wait_until(lambda s: len(s.incidents) == 1, what="alert Incident")


async def test_wait_until_times_out_with_status_and_validation() -> None:
    async with ScenarioHarness() as h:
        with pytest.raises(ScenarioTimeout, match="last Incident status: None; last Validation_Result: None"):
            await h.wait_until(lambda s: False, timeout_s=1.0)
        assert h.clock.now() >= 1.0


def test_hardware_build_has_no_simulator() -> None:
    settings = BoneyardSettings.load(
        {"BONEYARD_RUN_MODE": "HARDWARE", "BONEYARD_APP": "app1", "BONEYARD_OPERATOR_TOKEN": "x" * 40}
    )
    engine = build_engine(settings, CoreTestPlugin(settings), InMemoryBroker().client, FakeClock(), None, web_dist=None)
    assert engine.simulator is None
    assert engine.runner.fallback_enabled is False


def test_harness_refuses_llm_credentials() -> None:
    with pytest.raises(ValueError, match="no LLM"):
        harness_settings({"LLM_PROVIDER": "anthropic"})


def test_dashboard_urls_relative_to_ui_dist(tmp_path: Path) -> None:
    ext = DashboardExtension(
        theme_css=tmp_path / "css" / "theme.css",
        panels=(PanelSpec("by-a", "panels.js"), PanelSpec("by-b", "panels.js")),
        ui_dist=tmp_path,
    )
    assert dashboard_urls(ext) == ("/app/css/theme.css", ("/app/panels.js",))
    assert dashboard_urls(DashboardExtension()) == (None, ())
