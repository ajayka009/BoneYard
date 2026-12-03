"""Composition root (design "Core_Engine concurrency model", "AppPlugin registration interface"
startup step 5; task 9.3).

`build_engine(settings, plugin, transport_factory, clock, chat_model)` wires one Core_Engine:

- one ToolRegistry (`build_tool_registry(plugin)`) shared by the World_State_Graph, the
  ActionResolver, and the gate (`plugin.create_gate(settings, clock, registry)`), so approvals
  apply the same `ToolSpec` effects the gate validated;
- the WorldStateGraph with the plugin's extensions and event handlers, whose `command_index` is
  the Command_Publisher's `known_command_ids()`;
- one Core_Engine MQTT client (`transport_factory()`), held for publishing only by the
  CommandPublisher; MqttIngress gets its `SubscribeOnlyTransport` view and feeds
  `WorldStateGraph.ingest`;
- the StalenessMonitor on the Clock and one periodic `AppTick` task per plugin Ticker;
- the Foreman (`plugin.create_foreman(ForemanDeps(...))`) with the plugin's
  Scripted_Fallback_Policy, and the CycleRunner with the run's `TokenBudget` and
  `CycleRateLimiter` (`limits_from_settings`) and `run_mode=settings.RUN_MODE`;
- the DashboardHub (Foreman trace sink, `engine_status` from the CycleRunner, app view model,
  theme, panels, control labels) and the FastAPI Dashboard app;
- the Virtual_Hardware_Simulator in `SIM` only, on clients from the same `transport_factory`.

- the `ControlService` (task 11.1) as the Dashboard server's `ControlHandler`, with the
  simulator handlers only in `SIM`; a test may pass its own `control_handler` instead.
- the `SystemActionScheduler` (task 11.2), started after the simulator, submitting `PAD_STATE`
  for the configured Vertiport_Pads at startup and on change, and sector `COMPLETE` on request,
  all through the shared resolver, the gate, and the CommandPublisher (6.7, 8.9).
- the `RecoveryCoordinator` (task 11.7, wired in 11.8), started after the scheduler and stopped
  before it, submitting the automatic `__recover__` through the scheduler (10.3, 10.9-10.17).
- task 11.8 wiring: `ControlService` handles `incident.*`, `unit.*`, and `fleet.*`; the E-Stop
  fast path reaches the gate and Command_Publisher through the SystemActionScheduler without
  the control lock (25.1); the server builds one `SessionRateLimiter` from
  `CONTROL_RATE_LIMIT` that keeps a window per session (26.12); and CycleRunner
  `engine_status` changes go to `DashboardHub.on_engine_status` (26.11).

- the `DemoScenarioRunner` (task 13.3) as `Engine.scenarios`, one per Core_Engine and shared by
  every session, whose port is the `ControlService` in `SIM` and None in `HARDWARE`; it has no
  task of its own until a run starts, and `aclose()` stops it first.

The Core_Engine entry point (`core_engine.main`, task 11.3) builds the real MQTT clients and
the LLM provider and calls `build_engine`. `UnwiredControlHandler`, which rejects every control with `NOT_ALLOWED`, stays available for
tests that need a handler that changes nothing.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog
from fastapi import FastAPI
from pydantic import BaseModel

from contracts.codec import MessageCodec
from core_engine.actions.models import ProposedAction, ReasonCode
from core_engine.actions.resolver import ActionResolver
from core_engine.actions.tools import ToolRegistry
from core_engine.agent.budget import CycleRateLimiter, TokenBudget, limits_from_settings
from core_engine.agent.cycle_runner import CycleRunner
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.agent.graph import TraceItem
from core_engine.agent.triggers import HoldingUnitResolver
from core_engine.clock import Clock
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.mqtt.transport import MqttTransport
from core_engine.operator.controls import ControlService
from core_engine.plugin import (
    AppPlugin,
    DashboardExtension,
    Ticker,
    build_tool_registry,
    fallback_policy_of,
)
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.recovery import RecoveryCoordinator
from core_engine.scenarios.runner import DemoScenarioRunner
from core_engine.settings import BoneyardSettings, RunMode
from core_engine.system_actions import SystemActionScheduler
from core_engine.world_state.graph import AppTick, WorldStateGraph
from core_engine.world_state.ingress import MqttIngress
from core_engine.world_state.staleness import StalenessMonitor
from ui_components.hub import DashboardHub, HubConfig
from ui_components.server import (
    DEFAULT_WEB_DIST,
    ControlHandler,
    ControlOutcome,
    ControlSession,
    create_dashboard_app,
)
from virtual_hardware.simulator import VirtualHardwareSimulator

__all__ = [
    "CORE_CLIENT_ID",
    "Engine",
    "UnwiredControlHandler",
    "build_engine",
    "dashboard_urls",
    "new_run_id",
]

_log = structlog.get_logger(__name__)

CORE_CLIENT_ID = "boneyard-core"

TransportFactory = Callable[[], MqttTransport]


def new_run_id() -> str:
    """A short per-run id, used in Incident ids and command ids (6.4)."""
    return "r" + uuid.uuid4().hex[:8]


class UnwiredControlHandler:
    """Placeholder `ControlHandler` until `ControlService` (task 11.1) is wired: rejects every
    control with `NOT_ALLOWED` and changes nothing."""

    async def handle(self, control: BaseModel, session: ControlSession) -> ControlOutcome:
        ctype = getattr(control, "type", type(control).__name__)
        return ControlOutcome(False, ReasonCode.NOT_ALLOWED, f"control {ctype!r} is not wired yet")


def dashboard_urls(ext: DashboardExtension) -> tuple[str | None, tuple[str, ...]]:
    """`hello.theme_url` and `hello.panels` for an app's DashboardExtension. Both are served from
    the app's `ui_dist` under `/app/`; paths are taken relative to `ui_dist` when possible, and a
    leading `ui/dist/` in a panel module is dropped."""

    def url(p: Path | str) -> str:
        path = Path(p)
        if ext.ui_dist is not None and path.is_absolute():
            try:
                path = path.relative_to(ext.ui_dist)
            except ValueError:
                path = Path(path.name)
        text = path.as_posix()
        if text.startswith("ui/dist/"):
            text = text[len("ui/dist/"):]
        return "/app/" + text.lstrip("/")

    theme = url(ext.theme_css) if ext.theme_css is not None else None
    panels: list[str] = []
    for panel in ext.panels:
        u = url(panel.module)
        if u not in panels:
            panels.append(u)
    return theme, tuple(panels)


@dataclass
class Engine:
    """One wired Core_Engine. `start()` launches its tasks; `aclose()` stops them."""

    settings: BoneyardSettings
    plugin: AppPlugin
    clock: Clock
    run_id: str
    registry: ToolRegistry
    world: WorldStateGraph
    core_transport: MqttTransport
    publisher: CommandPublisher
    ingress: MqttIngress
    staleness: StalenessMonitor
    gate: BasePolicyGate
    resolver: ActionResolver
    foreman: BaseForemanAgent
    runner: CycleRunner
    budget: TokenBudget
    rate_limiter: CycleRateLimiter
    hub: DashboardHub
    app: FastAPI
    simulator: VirtualHardwareSimulator | None
    controls: ControlService
    system_actions: SystemActionScheduler
    recovery: RecoveryCoordinator
    scenarios: DemoScenarioRunner
    tickers: tuple[Ticker, ...]
    trace_listeners: list[Callable[[TraceItem], None]] = field(default_factory=list)
    _tasks: list[asyncio.Task[Any]] = field(default_factory=list)
    _started: bool = False

    @property
    def dashboard(self) -> Any:
        """The `DashboardServer` behind the FastAPI app's `/ws` endpoint."""
        return self.app.state.dashboard

    def _on_trace(self, item: TraceItem) -> None:
        self.hub.trace_sink(item)
        for listener in list(self.trace_listeners):
            try:
                listener(item)
            except Exception:
                _log.exception("trace_listener_failed")

    async def start(self) -> None:
        """Start in dependency order: the World_State_Graph actor, the Core_Engine client and
        ingress (subscribed before any device connects), the staleness monitor, the CycleRunner,
        the hub, the app tickers, and last the simulator (SIM only)."""
        if self._started:
            raise RuntimeError("engine already started")
        self._started = True
        loop = asyncio.get_running_loop()
        self.world.start()
        await self.core_transport.connect(CORE_CLIENT_ID)
        await self.ingress.subscribe()
        self._tasks.append(loop.create_task(self._ingress_loop(), name="mqtt-ingress"))
        self.staleness.start()
        self.runner.start()
        self.hub.start()
        for ticker in self.tickers:
            self._tasks.append(loop.create_task(self._tick_loop(ticker), name=f"ticker-{ticker.key}"))
        if self.simulator is not None:
            await self.simulator.start()
        # After the simulator, so simulated pads are subscribed when the startup PAD_STATE goes
        # out (8.9: within 1 s of startup).
        self.system_actions.start()
        # The automatic RECOVER goes out through the SystemActionScheduler, so the coordinator
        # starts after it (10.3, 10.9-10.17).
        self.recovery.start()
        _log.info(
            "engine_started",
            app=self.plugin.name,
            run_mode=str(self.settings.RUN_MODE),
            run_id=self.run_id,
            agent_mode=str(self.runner.agent_mode),
        )

    async def _ingress_loop(self) -> None:
        async for received in self.core_transport.messages():
            await self.ingress.handle(received.topic, received.payload)

    async def _tick_loop(self, ticker: Ticker) -> None:
        while True:
            await self.clock.sleep(ticker.period_s)
            try:
                r = await self.world.submit(AppTick(ticker.key, self.clock.now()))
                if not r.ok:
                    _log.warning("app_tick_refused", key=ticker.key, error=r.error)
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.exception("app_tick_failed", key=ticker.key)

    async def aclose(self) -> None:
        # First: a running scenario must issue no Scenario_Action while the rest shuts down.
        await self.scenarios.aclose()
        await self.recovery.aclose()
        await self.system_actions.aclose()
        if self.simulator is not None:
            try:
                await self.simulator.stop()
            except Exception:
                _log.exception("simulator_stop_failed")
        await self.runner.aclose()
        await self.hub.aclose()
        await self.staleness.aclose()
        tasks, self._tasks = self._tasks, []
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        if self.core_transport.is_connected:
            try:
                await self.core_transport.disconnect()
            except Exception:
                _log.exception("core_transport_disconnect_failed")
        await self.world.aclose()
        self._started = False


def build_engine(
    settings: BoneyardSettings,
    plugin: AppPlugin,
    transport_factory: TransportFactory,
    clock: Clock,
    chat_model: Any | None,
    *,
    run_id: str | None = None,
    control_handler: ControlHandler | None = None,
    web_dist: Path | None = DEFAULT_WEB_DIST,
    core_transport_factory: TransportFactory | None = None,
) -> Engine:
    """Wire a Core_Engine for `plugin` (not started). `chat_model` is a LangChain chat model
    supporting `bind_tools`, or None when no LLM is configured (SIM then runs the
    Scripted_Fallback_Policy, 26.6).

    `transport_factory` builds the simulator's device clients. The Core_Engine's own client
    comes from `core_transport_factory` when given (the entry point passes a reconnecting
    client there, design "Error Handling": Broker down on the Core side), else from
    `transport_factory`."""
    run_id = run_id or new_run_id()
    codec = MessageCodec()
    registry = build_tool_registry(plugin)
    fallback = fallback_policy_of(plugin, app=str(settings.APP))
    holding_unit: HoldingUnitResolver | None = getattr(plugin, "holding_unit", None)

    publisher_ref: list[CommandPublisher] = []
    world = WorldStateGraph(
        clock,
        plugin.world_state_extensions(),
        run_id=run_id,
        command_index=lambda: publisher_ref[0].known_command_ids() if publisher_ref else frozenset(),
        tools=registry,
        event_handlers=plugin.event_handlers(),
        vertical_conflict_band_ft=settings.VERTICAL_CONFLICT_BAND_FT,
    )
    # The SystemActionScheduler needs the publisher, so the publisher reaches the scheduler through
    # this reference (task 29.2). The reference is filled in below, before any command is sent.
    scheduler_ref: list[SystemActionScheduler] = []

    def note_publish_failed(action: ProposedAction) -> None:
        if scheduler_ref:
            scheduler_ref[0].note_publish_failed(action)

    core_transport = (core_transport_factory or transport_factory)()
    publisher = CommandPublisher(
        core_transport, world, codec, on_publish_failed=note_publish_failed
    )
    publisher_ref.append(publisher)
    ingress = MqttIngress(publisher.subscribe_only(), codec, world.ingest, clock)
    staleness = StalenessMonitor(world, clock)

    gate = plugin.create_gate(settings, clock, registry)
    resolver = ActionResolver(
        registry, run_id=run_id, vertical_conflict_band_ft=settings.VERTICAL_CONFLICT_BAND_FT
    )

    engine_ref: list[Engine] = []

    def trace(item: TraceItem) -> None:
        if engine_ref:
            engine_ref[0]._on_trace(item)

    foreman = plugin.create_foreman(
        ForemanDeps(
            world=world,
            gate=gate,
            resolver=resolver,
            publisher=publisher,
            clock=clock,
            chat_model=chat_model,
            trace=trace,
            holding_unit=holding_unit,
            max_output_tokens=settings.LLM_MAX_OUTPUT_TOKENS,
            fallback_policy=fallback,
        )
    )
    budget, rate_limiter = limits_from_settings(settings)

    simulator = None
    if settings.RUN_MODE is RunMode.SIM:
        simulator = VirtualHardwareSimulator(
            transport_factory,
            clock,
            codec=codec,
            step_interval_s=settings.SIM_STEP_INTERVAL_S,
            airborne_drain=settings.SIM_AIRBORNE_DRAIN,
            vertiport_pads=settings.VERTIPORT_PADS,
        )

    hub_ref: list[DashboardHub] = []
    runner = CycleRunner(
        foreman,
        world,
        publisher,
        clock,
        battery_thresholds=list(plugin.battery_thresholds()),
        budget=budget,
        rate_limiter=rate_limiter,
        run_mode=settings.RUN_MODE,
        on_engine_status=lambda status: hub_ref[0].on_engine_status(status) if hub_ref else None,
        # Provider and model names for the `engine_status` of LLM mode (30.4). Never the key.
        llm_provider=(
            settings.LLM_PROVIDER.value if chat_model is not None and settings.LLM_PROVIDER else None
        ),
        llm_model=settings.LLM_MODEL if chat_model is not None else None,
    )

    ext = plugin.dashboard_extension()
    theme_url, panels = dashboard_urls(ext)
    # Killed simulated Units for the Judge bar's Reconnect control (34.4). Only in SIM.
    sim_for_view = simulator
    hub = DashboardHub(
        world,
        clock,
        HubConfig(
            app=plugin.name,
            run_mode=settings.RUN_MODE,
            aliases=dict(plugin.aliases()),
            theme_url=theme_url,
            panels=panels,
            control_labels=dict(ext.control_labels),
        ),
        engine_status=runner.engine_status,
        holding_unit=holding_unit,
        app_viewmodel=ext.viewmodel,
        killed_units=(
            (lambda: frozenset(u for u in ("unit1", "unit2") if sim_for_view.is_killed(u)))
            if sim_for_view is not None
            else None
        ),
        placed_obstacles=(
            (lambda: sim_for_view.placed_obstacles) if sim_for_view is not None else None
        ),
    )
    hub_ref.append(hub)

    # Simulator handlers only in SIM: in HARDWARE the service has no simulator (11.5, 11.10).
    # The reset path ends the running reasoning cycle through the CycleRunner (12.7).
    # Core-originated PAD_STATE / sector COMPLETE through the same resolver, gate, and publisher
    # (6.7, 8.9); the shared resolver keeps command ids unique within the run (6.4).
    # The clock and the transport's connection state drive the wayside COMPLETE retry (32.2).
    system_actions = SystemActionScheduler(
        world,
        resolver,
        gate,
        publisher,
        vertiport_pads=settings.VERTIPORT_PADS,
        clock=clock,
        is_connected=lambda: core_transport.is_connected,
    )
    scheduler_ref.append(system_actions)
    # Automatic RECOVER after Clear_Obstacle and Recovery_Pending upkeep, submitted as the
    # `__recover__` system action through the same resolver, gate, and publisher (10.3, 6.7).
    recovery = RecoveryCoordinator(
        world,
        system_actions,
        clock,
        recovery_wait_timeout_s=settings.RECOVERY_WAIT_TIMEOUT_S,
        vertical_conflict_band_ft=settings.VERTICAL_CONFLICT_BAND_FT,
    )
    # Incident_Retry queues a RETRY trigger and Incident_Cancel ends the Incident's cycle on the
    # CycleRunner; Incident_Cancel sends the gated wayside COMPLETE (24.1, 24.6).
    controls = ControlService(
        world,
        clock,
        simulator=simulator,
        cycle_runner=runner,
        system_actions=system_actions,
        holding_unit=holding_unit,
        # E-Stop: HALT trace entries (25.8) and the "Release all" control (25.16).
        hub=hub,
        # The reset waits for queued device messages to be applied (33.2, 33.3). Only a
        # transport that can report its queue (the Embedded_Broker) gets the drain; an external
        # Broker client cannot, so the reset relies on the sequence floors alone.
        ingress_drain=ingress.drain if hasattr(core_transport, "pending_count") else None,
    )
    # One shared Demo_Scenario_Runner per Core_Engine (22.16, 22.17). Its only outbound port is
    # the ControlService (22.15); in HARDWARE it gets no port, so it is unreachable and the
    # scenario controls answer SIM_DISABLED (11.5). The catalogue is kept in both Run_Modes for
    # `hello` (22.13); it was validated at startup (main.prepare, 22.2).
    scenarios = DemoScenarioRunner(
        tuple(plugin.demo_scenarios()),
        world,
        clock,
        controls if settings.RUN_MODE is RunMode.SIM else None,
    )
    controls.attach_scenarios(scenarios)
    # Catalogue in hello/snapshot (both Run_Modes, 22.13) and scenario_status fan-out (22.14).
    hub.attach_scenarios(scenarios)
    app = create_dashboard_app(
        settings=settings,
        hub=hub,
        handler=control_handler or controls,
        clock=clock,
        app_ui_dist=ext.ui_dist,
        web_dist=web_dist,
        reset_on_connect=settings.RESET_ON_CONNECT,
        on_session_start=(
            controls.reset_for_new_session if settings.RESET_ON_CONNECT else None
        ),
    )

    engine = Engine(
        settings=settings,
        plugin=plugin,
        clock=clock,
        run_id=run_id,
        registry=registry,
        world=world,
        core_transport=core_transport,
        publisher=publisher,
        ingress=ingress,
        staleness=staleness,
        gate=gate,
        resolver=resolver,
        foreman=foreman,
        runner=runner,
        budget=budget,
        rate_limiter=rate_limiter,
        hub=hub,
        app=app,
        simulator=simulator,
        controls=controls,
        system_actions=system_actions,
        recovery=recovery,
        scenarios=scenarios,
        tickers=tuple(plugin.tickers()),
    )
    engine_ref.append(engine)
    return engine
