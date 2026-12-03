"""Simulated Unit of the Virtual_Hardware_Simulator (design "VirtualHardwareSimulator", task 9.1).

A `SimUnit` behaves like the Unit_Firmware (`unit_core`) and talks to the Core_Engine only over
MQTT through the Message_Codec, on its own `MqttTransport` client with Last Will
`STATUS_OFFLINE` and a 5 s keepalive (Requirements 2.10, 12.1). It never touches the
World_State_Graph.

Behavior (Requirements 7, 10.4, 10.5, 12):

- Command validation with `CMD_REJECTED` reasons: `SCHEMA`, `UNIT_FAULTED` (anything but
  `RECOVER` and `HALT` while `FAULTED`), `BUSY` (`ROUTE`/`AUX_ACTION` while `MOVING`),
  `NOT_AT_START`, `NOT_ADJACENT`, `NOT_FAULTED` (`RECOVER` while not `FAULTED`),
  `UNSUPPORTED_PATTERN`.
- `IDLE`/`MOVING`/`FAULTED` machine. A `MOVING` Unit is on an Edge and crosses one Edge per
  step interval; a Route of k Edges finishes after exactly k step intervals. A single-waypoint
  Route completes at once at the current Node.
- One sequence counter shared by telemetry and events, assigned at publish time so the
  published stream increases by exactly one (7.7). Telemetry is sent at 1 Hz at QoS 0 and is
  dropped while disconnected; events are QoS 1 and wait in the outbox until the link is back
  (7.4).
- Flight_Level per 7.12: the accepted `ROUTE`'s `flight_level_ft` while `MOVING`, `FAULTED`,
  and `IDLE` at the final Node with `HOLD`; null after `LAND` or a `ROUTE` with no Flight_Level.
- Obstacles: entering an Edge in the shared obstacle set, or an obstacle placed on the Edge
  being traversed (`on_obstacle_placed`), halts the Unit mid-Edge, keeps its Flight_Level, and
  publishes `FAULT_OBSTACLE` with cause `SIM_OBSTACLE` (12.5). `RECOVER` finishes the Edge to
  the far Node with the reflex still active and publishes `RECOVERED` (10.4).
- `HALT` in every status (7.14-7.17): stop at once, discard waypoints, publish `HALTED`;
  `IDLE` at a Node, `FAULTED` halted mid-Edge (no `FAULT_OBSTACLE`), unchanged if `FAULTED`.
- MQTT loss for more than 2 s while `MOVING`: stop and hold, discarding the Route (7.6). The
  client reconnects every second until the Broker is back.
- Kill: stop in place, stop telemetry, and `abort()` the transport so the Broker publishes the
  Last Will (12.6). `reconnect()` boots the Unit again.
- Judge battery set appears in the next telemetry (12.10); Airborne Units lose
  `airborne_drain` points per step interval, floor 0 (12.11).
- Quiesce (Requirement 33): `quiesce()` stops all publishing and returns `last_seq`;
  `resume()` lifts it. The sequence counter is never reset by quiesce or reset, so the next
  message after `resume()` is `last_seq + 1`. `place(node)` puts a connected Unit stopped at a
  Node (Restore_Unit, 34.5).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Callable, Collection, Coroutine
from typing import Any, Final, Literal

import structlog

from contracts.codec import CodecError, MessageCodec, topic_for
from contracts.messages import (
    AuxActionCmd,
    AuxDone,
    CmdRejected,
    CmdRejectedReason,
    FaultObstacle,
    HaltCmd,
    Halted,
    NodeReached,
    RecoverCmd,
    Recovered,
    RouteCmd,
    RouteComplete,
    StatusOffline,
    Telemetry,
    TypedMessage,
)
from core_engine.clock import Clock
from core_engine.grid import HOME, edge_id, is_adjacent, is_node
from core_engine.mqtt.transport import (
    MAX_KEEPALIVE_S,
    BrokerUnavailable,
    LastWill,
    MqttTransport,
    QoS,
)

__all__ = [
    "DEFAULT_STEP_INTERVAL_S",
    "MQTT_LOSS_HOLD_S",
    "SUPPORTED_AUX_PATTERNS",
    "SimUnit",
]

_log = structlog.get_logger(__name__)

DeviceStatus = Literal["IDLE", "MOVING", "FAULTED"]

DEFAULT_STEP_INTERVAL_S: Final = 2.0
TELEMETRY_PERIOD_S: Final = 1.0
MQTT_LOSS_HOLD_S: Final = 2.0
RECONNECT_PERIOD_S: Final = 1.0
DEFAULT_AUX_DURATION_S: Final = 1.0
SUPPORTED_AUX_PATTERNS: Final = frozenset({"BEACON", "STROBE", "SOS"})

_COMMAND_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _raw_command_id(payload: bytes) -> str | None:
    """The `command_id` of a payload that failed parsing, when one can be read safely."""
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    cid = value.get("command_id")
    return cid if isinstance(cid, str) and _COMMAND_ID.match(cid) else None


class SimUnit:
    """One simulated Unit (`unit1` or `unit2`) speaking the MQTT contract."""

    def __init__(
        self,
        unit_id: Literal["unit1", "unit2"],
        transport_factory: Callable[[], MqttTransport],
        clock: Clock,
        *,
        codec: MessageCodec | None = None,
        step_interval_s: float = DEFAULT_STEP_INTERVAL_S,
        airborne_drain: int = 1,
        obstacles: Collection[str] = frozenset(),
        home_node: str | None = None,
        supported_patterns: Collection[str] = SUPPORTED_AUX_PATTERNS,
        aux_duration_s: float = DEFAULT_AUX_DURATION_S,
    ) -> None:
        if unit_id not in HOME:
            raise ValueError(f"unknown unit id {unit_id!r}")
        if not 0.5 <= step_interval_s <= 10:
            raise ValueError("step interval must be from 0.5 s to 10 s")
        if isinstance(airborne_drain, bool) or not isinstance(airborne_drain, int) or not (
            0 <= airborne_drain <= 10
        ):
            raise ValueError("airborne drain must be an integer from 0 to 10")
        home = home_node if home_node is not None else HOME[unit_id]
        if not is_node(home):
            raise ValueError(f"home node {home!r} is not a Grid Node")
        self.unit_id = unit_id
        self._factory = transport_factory
        self._clock = clock
        self._codec = codec or MessageCodec()
        self._step = float(step_interval_s)
        self._drain = airborne_drain
        self._obstacles = obstacles
        self._home = home
        self._patterns = frozenset(supported_patterns)
        self._aux_duration = aux_duration_s

        self._cmd_topic = f"fleet/units/{unit_id}/cmd"
        self._event_topic = f"fleet/units/{unit_id}/event"
        self._client_id = f"sim-{unit_id}"

        # Device state.
        self._node: str = home
        self._edge: str | None = None
        self._far: str | None = None  # Node the Unit travels toward on its current Edge
        self._status: DeviceStatus = "IDLE"
        self._battery = 100
        self._fl: int | None = None
        self._halted_edge: str | None = None
        self._far_node: str | None = None
        self._hazard = False
        self._holding = False
        self._killed = False

        # Current motion (ROUTE or RECOVER leg).
        self._mode: Literal["ROUTE", "RECOVER"] | None = None
        self._legs: list[tuple[str, str]] = []
        self._leg_i = 0
        self._route_cmd_id: str | None = None
        self._route_fl: int | None = None
        self._end_action: Literal["HOLD", "LAND"] = "HOLD"
        self._motion_gen = 0
        self._motion_task: asyncio.Task[None] | None = None
        self._aux_task: asyncio.Task[None] | None = None

        # Link and runtime.
        self._transport: MqttTransport | None = None
        self._link_up = asyncio.Event()
        self._lost_seq = 0
        self._outbox: asyncio.Queue[tuple[TypedMessage, QoS, bool, int]] = asyncio.Queue()
        # Next sequence number to assign. The first published message is 1, so `last_seq` is 0
        # before any publish (Requirement 33).
        self._seq = 1
        # Quiesce: while set, nothing is published. `_epoch` is bumped by every quiesce, so a
        # message queued before it is never sent, even after `resume()` (Requirement 33.1).
        self._quiesced = False
        self._epoch = 0
        self._pub_lock = asyncio.Lock()
        self._boot_at = 0.0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._started = False
        self._stopping = False

    # --- observable state (for the simulator facade, view checks, and tests) -----------

    @property
    def node(self) -> str:
        return self._node

    @property
    def edge(self) -> str | None:
        return self._edge

    @property
    def status(self) -> DeviceStatus:
        return self._status

    @property
    def battery_pct(self) -> int:
        return self._battery

    @property
    def flight_level_ft(self) -> int | None:
        return self._fl

    @property
    def halted_edge(self) -> str | None:
        return self._halted_edge

    @property
    def far_node(self) -> str | None:
        return self._far_node

    @property
    def hazard_leds(self) -> bool:
        return self._hazard

    @property
    def holding(self) -> bool:
        """True in the MQTT-loss hold (reported as `IDLE`, 7.6)."""
        return self._holding

    @property
    def is_killed(self) -> bool:
        return self._killed

    @property
    def is_connected(self) -> bool:
        return self._transport is not None and self._transport.is_connected

    @property
    def airborne(self) -> bool:
        return self._fl is not None

    @property
    def last_seq(self) -> int:
        """Sequence number of the last message this Unit published; 0 before any (Requirement 33)."""
        return self._seq - 1

    @property
    def is_quiesced(self) -> bool:
        return self._quiesced

    # --- quiesce, resume, and placement ----------------------------------------------------

    async def quiesce(self) -> int:
        """Stop publishing until `resume()`; returns `last_seq` (Requirement 33.1).

        Telemetry and events produced while quiesced are dropped, not queued. Messages already
        queued are discarded. A publish already in flight completes first, so the returned
        value includes it.
        """
        self._quiesced = True
        self._epoch += 1
        while not self._outbox.empty():
            self._outbox.get_nowait()
        async with self._pub_lock:
            pass
        _log.info("sim_unit_quiesced", unit_id=self.unit_id, last_seq=self.last_seq)
        return self.last_seq

    def resume(self) -> None:
        """Publish again. The next message uses `last_seq + 1` (Requirement 33)."""
        self._quiesced = False

    def place(self, node: str) -> None:
        """Put a connected Unit stopped at `node`, `IDLE`, with no Edge (Requirement 34.5).

        Keeps the Flight_Level and battery. Any motion or fault state is cleared.
        """
        if self._killed:
            raise ValueError(f"{self.unit_id} is killed")
        if not is_node(node):
            raise ValueError(f"{node!r} is not a Grid Node")
        self._cancel_motion()
        self._cancel_aux()
        self._mode = None
        self._legs = []
        self._node = node
        self._edge = None
        self._far = None
        self._status = "IDLE"
        self._holding = False
        self._halted_edge = None
        self._far_node = None
        self._hazard = False
        _log.info("sim_unit_placed", unit_id=self.unit_id, node=node)

    # --- lifecycle -------------------------------------------------------------------

    async def start(self) -> None:
        """Boot at the current Node and connect (raises `BrokerUnavailable` if the Broker is down)."""
        if self._started:
            raise RuntimeError(f"{self.unit_id} is already started")
        self._started = True
        self._stopping = False
        await self._boot()

    async def stop(self) -> None:
        """Shut the Unit down cleanly (DISCONNECT, so no Last Will)."""
        self._stopping = True
        self._cancel_motion()
        await self._cancel_runtime()
        transport, self._transport = self._transport, None
        self._link_up.clear()
        if transport is not None:
            await transport.disconnect()
        self._started = False

    async def kill(self) -> None:
        """Simulated power or C2-link loss (12.6): stop in place and drop the link without DISCONNECT."""
        if self._killed:
            return
        self._killed = True
        self._cancel_motion()
        self._cancel_aux()
        self._holding = False
        await self._cancel_runtime()
        self._link_up.clear()
        transport, self._transport = self._transport, None
        if transport is not None:
            await transport.abort()
        _log.info("sim_unit_killed", unit_id=self.unit_id, node=self._node, edge=self._edge)

    async def reconnect(self, node: str | None = None) -> None:
        """Boot a killed Unit again, optionally at `node` (Restore_Unit in SIM)."""
        if not self._killed:
            raise RuntimeError(f"{self.unit_id} is not killed")
        if node is not None and not is_node(node):
            raise ValueError(f"{node!r} is not a Grid Node")
        self._killed = False
        self._status = "IDLE"
        self._hazard = False
        self._halted_edge = None
        self._far_node = None
        self._far = None
        if node is not None:
            self._node = node
            self._edge = None
        await self._boot()

    async def reset(self) -> None:
        """Canonical device state (12.7): Home_Node, `IDLE`, 100%, null Flight_Level, connected."""
        self._cancel_motion()
        self._cancel_aux()
        self._node = self._home
        self._edge = None
        self._far = None
        self._status = "IDLE"
        self._battery = 100
        self._fl = None
        self._halted_edge = None
        self._far_node = None
        self._hazard = False
        self._holding = False
        if self._killed:
            await self.reconnect()
        elif self._started:
            self._emit_telemetry()

    # --- Judge-facing controls ---------------------------------------------------------

    def set_battery(self, level: int) -> None:
        """Set the battery level; the next telemetry reports it (12.10)."""
        if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 100:
            raise ValueError("battery level must be an integer from 0 to 100")
        self._battery = level

    def on_obstacle_placed(self, edge: str) -> None:
        """An obstacle was placed on `edge`; halt if this Unit is traversing it (12.5)."""
        if not self._killed and self._status == "MOVING" and self._edge == edge:
            self._obstacle_fault()

    # --- boot and link -------------------------------------------------------------------

    def _will(self) -> LastWill:
        payload = self._codec.serialize(
            self._event_topic, StatusOffline(unit_id=self.unit_id, lwt=True)
        )
        assert isinstance(payload, bytes)
        return LastWill(self._event_topic, payload, qos=1)

    async def _boot(self) -> None:
        self._boot_at = self._clock.now()
        self._outbox = asyncio.Queue()
        await self._connect()
        self._spawn(self._publisher())
        self._spawn(self._telemetry_loop())
        self._spawn(self._drain_loop())

    async def _connect(self) -> None:
        transport = self._factory()
        await transport.connect(self._client_id, self._will(), MAX_KEEPALIVE_S)
        try:
            await transport.subscribe(self._cmd_topic, 1)
        except BrokerUnavailable:
            await transport.abort()
            raise
        self._transport = transport
        self._link_up.set()
        self._spawn(self._receive(transport))
        self._spawn(self._watch(transport))

    async def _receive(self, transport: MqttTransport) -> None:
        async for msg in transport.messages():
            if self._killed or transport is not self._transport:
                return
            self._handle_raw(msg.topic, msg.payload)

    async def _watch(self, transport: MqttTransport) -> None:
        await transport.wait_disconnected()
        if self._killed or self._stopping or transport is not self._transport:
            return
        self._link_up.clear()
        self._lost_seq += 1
        lost = self._lost_seq
        _log.warning("sim_unit_link_lost", unit_id=self.unit_id)
        self._spawn(self._loss_hold(lost))
        while not (self._killed or self._stopping):
            await self._clock.sleep(RECONNECT_PERIOD_S)
            if self._killed or self._stopping:
                return
            try:
                await self._connect()
            except BrokerUnavailable:
                continue
            _log.info("sim_unit_link_restored", unit_id=self.unit_id)
            return

    async def _loss_hold(self, lost: int) -> None:
        await self._clock.sleep(MQTT_LOSS_HOLD_S)
        if self._lost_seq == lost and not self._link_up.is_set() and self._status == "MOVING":
            # Stop and hold; the remaining waypoints are discarded (7.6).
            self._cancel_motion()
            self._mode = None
            self._legs = []
            self._status = "IDLE"
            self._holding = True
            _log.info("sim_unit_mqtt_loss_hold", unit_id=self.unit_id, node=self._node, edge=self._edge)

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _cancel_runtime(self) -> None:
        current = asyncio.current_task()
        tasks = [t for t in self._tasks if t is not current]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    # --- outbound messages -------------------------------------------------------------

    def _ts_ms(self) -> int:
        return max(0, int((self._clock.now() - self._boot_at) * 1000))

    def _enqueue(self, msg: TypedMessage, qos: QoS, droppable: bool) -> None:
        if self._quiesced:
            return  # produced while quiesced: dropped, not queued (Requirement 33.1)
        self._outbox.put_nowait((msg, qos, droppable, self._epoch))

    def _emit_event(self, msg: TypedMessage) -> None:
        self._enqueue(msg, 1, False)

    def _emit_telemetry(self) -> None:
        msg = Telemetry(
            unit_id=self.unit_id,
            seq=0,  # assigned at publish time
            ts_ms=self._ts_ms(),
            node=self._node,  # type: ignore[arg-type]
            edge_id=self._edge or "",  # type: ignore[arg-type]
            status=self._status,
            battery_pct=self._battery,
            flight_level_ft=self._fl,
        )
        self._enqueue(msg, 0, True)

    def _event_fields(self) -> dict[str, Any]:
        return {"unit_id": self.unit_id, "seq": 0, "ts_ms": self._ts_ms()}

    async def _publisher(self) -> None:
        while True:
            msg, qos, droppable, epoch = await self._outbox.get()
            while True:
                if epoch != self._epoch:
                    break  # queued before a quiesce: never sent (Requirement 33.1)
                transport = self._transport
                if transport is None or not transport.is_connected:
                    if droppable:
                        break
                    await self._link_up.wait()
                    continue
                async with self._pub_lock:
                    if epoch != self._epoch:
                        break
                    stamped = msg.model_copy(update={"seq": self._seq})
                    topic = topic_for(stamped)
                    payload = self._codec.serialize(topic, stamped)
                    if isinstance(payload, CodecError):
                        _log.error(
                            "sim_unit_serialize_failed", unit_id=self.unit_id, error=str(payload)
                        )
                        break
                    try:
                        await transport.publish(topic, payload, qos)
                    except BrokerUnavailable:
                        pass
                    else:
                        self._seq += 1
                        break
                if droppable:
                    break
                await self._link_up.wait()

    async def _telemetry_loop(self) -> None:
        while True:
            self._emit_telemetry()
            await self._clock.sleep(TELEMETRY_PERIOD_S)

    async def _drain_loop(self) -> None:
        while True:
            await self._clock.sleep(self._step)
            if self.airborne and self._drain:
                self._battery = max(0, self._battery - self._drain)

    # --- command handling --------------------------------------------------------------

    def _reject(self, command_id: str, reason: CmdRejectedReason) -> None:
        _log.info("sim_unit_cmd_rejected", unit_id=self.unit_id, command_id=command_id, reason=reason)
        self._emit_event(CmdRejected(**self._event_fields(), command_id=command_id, reason=reason))

    def _handle_raw(self, topic: str, payload: bytes) -> None:
        msg = self._codec.parse(topic, payload)
        if isinstance(msg, CodecError):
            cid = _raw_command_id(payload)
            _log.info("sim_unit_bad_command", unit_id=self.unit_id, error=str(msg))
            if cid is not None:
                self._reject(cid, "SCHEMA")
            return
        self.handle_command(msg)

    def handle_command(self, cmd: TypedMessage) -> None:
        """Apply one parsed unit command (synchronous: state changes before any await)."""
        if isinstance(cmd, HaltCmd):
            self._halt(cmd.command_id)
            return
        if not isinstance(cmd, RouteCmd | RecoverCmd | AuxActionCmd) or cmd.unit_id != self.unit_id:
            return
        if isinstance(cmd, RecoverCmd):
            if self._status != "FAULTED":
                self._reject(cmd.command_id, "NOT_FAULTED")
                return
            self._recover()
            return
        if self._status == "FAULTED":
            self._reject(cmd.command_id, "UNIT_FAULTED")
            return
        if self._status == "MOVING":
            self._reject(cmd.command_id, "BUSY")
            return
        if isinstance(cmd, AuxActionCmd):
            self._aux(cmd)
            return
        self._route(cmd)

    def _route(self, cmd: RouteCmd) -> None:
        wps = list(cmd.waypoints)
        if wps[0] != self._node:
            self._reject(cmd.command_id, "NOT_AT_START")
            return
        if any(not is_adjacent(a, b) for a, b in zip(wps, wps[1:])):
            self._reject(cmd.command_id, "NOT_ADJACENT")
            return
        self._holding = False
        self._edge = None
        self._far = None
        self._fl = cmd.flight_level_ft
        self._route_fl = cmd.flight_level_ft
        self._end_action = cmd.end_action
        self._route_cmd_id = cmd.command_id
        if len(wps) == 1:
            self._mode = "ROUTE"
            self._complete_route()
            return
        self._mode = "ROUTE"
        self._legs = list(zip(wps, wps[1:]))
        self._leg_i = 0
        self._status = "MOVING"
        if self._enter_leg():
            self._start_motion()

    def _recover(self) -> None:
        self._hazard = False
        if self._halted_edge is None or self._far_node is None:
            # Faulted with no known Edge (cannot happen in the simulator): recover in place.
            self._status = "IDLE"
            self._emit_event(Recovered(**self._event_fields(), node=self._node))  # type: ignore[arg-type]
            return
        self._mode = "RECOVER"
        self._legs = [(self._node, self._far_node)]
        self._leg_i = 0
        self._status = "MOVING"
        if self._enter_leg():
            self._start_motion()

    def _aux(self, cmd: AuxActionCmd) -> None:
        if cmd.pattern not in self._patterns:
            self._reject(cmd.command_id, "UNSUPPORTED_PATTERN")
            return
        if self._edge is not None or (self._aux_task is not None and not self._aux_task.done()):
            self._reject(cmd.command_id, "BUSY")
            return
        self._aux_task = self._spawn(self._play_aux(cmd.command_id))

    async def _play_aux(self, command_id: str) -> None:
        await self._clock.sleep(self._aux_duration)
        self._emit_event(AuxDone(**self._event_fields(), command_id=command_id))

    def _halt(self, command_id: str) -> None:
        """Stop at once in any status, discard the Route, publish `HALTED` (7.14-7.17)."""
        self._cancel_motion()
        self._mode = None
        self._legs = []
        if self._status == "FAULTED":
            pass  # stays FAULTED (7.17)
        elif self._edge is not None:
            # On an Edge (moving, MQTT-loss hold mid-Edge, or a RECOVER leg): FAULTED halted
            # there, hazard LEDs on, no FAULT_OBSTACLE (7.16).
            self._status = "FAULTED"
            self._halted_edge = self._edge
            self._far_node = self._far
            self._hazard = True
        else:
            self._status = "IDLE"  # stopped at a Node (7.15)
        self._holding = False
        self._emit_event(
            Halted(
                **self._event_fields(),
                command_id=command_id,
                node=self._node,  # type: ignore[arg-type]
                edge_id=self._edge or "",  # type: ignore[arg-type]
                flight_level_ft=self._fl,
            )
        )

    # --- motion ------------------------------------------------------------------------

    def _enter_leg(self) -> bool:
        """Enter the current leg's Edge; fault at once if it holds an obstacle."""
        a, b = self._legs[self._leg_i]
        self._edge = edge_id(a, b)  # type: ignore[arg-type]
        self._far = b
        if self._edge in self._obstacles:
            self._obstacle_fault()
            return False
        return True

    def _obstacle_fault(self) -> None:
        self._cancel_motion()
        self._mode = None
        self._legs = []
        self._status = "FAULTED"
        self._halted_edge = self._edge
        self._far_node = self._far
        self._hazard = True
        self._emit_event(
            FaultObstacle(
                **self._event_fields(),
                edge_id=self._edge or "",
                node=self._node,  # type: ignore[arg-type]
                flight_level_ft=self._fl,
                cause="SIM_OBSTACLE",
            )
        )

    def _start_motion(self) -> None:
        self._motion_gen += 1
        gen = self._motion_gen
        self._motion_task = self._spawn(self._motion(gen))

    def _cancel_motion(self) -> None:
        self._motion_gen += 1
        task, self._motion_task = self._motion_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _motion(self, gen: int) -> None:
        while True:
            await self._clock.sleep(self._step)
            if gen != self._motion_gen or self._killed:
                return
            _, reached = self._legs[self._leg_i]
            self._node = reached
            self._edge = None
            self._far = None
            if self._mode == "RECOVER":
                self._mode = None
                self._legs = []
                self._status = "IDLE"
                self._halted_edge = None
                self._far_node = None
                self._emit_event(Recovered(**self._event_fields(), node=reached))  # type: ignore[arg-type]
                return
            self._emit_event(NodeReached(**self._event_fields(), node=reached))  # type: ignore[arg-type]
            self._leg_i += 1
            if self._leg_i >= len(self._legs):
                self._complete_route()
                return
            if not self._enter_leg():
                return

    def _complete_route(self) -> None:
        self._mode = None
        self._legs = []
        self._status = "IDLE"
        if self._end_action == "LAND" or self._route_fl is None:
            self._fl = None
        else:
            self._fl = self._route_fl
        assert self._route_cmd_id is not None
        self._emit_event(
            RouteComplete(
                **self._event_fields(),
                command_id=self._route_cmd_id,
                node=self._node,  # type: ignore[arg-type]
            )
        )

    def _cancel_aux(self) -> None:
        task, self._aux_task = self._aux_task, None
        if task is not None:
            task.cancel()
