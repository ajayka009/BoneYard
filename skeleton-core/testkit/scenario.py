"""ScenarioHarness: the full Core_Engine stack in SIM for tests (task 9.3, Requirements 21.7,
21.8).

The harness boots `build_engine` in `SIM` mode with:

- an `InMemoryBroker` (Last Will delivered as soon as a client is aborted) for the Core_Engine
  client and every simulated device;
- a `FakeClock` by default, or the real `SystemClock` (`real_clock=True`);
- a `ScriptedChatModel` in the LLM slot when given, or no LLM at all, in which case the
  CycleRunner starts in `SCRIPTED_FALLBACK` with the plugin's Scripted_Fallback_Policy (26.6);
- an in-process WebSocket test client (`connect_ws()`) served by the real Dashboard server;
- structlog capture, so tests can assert that no `UNGATED_ACTION` entry was logged;
- `wait_until(predicate)`, which fails after 60 s of elapsed test time (Clock time with the
  FakeClock, wall time otherwise) and reports the last Incident status and the last
  Validation_Result (21.7).

No LLM, no network, and no credentials are used: settings come from an explicit mapping, never
from the process environment, and no LLM provider is configured.

This module re-exports `InMemoryBroker`, `ScriptedChatModel`, and `FakeClock` so tests import
all three from `boneyard_testkit.scenario`.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from structlog.testing import capture_logs

from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scripted_llm import ScriptedChatModel, scripted_call
from boneyard_testkit.test_plugin import CoreTestPlugin
from core_engine.agent.graph import TraceItem
from core_engine.clock import Clock, SystemClock
from core_engine.container import Engine, build_engine
from core_engine.plugin import AppPlugin
from core_engine.settings import BoneyardSettings
from core_engine.world_state.models import Incident, WorldSnapshot

__all__ = [
    "DEFAULT_TIMEOUT_S",
    "FakeClock",
    "InMemoryBroker",
    "InProcessWebSocket",
    "ScenarioHarness",
    "ScenarioTimeout",
    "ScriptedChatModel",
    "WsClient",
    "harness_settings",
    "scripted_call",
]

DEFAULT_TIMEOUT_S = 60.0
_DEFAULT_ENV: Mapping[str, str] = {
    "BONEYARD_RUN_MODE": "SIM",
    "BONEYARD_APP": "app1",
    "BONEYARD_SIM_STEP_INTERVAL_S": "0.5",
}


def harness_settings(overrides: Mapping[str, Any] | None = None) -> BoneyardSettings:
    """SIM settings from an explicit mapping (never the process environment). Keys may be given
    with or without the `BONEYARD_` prefix. LLM provider settings are refused, so a harness can
    never be pointed at a real LLM."""
    env = dict(_DEFAULT_ENV)
    for key, value in (overrides or {}).items():
        name = key if key.startswith("BONEYARD_") else "BONEYARD_" + key
        if name.startswith(("BONEYARD_LLM_PROVIDER", "BONEYARD_LLM_API_KEY", "BONEYARD_BROKER_PASSWORD")):
            raise ValueError(f"{name} may not be set in a test harness (no LLM, no credentials)")
        env[name] = str(value)
    if env["BONEYARD_RUN_MODE"] != "SIM":
        raise ValueError("ScenarioHarness runs in SIM mode only")
    return BoneyardSettings.load(env)


class ScenarioTimeout(AssertionError):
    """A `wait_until` predicate did not hold in time; the message names the last Incident
    status and the last Validation_Result (21.7)."""


# --- in-process WebSocket ---------------------------------------------------------------------


class InProcessWebSocket:
    """The server side of an in-process WebSocket, with the subset of the Starlette
    `WebSocket` API that `DashboardServer.serve` uses."""

    def __init__(self) -> None:
        self._to_server: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.to_client: asyncio.Queue[str] = asyncio.Queue()
        self.accepted = False
        self.closed = False

    async def accept(self) -> None:
        self.accepted = True

    async def receive(self) -> dict[str, Any]:
        return await self._to_server.get()

    async def send_text(self, data: str) -> None:
        if self.closed:
            raise RuntimeError("websocket closed")
        self.to_client.put_nowait(data)

    async def close(self, code: int = 1000) -> None:
        self.closed = True

    # client side
    def client_send(self, text: str) -> None:
        self._to_server.put_nowait({"type": "websocket.receive", "text": text})

    def client_disconnect(self) -> None:
        self._to_server.put_nowait({"type": "websocket.disconnect", "code": 1000})


class WsClient:
    """A Dashboard session as a test sees it: send controls, read server messages."""

    def __init__(self, harness: ScenarioHarness, ws: InProcessWebSocket, task: asyncio.Task[None]) -> None:
        self._harness = harness
        self._ws = ws
        self._task = task
        self.received: list[dict[str, Any]] = []

    def send(self, message: Mapping[str, Any] | str) -> None:
        self._ws.client_send(message if isinstance(message, str) else json.dumps(dict(message)))

    def _drain(self) -> None:
        while not self._ws.to_client.empty():
            self.received.append(json.loads(self._ws.to_client.get_nowait()))

    def messages(self, type_: str | None = None) -> list[dict[str, Any]]:
        """Every message received so far (optionally of one `type`)."""
        self._drain()
        return [m for m in self.received if type_ is None or m.get("type") == type_]

    async def wait_for(
        self, predicate: Callable[[dict[str, Any]], bool], *, timeout_s: float = 5.0
    ) -> dict[str, Any]:
        """The first received message (already received or later) satisfying `predicate`."""
        seen = 0

        def check() -> dict[str, Any] | None:
            nonlocal seen
            self._drain()
            for m in self.received[seen:]:
                if predicate(m):
                    return m
            seen = len(self.received)
            return None

        found: list[dict[str, Any]] = []

        def holds() -> bool:
            m = check()
            if m is not None:
                found.append(m)
                return True
            return False

        await self._harness.wait_until(lambda _s: holds(), timeout_s=timeout_s, what="websocket message")
        return found[0]

    async def close(self) -> None:
        if self._task.done():
            return
        self._ws.client_disconnect()
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout=2.0)
        except (asyncio.TimeoutError, Exception):
            self._task.cancel()


# --- the harness ------------------------------------------------------------------------------


class ScenarioHarness:
    """Full SIM stack. Use as `async with ScenarioHarness(...) as h:`."""

    def __init__(
        self,
        plugin: AppPlugin | Callable[[BoneyardSettings], AppPlugin] | None = None,
        *,
        chat_model: Any | None = None,
        settings: Mapping[str, Any] | BoneyardSettings | None = None,
        real_clock: bool = False,
        clock: Clock | None = None,
        tick_s: float = 0.05,
        run_id: str = "rtest",
    ) -> None:
        self.settings = settings if isinstance(settings, BoneyardSettings) else harness_settings(settings)
        if plugin is None:
            self.plugin: AppPlugin = CoreTestPlugin(self.settings)
        elif isinstance(plugin, type) or (callable(plugin) and not hasattr(plugin, "create_gate")):
            self.plugin = plugin(self.settings)  # type: ignore[operator]
        else:
            self.plugin = plugin  # type: ignore[assignment]
        if clock is not None:
            self.clock: Clock = clock
        else:
            self.clock = SystemClock() if real_clock else FakeClock()
        self.fake_clock = self.clock if isinstance(self.clock, FakeClock) else None
        self.tick_s = tick_s
        self.broker = InMemoryBroker()
        self.chat_model = chat_model
        self.engine: Engine = build_engine(
            self.settings,
            self.plugin,
            self.broker.client,
            self.clock,
            chat_model,
            run_id=run_id,
            web_dist=None,
        )
        self.trace: list[TraceItem] = []
        self.engine.trace_listeners.append(self.trace.append)
        self.logs: list[dict[str, Any]] = []
        self._log_cm: Any = None
        self._clients: list[WsClient] = []
        self._started = False

    # --- lifecycle ------------------------------------------------------------------------

    async def start(self) -> ScenarioHarness:
        if self._started:
            return self
        self._log_cm = capture_logs()
        self.logs = self._log_cm.__enter__()
        self._started = True
        await self.engine.start()
        await self.settle()
        return self

    async def close(self) -> None:
        for client in self._clients:
            await client.close()
        self._clients.clear()
        if self._started:
            await self.engine.aclose()
            self._started = False
        if self._log_cm is not None:
            self._log_cm.__exit__(None, None, None)
            self._log_cm = None

    async def __aenter__(self) -> ScenarioHarness:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    # --- shortcuts ------------------------------------------------------------------------

    @property
    def world(self) -> Any:
        return self.engine.world

    @property
    def simulator(self) -> Any:
        return self.engine.simulator

    @property
    def runner(self) -> Any:
        return self.engine.runner

    def snapshot(self) -> WorldSnapshot:
        return self.engine.world.current()

    def incidents(self) -> list[Incident]:
        """Incidents in creation order."""
        return sorted(self.snapshot().incidents.values(), key=lambda i: (i.created_at, i.incident_id))

    def last_incident_status(self) -> str | None:
        incs = self.incidents()
        return str(incs[-1].status) if incs else None

    @property
    def validation_results(self) -> list[dict[str, Any]]:
        """Data of every `validation_result` trace item, in emission order."""
        return [dict(t.data) for t in self.trace if t.kind == "validation_result"]

    @property
    def last_validation_result(self) -> dict[str, Any] | None:
        vrs = self.validation_results
        return vrs[-1] if vrs else None

    def approved_tool_calls(self) -> list[dict[str, Any]]:
        """Data of every approved `validation_result` trace item."""
        return [v for v in self.validation_results if v.get("approved")]

    def ungated_entries(self) -> list[dict[str, Any]]:
        """Captured log entries carrying reason code `UNGATED_ACTION` (21.4, 21.15)."""
        return [e for e in self.logs if str(e.get("reason_code", "")) == "UNGATED_ACTION"]

    def cmd_messages(self, topic_filter: str = "fleet/+/+/cmd") -> list[Any]:
        return self.broker.published_to(topic_filter)

    # --- time and waiting -------------------------------------------------------------------

    async def settle(self, rounds: int = 20) -> None:
        """Let ready tasks run without moving the Clock."""
        for _ in range(rounds):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        """Move time forward: the FakeClock in `tick_s` steps, or real sleep."""
        if self.fake_clock is not None:
            await self.fake_clock.advance_and_settle(seconds, step=self.tick_s)
            await self.settle()
        else:
            await asyncio.sleep(seconds)

    async def wait_until(
        self,
        predicate: Callable[[WorldSnapshot], bool | Awaitable[bool]],
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        what: str | None = None,
    ) -> WorldSnapshot:
        """Wait until `predicate(snapshot)` holds; fail after `timeout_s` of elapsed test time
        with the last Incident status and the last Validation_Result (21.7)."""
        start_clock = self.clock.now()
        start_wall = time.monotonic()
        while True:
            snap = self.snapshot()
            result = predicate(snap)
            if inspect.isawaitable(result):
                result = await result
            if result:
                return snap
            if self.fake_clock is not None:
                elapsed = self.clock.now() - start_clock
            else:
                elapsed = time.monotonic() - start_wall
            if elapsed >= timeout_s:
                raise ScenarioTimeout(
                    f"{what or 'predicate'} did not hold within {timeout_s:g} s; "
                    f"last Incident status: {self.last_incident_status()}; "
                    f"last Validation_Result: {self.last_validation_result}"
                )
            if self.fake_clock is not None:
                await self.advance(self.tick_s)
            else:
                await asyncio.sleep(min(self.tick_s, 0.02))

    async def wait_incident_status(self, *statuses: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> Incident:
        """Wait until the latest Incident has one of `statuses`."""
        wanted = {str(s) for s in statuses}
        await self.wait_until(
            lambda s: bool(self.incidents()) and str(self.incidents()[-1].status) in wanted,
            timeout_s=timeout_s,
            what=f"Incident status in {sorted(wanted)}",
        )
        return self.incidents()[-1]

    # --- Dashboard ------------------------------------------------------------------------

    async def connect_ws(self) -> WsClient:
        """Open a Dashboard session against the real `/ws` handler."""
        ws = InProcessWebSocket()
        task = asyncio.get_running_loop().create_task(self.engine.dashboard.serve(ws))
        client = WsClient(self, ws, task)
        self._clients.append(client)
        await self.settle()
        return client
