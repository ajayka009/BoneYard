"""Virtual_Hardware_Simulator facade (design "VirtualHardwareSimulator", task 9.2).

`VirtualHardwareSimulator` owns the software twin of both Units, the D2 Wayside_Node, and any
configured Vertiport_Pads (Requirement 12.1). Every device has its own `MqttTransport` client
and speaks only the MQTT contract; the simulator never touches the World_State_Graph.

Its control methods are the device side of the Judge_Control_Bar actions (12.4). They are
called only by `ControlService` (task 11.1), which validates arguments and maps failures to
`BAD_ARGUMENT` (12.8). The facade still refuses out-of-range arguments with `ValueError`, so
a wiring mistake can never reach a simulated device.

- `trigger_alert(trigger)`: a D2 button press of that kind, subject to the red-LED rule.
- `place_obstacle(edge_id)` / `clear_obstacle(edge_id)`: the shared placed-obstacle set read by
  every `SimUnit`; placing one on an Edge a Unit is traversing halts it there (12.5).
  Clearing removes only the placed obstacle; unlocking the Edge is the Core_Engine's
  Clear_Obstacle mutation.
- `kill(unit_id)` / `reconnect(unit_id, node)`: simulated power or C2 loss and recovery (12.6).
- `set_battery(unit_id, level)`: reported in the Unit's next telemetry (12.10).
- `place_unit(unit_id, node)`: a connected Unit stopped at a Node (Restore_Unit, 34.5).
- `quiesce()` / `resume()`: stop and restart every device's publishing (33.1). `quiesce()`
  returns each Unit's last sequence number, the floor for the reset.
- `reset()`: clear obstacles, reconnect killed Units, and restore the canonical device state
  (12.7). Cancelling the reasoning cycle and resetting the World_State_Graph belong to the
  Core_Engine reset path (task 11.4).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Literal

import structlog

from contracts.codec import MessageCodec
from core_engine.clock import Clock
from core_engine.grid import EDGES, HOME, is_node
from core_engine.mqtt.transport import MqttTransport

from virtual_hardware.sim_unit import DEFAULT_STEP_INTERVAL_S, SimUnit
from virtual_hardware.sim_wayside import PAD_NODES, SimWayside

__all__ = ["VirtualHardwareSimulator"]

_log = structlog.get_logger(__name__)

UnitId = Literal["unit1", "unit2"]


class VirtualHardwareSimulator:
    """Both simulated Units, the D2 Sector Trigger, and the configured Vertiport_Pads."""

    def __init__(
        self,
        transport_factory: Callable[[], MqttTransport],
        clock: Clock,
        *,
        codec: MessageCodec | None = None,
        step_interval_s: float = DEFAULT_STEP_INTERVAL_S,
        airborne_drain: int = 1,
        vertiport_pads: Collection[str] = frozenset(),
    ) -> None:
        pads = frozenset(vertiport_pads)
        if not pads <= PAD_NODES:
            raise ValueError(f"Vertiport_Pads may be installed only at A1 or A4, got {sorted(pads)}")
        codec = codec or MessageCodec()
        self._obstacles: set[str] = set()
        self._units: dict[str, SimUnit] = {
            unit_id: SimUnit(
                unit_id,  # type: ignore[arg-type]
                transport_factory,
                clock,
                codec=codec,
                step_interval_s=step_interval_s,
                airborne_drain=airborne_drain,
                obstacles=self._obstacles,
            )
            for unit_id in sorted(HOME)
        }
        self._wayside = SimWayside("SECTOR_TRIGGER", transport_factory, clock, codec=codec)
        self._pads: dict[str, SimWayside] = {
            node: SimWayside("PAD", transport_factory, clock, node=node, codec=codec)
            for node in sorted(pads)
        }
        self._started = False

    # --- observable state ----------------------------------------------------------------

    @property
    def units(self) -> Mapping[str, SimUnit]:
        return dict(self._units)

    @property
    def wayside(self) -> SimWayside:
        return self._wayside

    @property
    def pads(self) -> Mapping[str, SimWayside]:
        return dict(self._pads)

    @property
    def placed_obstacles(self) -> frozenset[str]:
        return frozenset(self._obstacles)

    def unit(self, unit_id: str) -> SimUnit:
        try:
            return self._units[unit_id]
        except KeyError:
            raise ValueError(f"unknown unit id {unit_id!r}") from None

    # --- lifecycle -----------------------------------------------------------------------

    async def start(self) -> None:
        """Connect every simulated device (one MQTT client each, 12.1)."""
        if self._started:
            raise RuntimeError("the simulator is already started")
        self._started = True
        for device in (self._wayside, *self._pads.values(), *self._units.values()):
            await device.start()
        _log.info("simulator_started", pads=sorted(self._pads))

    async def stop(self) -> None:
        for device in (*self._units.values(), *self._pads.values(), self._wayside):
            await device.stop()
        self._started = False

    # --- Judge_Control_Bar device actions --------------------------------------------------

    async def trigger_alert(self, trigger: Literal["SHORT", "LONG"]) -> bool:
        """Press the D2 button `SHORT` or `LONG`; True if an alert was published."""
        return await self._wayside.trigger_alert(trigger)

    def place_obstacle(self, edge_id: str) -> None:
        """Place an obstacle on `edge_id`, halting any Unit traversing it (12.5)."""
        if edge_id not in EDGES:
            raise ValueError(f"{edge_id!r} is not a Grid Edge")
        self._obstacles.add(edge_id)
        for unit in self._units.values():
            unit.on_obstacle_placed(edge_id)
        _log.info("sim_obstacle_placed", edge_id=edge_id)

    def clear_obstacle(self, edge_id: str) -> bool:
        """Remove a placed obstacle; returns True if one was there."""
        if edge_id not in EDGES:
            raise ValueError(f"{edge_id!r} is not a Grid Edge")
        present = edge_id in self._obstacles
        self._obstacles.discard(edge_id)
        if present:
            _log.info("sim_obstacle_cleared", edge_id=edge_id)
        return present

    def has_obstacle(self, edge_id: str) -> bool:
        return edge_id in self._obstacles

    async def kill(self, unit_id: str) -> None:
        """Simulated power or C2 loss: the Broker publishes the Unit's Last Will (12.6)."""
        unit = self.unit(unit_id)
        if unit.is_killed:
            raise ValueError(f"{unit_id} is already killed")
        await unit.kill()

    def is_killed(self, unit_id: str) -> bool:
        return self.unit(unit_id).is_killed

    async def reconnect(self, unit_id: str, node: str | None = None) -> None:
        """Boot a killed Unit again, at `node` when given (Restore_Unit in SIM)."""
        unit = self.unit(unit_id)
        if node is not None and not is_node(node):
            raise ValueError(f"{node!r} is not a Grid Node")
        if not unit.is_killed:
            raise ValueError(f"{unit_id} is not killed")
        await unit.reconnect(node)

    def set_battery(self, unit_id: str, level: int) -> None:
        """Set a Unit's battery; its next telemetry reports the level (12.10)."""
        self.unit(unit_id).set_battery(level)

    def place_unit(self, unit_id: str, node: str) -> None:
        """Put a connected Unit stopped at `node` (Restore_Unit in SIM, 34.5).

        Keeps the Unit's Flight_Level and battery. Raises `ValueError` for a killed Unit or a
        non-Grid Node.
        """
        self.unit(unit_id).place(node)

    # --- quiesce (Requirement 33) ----------------------------------------------------------

    async def quiesce(self) -> dict[str, int]:
        """Stop every device from publishing until `resume()` (33.1).

        Returns each Unit's `last_seq`, the sequence floor for the reset `Reset` mutation.
        """
        floors: dict[str, int] = {}
        for unit_id, unit in self._units.items():
            floors[unit_id] = await unit.quiesce()
        await self._wayside.quiesce()
        for pad in self._pads.values():
            await pad.quiesce()
        _log.info("simulator_quiesced", floors=floors)
        return floors

    def resume(self) -> None:
        """Let every device publish again (33.1)."""
        for unit in self._units.values():
            unit.resume()
        self._wayside.resume()
        for pad in self._pads.values():
            pad.resume()
        _log.info("simulator_resumed")

    async def reset(self) -> None:
        """Clear obstacles, reconnect killed Units, and restore canonical device state (12.7)."""
        self._obstacles.clear()
        self._wayside.reset()
        for pad in self._pads.values():
            pad.reset()
        for unit in self._units.values():
            await unit.reset()
        _log.info("simulator_reset")
