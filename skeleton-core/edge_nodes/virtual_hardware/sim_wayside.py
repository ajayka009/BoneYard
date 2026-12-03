"""Simulated Wayside_Node and Vertiport_Pads (design "VirtualHardwareSimulator", task 9.2).

`SimWayside` follows the same rules as the Wayside_Firmware (`wayside_core`) and talks to the
Core_Engine only over MQTT through the Message_Codec, on its own `MqttTransport` client
(clean session, keepalive 5 s). One class serves both roles, as one firmware binary does
(Requirement 8.10):

Sector Trigger role (Node D2):

- LED green at boot, before any press is acted on (8.5).
- A press released after at least 50 ms and less than 2 s while green publishes one `SHORT`
  alert to `fleet/sectors/D2/alert` and turns the LED red; a press released before 50 ms does
  nothing (8.1). A press held for 2 s publishes one `LONG` alert at the 2 s mark and turns the
  LED red; its release publishes nothing (8.2).
- A press that began while the LED was red is never counted, even if the LED turns green
  while it is still held (8.3).
- If there is no Broker connection at the qualifying moment, no alert is published, the LED
  stays green, and nothing is queued (8.6).
- A valid `COMPLETE` on `fleet/sectors/D2/cmd` turns the LED green, or keeps it green (8.4).

Vertiport_Pad role (Node A1 or A4):

- LED off at boot until the first valid `PAD_STATE` (8.11); then green for `CLEAR`, amber for
  `INBOUND`, red for `OCCUPIED` (8.8). The pad never publishes an alert.

In both roles a payload that fails parsing or schema validation, or carries a command the role
does not accept, is discarded and leaves the LED unchanged (8.7).

The Judge's `sim.trigger_alert` is served by `trigger_alert(trigger)`, which acts as a
complete button press of that kind (subject to the red-LED and connection rules above).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Coroutine
from typing import Any, Final, Literal

import structlog

from contracts.codec import CodecError, MessageCodec
from contracts.messages import CompleteCmd, PadStateCmd, SectorAlert
from core_engine.clock import Clock
from core_engine.mqtt.transport import MAX_KEEPALIVE_S, BrokerUnavailable, MqttTransport

__all__ = [
    "LONG_PRESS_S",
    "MIN_PRESS_S",
    "PAD_NODES",
    "SECTOR_TRIGGER_NODE",
    "LedColor",
    "SimWayside",
    "WaysideRole",
]

_log = structlog.get_logger(__name__)

WaysideRole = Literal["SECTOR_TRIGGER", "PAD"]
LedColor = Literal["OFF", "GREEN", "AMBER", "RED"]
Trigger = Literal["SHORT", "LONG"]

SECTOR_TRIGGER_NODE: Final = "D2"
PAD_NODES: Final = frozenset({"A1", "A4"})
MIN_PRESS_S: Final = 0.05
LONG_PRESS_S: Final = 2.0
RECONNECT_PERIOD_S: Final = 1.0

_PAD_LED: Final[dict[str, LedColor]] = {"CLEAR": "GREEN", "INBOUND": "AMBER", "OCCUPIED": "RED"}


class SimWayside:
    """One simulated wayside device: the D2 Sector Trigger or a Vertiport_Pad at A1/A4."""

    def __init__(
        self,
        role: WaysideRole,
        transport_factory: Callable[[], MqttTransport],
        clock: Clock,
        *,
        node: str | None = None,
        codec: MessageCodec | None = None,
    ) -> None:
        if role == "SECTOR_TRIGGER":
            node = SECTOR_TRIGGER_NODE if node is None else node
            if node != SECTOR_TRIGGER_NODE:
                raise ValueError(f"the Sector Trigger role runs only at {SECTOR_TRIGGER_NODE}")
        elif role == "PAD":
            if node not in PAD_NODES:
                raise ValueError(f"a Vertiport_Pad runs only at A1 or A4, got {node!r}")
        else:
            raise ValueError(f"unknown wayside role {role!r}")
        self.role: WaysideRole = role
        self.node: str = node
        self._factory = transport_factory
        self._clock = clock
        self._codec = codec or MessageCodec()
        self._cmd_topic = f"fleet/sectors/{node}/cmd"
        self._alert_topic = f"fleet/sectors/{node}/alert"
        self._client_id = (
            "sim-wayside-d2" if role == "SECTOR_TRIGGER" else f"sim-pad-{node.lower()}"
        )

        self._led: LedColor = self._boot_led()
        # Button tracking (Sector Trigger role only).
        self._pressed_at: float | None = None
        self._press_began_red = False
        self._long_fired = False
        self._press_gen = 0
        self._long_task: asyncio.Task[None] | None = None

        self._transport: MqttTransport | None = None
        self._boot_at = 0.0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._started = False
        self._stopping = False
        # Quiesce (Requirement 33): no alert is published while set. `_pub_lock` serializes the
        # alert publish so quiesce can wait for one already in flight.
        self._quiesced = False
        self._pub_lock = asyncio.Lock()
        self.alerts_published: list[SectorAlert] = []
        """Every alert this device published, in order (for the facade and tests)."""

    # --- observable state --------------------------------------------------------------

    @property
    def led(self) -> LedColor:
        return self._led

    @property
    def is_connected(self) -> bool:
        return self._transport is not None and self._transport.is_connected

    @property
    def button_down(self) -> bool:
        return self._pressed_at is not None

    @property
    def is_quiesced(self) -> bool:
        return self._quiesced

    def _boot_led(self) -> LedColor:
        return "GREEN" if self.role == "SECTOR_TRIGGER" else "OFF"

    # --- quiesce ---------------------------------------------------------------------------

    async def quiesce(self) -> None:
        """Publish no alert until `resume()` (Requirement 33.1). Waits for an alert in flight."""
        self._quiesced = True
        async with self._pub_lock:
            pass

    def resume(self) -> None:
        self._quiesced = False

    # --- lifecycle -----------------------------------------------------------------------

    async def start(self) -> None:
        """Boot (LED per role) and connect; raises `BrokerUnavailable` if the Broker is down."""
        if self._started:
            raise RuntimeError(f"wayside {self.node} is already started")
        self._started = True
        self._stopping = False
        self._led = self._boot_led()
        self._boot_at = self._clock.now()
        await self._connect()

    async def stop(self) -> None:
        """Shut down cleanly with DISCONNECT."""
        self._stopping = True
        self._cancel_press()
        current = asyncio.current_task()
        tasks = [t for t in self._tasks if t is not current]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        transport, self._transport = self._transport, None
        if transport is not None:
            await transport.disconnect()
        self._started = False

    def reset(self) -> None:
        """Canonical device state for a simulation reset (12.7).

        The Sector Trigger returns to green with no press in progress. A pad keeps its LED:
        the Core_Engine re-sends `PAD_STATE` whenever the derived state changes (8.9), and a
        reset does not reboot the pad.
        """
        self._cancel_press()
        if self.role == "SECTOR_TRIGGER":
            self._led = "GREEN"

    async def _connect(self) -> None:
        transport = self._factory()
        await transport.connect(self._client_id, None, MAX_KEEPALIVE_S)
        try:
            await transport.subscribe(self._cmd_topic, 1)
        except BrokerUnavailable:
            await transport.abort()
            raise
        self._transport = transport
        self._spawn(self._receive(transport))
        self._spawn(self._watch(transport))

    async def _receive(self, transport: MqttTransport) -> None:
        async for msg in transport.messages():
            if transport is not self._transport:
                return
            self.handle_payload(msg.topic, msg.payload)

    async def _watch(self, transport: MqttTransport) -> None:
        await transport.wait_disconnected()
        if self._stopping or transport is not self._transport:
            return
        _log.warning("sim_wayside_link_lost", node=self.node)
        while not self._stopping:
            await self._clock.sleep(RECONNECT_PERIOD_S)
            if self._stopping:
                return
            try:
                await self._connect()
            except BrokerUnavailable:
                continue
            _log.info("sim_wayside_link_restored", node=self.node)
            return

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # --- inbound sector commands -----------------------------------------------------------

    def handle_payload(self, topic: str, payload: bytes) -> None:
        """Apply one received `fleet/sectors/{node}/cmd` payload, or discard it (8.4, 8.7, 8.8)."""
        if topic != self._cmd_topic:
            return
        msg = self._codec.parse(topic, payload)
        if isinstance(msg, CodecError):
            _log.info("sim_wayside_bad_payload", node=self.node, error=str(msg))
            return
        if self.role == "SECTOR_TRIGGER":
            if isinstance(msg, CompleteCmd) and msg.sector == self.node:
                self._led = "GREEN"
                return
        elif isinstance(msg, PadStateCmd) and msg.sector == self.node:
            self._led = _PAD_LED[msg.state]
            return
        _log.info("sim_wayside_command_not_for_role", node=self.node, role=self.role)

    # --- button (Sector Trigger role) ----------------------------------------------------

    def press(self) -> None:
        """Button down. A press that begins while red is never counted (8.3)."""
        if self.role != "SECTOR_TRIGGER" or self._pressed_at is not None:
            return
        self._pressed_at = self._clock.now()
        self._press_began_red = self._led != "GREEN"
        self._long_fired = False
        self._press_gen += 1
        if not self._press_began_red:
            gen = self._press_gen
            self._long_task = self._spawn(self._long_timer(gen))

    async def release(self) -> bool:
        """Button up; returns True if this release published a `SHORT` alert (8.1)."""
        if self._pressed_at is None:
            return False
        held = self._clock.now() - self._pressed_at
        began_red, long_fired = self._press_began_red, self._long_fired
        self._cancel_press()
        if began_red or long_fired or held < MIN_PRESS_S:
            return False
        if held >= LONG_PRESS_S:
            # The 2 s mark was reached but the timer had not run yet: that press is LONG (8.2).
            await self._qualify("LONG")
            return False
        return await self._qualify("SHORT")

    async def _long_timer(self, gen: int) -> None:
        await self._clock.sleep(LONG_PRESS_S)
        if gen != self._press_gen or self._pressed_at is None:
            return
        self._long_fired = True
        await self._qualify("LONG")

    def _cancel_press(self) -> None:
        self._press_gen += 1
        self._pressed_at = None
        self._press_began_red = False
        self._long_fired = False
        task, self._long_task = self._long_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def trigger_alert(self, trigger: Trigger) -> bool:
        """Judge `sim.trigger_alert`: act as one complete press of that kind.

        Returns True if an alert was published. Nothing is published while the LED is red, while
        a physical press is held, in the pad role, or without a Broker connection.
        """
        if trigger not in ("SHORT", "LONG"):
            raise ValueError(f"trigger must be SHORT or LONG, got {trigger!r}")
        if self.role != "SECTOR_TRIGGER" or self._pressed_at is not None or self._led != "GREEN":
            return False
        return await self._qualify(trigger)

    async def _qualify(self, trigger: Trigger) -> bool:
        """The press met its qualifying moment: publish one alert and turn red, if connected."""
        if self._led != "GREEN" or self._quiesced:
            return False
        transport = self._transport
        if transport is None or not transport.is_connected:
            _log.info("sim_wayside_press_while_disconnected", node=self.node, trigger=trigger)
            return False  # no alert, LED stays green, nothing queued (8.6)
        alert = SectorAlert(
            sector="D2",
            trigger=trigger,
            ts_ms=max(0, int((self._clock.now() - self._boot_at) * 1000)),
        )
        payload = self._codec.serialize(self._alert_topic, alert)
        if isinstance(payload, CodecError):
            _log.error("sim_wayside_serialize_failed", node=self.node, error=str(payload))
            return False
        self._led = "RED"  # set before the await so a concurrent press cannot double-publish
        async with self._pub_lock:
            if self._quiesced:
                self._led = "GREEN"  # quiesced while the alert was being built: nothing sent
                return False
            try:
                await transport.publish(self._alert_topic, payload, 1)
            except BrokerUnavailable:
                self._led = "GREEN"
                _log.info("sim_wayside_alert_not_sent", node=self.node, trigger=trigger)
                return False
        self.alerts_published.append(alert)
        _log.info("sim_wayside_alert", node=self.node, trigger=trigger)
        return True
