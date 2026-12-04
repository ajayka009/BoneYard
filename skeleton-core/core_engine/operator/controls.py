"""ControlService: one handler per Judge_Control_Bar and Operator control (design "ControlService
and Operator controls"; Requirements 10.1, 10.2, 10.7, 10.8, 11.10, 12.8).

`ControlService` implements the Dashboard server's `ControlHandler`. The server has already
run stages 0-2 (rate limit, allow-list, `SIM_DISABLED`, `UNAUTHORIZED`, argument models); this
service runs the state-dependent validation and the effect:

1. The control is turned into a shared command object from `core_engine.scenarios.actions`
   (`TriggerAlert`, `PlaceObstacle`, `ClearObstacle`, `Kill`, `SetBattery`, `RestoreUnit`).
   The Demo_Scenario_Runner will submit the same objects (task 13.3), so a scenario step and
   the equivalent Judge or Operator control share one validation and one handler (22.15).
2. Every control runs under one `asyncio.Lock`, the control lock, so controls never interleave.
3. Validation failures are `BAD_ARGUMENT` with a message naming the argument (10.2, 10.8,
   12.8) and change nothing: unknown Edge, Node, or Unit; battery not an integer 0-100; kill of
   a killed Unit; Restore_Unit on a Unit not `AWAITING_RESTORE` or onto an Occupied Node;
   Clear_Obstacle on an Edge that is neither locked nor holding a placed obstacle.
4. Simulator handlers act only on the Virtual_Hardware_Simulator (11.10). Without a simulator
   (HARDWARE) they answer `SIM_DISABLED`, behind the server's own stage-1 check.

Every handled control is logged with the session, the control, and the Clock time.

`sim.reset` (`Reset`, task 11.4) runs with an origin, `JUDGE` from the Dashboard or `RUNNER`
from the Demo_Scenario_Runner's step 1. Under the control lock it ends the running reasoning
cycle through `CycleRunner.cancel_all()` (no pending command of that cycle is published), then
quiesces the devices (task 28.3, Requirement 33): it records each Unit's last sequence number,
drains the ingress so messages already delivered are applied first (when the transport can
report its queue), resets the simulator (obstacles cleared, killed Units reconnected, canonical
device state, green wayside LED), commits the `Reset` mutation with those sequence floors
(canonical World_State_Graph with no Halt_Latch and no Recovery_Pending), resumes the devices
(also when a step fails), and then calls `cancel_all()` once more so triggers raised by device
messages from before the reset start no cycle. The run's token totals and
`AgentMode` live in the CycleRunner and are left unchanged (12.7). The reset should finish
within 2 s; a slower one is logged as `reset_slow`. A Judge reset cancels a running scenario
first (22.11); a `RUNNER` reset never cancels its run (22.3).

Demo scenarios (task 13.3, Requirement 22). `ControlService` implements `ScenarioActionPort`:
`execute(action, origin="RUNNER", guard)` takes the control lock, evaluates `guard()` inside
it immediately before the handler, and returns a `skipped` result without executing anything
when the guard is false (22.11). Otherwise it runs the same handler as the equivalent
Judge_Control_Bar or Operator control (22.15). `sim.run_scenario` (cancel-and-replace,
`BAD_ARGUMENT` for a missing, non-string, or unregistered id, 22.4) and `sim.cancel_scenario`
(a no-op returning the current status when nothing runs, 22.12) call the runner's `start()` and
`cancel()` under the same lock, so a cancellation that has returned can never be followed by
an action of the cancelled run. There is one runner per Core_Engine, shared by every session
(22.17). Without a runner, or with a runner built without a port (HARDWARE), both controls
answer `SIM_DISABLED`.

`incident.retry` and `incident.cancel` (task 11.5) run under the control lock through
`core_engine.operator.incidents.IncidentHandlers` (Requirement 24). They are Operator actions,
not Scenario_Actions: the Demo_Scenario_Runner never invokes them (D18 A).

The E-Stop controls `unit.halt` and `fleet.halt_all` (task 11.6, Requirement 25) take the fast
path of `core_engine.operator.estop.EStopHandlers`: they never wait for the control lock or a
running reasoning cycle (25.1). `unit.recover`, `unit.release`, and `fleet.release_all` run under
the control lock through the same handlers. They are Operator actions, not Scenario_Actions.

`sim.reconnect_unit` (task 28.5, Requirement 34) boots a killed simulated Unit at its last Node
under the control lock; `BAD_ARGUMENT` for a missing, unknown, or not-killed Unit. After a
successful Restore_Unit commit in SIM, the simulated Unit is placed at the confirmed Node (34.5).

`UNWIRED_CONTROLS` lists controls whose handlers belong to later tasks; they answer
`NOT_ALLOWED` ("not wired yet") and change nothing. It is currently empty.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

import structlog
from pydantic import BaseModel

from core_engine.actions.models import ReasonCode
from core_engine.clock import Clock
from core_engine.agent.triggers import HoldingUnitResolver
from core_engine.grid import HOME, is_edge, is_node
from core_engine.operator.estop import EStopHandlers, HaltTrace
from core_engine.operator.incidents import IncidentHandlers, SectorCompleter
from core_engine.scenarios.actions import (
    ClearObstacle,
    Kill,
    PlaceObstacle,
    Reset,
    RestoreUnit,
    ScenarioAction,
    SetBattery,
    TriggerAlert,
)
from core_engine.scenarios.port import ControlResult
from core_engine.scenarios.spec import RunStatus, ScenarioStatus
from core_engine.world_state import graph as wsg
from core_engine.world_state.graph import WorldStateGraph
from core_engine.world_state.models import UnitStatus
from core_engine.world_state.predicates import occupied
from ui_components.protocol import (
    ClearObstacleControl,
    FleetHaltAllControl,
    FleetReleaseAllControl,
    IncidentCancelControl,
    IncidentRetryControl,
    RestoreUnitControl,
    SimKillUnitControl,
    SimPlaceObstacleControl,
    SimReconnectUnitControl,
    SimResetControl,
    SimSetBatteryControl,
    SimTriggerAlertControl,
    UnitHaltControl,
    UnitRecoverControl,
    UnitReleaseControl,
)
from ui_components.server import ControlOutcome, ControlSession
from virtual_hardware.simulator import VirtualHardwareSimulator

if TYPE_CHECKING:
    from core_engine.scenarios.runner import DemoScenarioRunner

__all__ = [
    "CycleCanceller",
    "ControlOrigin",
    "ControlService",
    "RESET_BUDGET_S",
    "RESET_DRAIN_S",
    "Reconnect",
    "RUNNER_SESSION",
    "SCENARIO_CONTROLS",
    "UNWIRED_CONTROLS",
]

#: Session label logged for Scenario_Actions executed by the Demo_Scenario_Runner.
RUNNER_SESSION: Final = "scenario-runner"

#: Scenario controls (`SimRunScenarioControl`, `SimCancelScenarioControl`), handled by type name.
SCENARIO_CONTROLS: Final = frozenset({"sim.run_scenario", "sim.cancel_scenario"})

_SIM_DISABLED_MESSAGE: Final = "Simulator controls are disabled in HARDWARE mode"

_log = structlog.get_logger(__name__)

ControlOrigin = Literal["JUDGE", "OPERATOR", "RUNNER"]

#: Controls whose handlers belong to later tasks; answered `NOT_ALLOWED` until then.
UNWIRED_CONTROLS: Final[Mapping[str, str]] = {}

_SIM_ACTIONS: Final = (TriggerAlert, PlaceObstacle, Kill, SetBattery)

#: Requirement 12.7: a reset completes within 2 s.
RESET_BUDGET_S: Final = 2.0

#: Time the reset waits for the Core_Engine's ingress to apply messages the Broker already
#: delivered (Requirement 33.2, 33.3). Used only when the transport can report its queue.
RESET_DRAIN_S: Final = 0.5


@dataclass(frozen=True)
class Reconnect:
    """Judge control `sim.reconnect_unit`: boot a killed simulated Unit again (Requirement 34.1).

    Defined here rather than in `core_engine.scenarios.actions`, because it is not a step action
    of a Demo_Scenario_Spec and so is not part of the `ScenarioAction` union.
    """

    unit_id: str


class CycleCanceller(Protocol):
    """The part of the CycleRunner the reset needs."""

    async def cancel_all(self, reason: str = "reset") -> None: ...


def _accepted(message: str) -> ControlOutcome:
    return ControlOutcome(True, ReasonCode.ACCEPTED, message)


def _bad(message: str) -> ControlOutcome:
    return ControlOutcome(False, ReasonCode.BAD_ARGUMENT, message)


def _action_of(control: BaseModel) -> ScenarioAction | None:
    """The shared command object for a wired control, or None."""
    if isinstance(control, ClearObstacleControl):
        return ClearObstacle(control.edge_id)
    if isinstance(control, RestoreUnitControl):
        return RestoreUnit(control.unit_id, control.node)
    if isinstance(control, SimTriggerAlertControl):
        return TriggerAlert(control.trigger)
    if isinstance(control, SimPlaceObstacleControl):
        return PlaceObstacle(control.edge_id)
    if isinstance(control, SimKillUnitControl):
        return Kill(control.unit_id)
    if isinstance(control, SimSetBatteryControl):
        return SetBattery(control.unit_id, control.level)
    if isinstance(control, SimResetControl):
        return Reset()
    return None


class ControlService:
    """Validates and executes Judge_Control_Bar and Operator controls under the control lock."""

    def __init__(
        self,
        world: WorldStateGraph,
        clock: Clock,
        *,
        simulator: VirtualHardwareSimulator | None = None,
        cycle_runner: CycleCanceller | None = None,
        system_actions: SectorCompleter | None = None,
        holding_unit: HoldingUnitResolver | None = None,
        hub: HaltTrace | None = None,
        scenarios: DemoScenarioRunner | None = None,
        ingress_drain: Callable[[float], Awaitable[bool]] | None = None,
    ) -> None:
        self._world = world
        self._clock = clock
        self._simulator = simulator
        self._cycle_runner = cycle_runner
        self._scenarios = scenarios
        # Dashboard hub: HALT trace entries, the "Release all" control, and the trace clear
        # after a successful reset (12.7). None in tests that do not wire a Dashboard.
        self._hub = hub
        # Waits until the ingress has applied every message the Broker already delivered; the
        # reset calls it before the simulator reset (Requirement 33.2). None when the transport
        # cannot report its queue (an external Broker client).
        self._ingress_drain = ingress_drain
        self._lock = asyncio.Lock()
        submitter = system_actions if callable(getattr(system_actions, "submit", None)) else None
        self._estop = EStopHandlers(
            world, clock, system_actions=submitter, hub=hub  # type: ignore[arg-type]
        )
        cycles = cycle_runner if _is_incident_cycles(cycle_runner) else None
        self._incidents = IncidentHandlers(
            world,
            clock,
            cycles=cycles,  # type: ignore[arg-type]
            system_actions=system_actions,
            holding_unit=holding_unit,
        )

    @property
    def control_lock(self) -> asyncio.Lock:
        return self._lock

    @property
    def simulator(self) -> VirtualHardwareSimulator | None:
        return self._simulator

    @property
    def scenarios(self) -> DemoScenarioRunner | None:
        return self._scenarios

    def attach_scenarios(self, runner: DemoScenarioRunner) -> None:
        """Wire the Demo_Scenario_Runner. The runner takes this service as its port, so the two
        are built in turn and joined here (composition root)."""
        if self._scenarios is not None and self._scenarios is not runner:
            raise RuntimeError("a Demo_Scenario_Runner is already attached")
        self._scenarios = runner

    def scenario_status(self) -> ScenarioStatus:
        """The shared runner's current Scenario_Status (`IDLE` without a runner)."""
        runner = self._scenarios
        return runner.status() if runner is not None else ScenarioStatus.idle()

    # --- ScenarioActionPort ------------------------------------------------------------------

    async def execute(
        self,
        action: ScenarioAction,
        *,
        origin: Literal["RUNNER"],
        guard: Callable[[], bool],
    ) -> ControlResult:
        """Run one Scenario_Action for the Demo_Scenario_Runner (22.15).

        `guard()` is evaluated inside the control lock immediately before the handler; when it
        is false the run was cancelled or finished meanwhile, and nothing is executed (22.11).
        The handler is the one the equivalent Judge or Operator control uses, so validation and
        effects are identical (D17 (e)). A runner reset (`origin="RUNNER"`) never cancels the
        run that issued it (22.3)."""
        if origin != "RUNNER":
            raise ValueError(f"ScenarioActionPort.execute origin must be 'RUNNER', not {origin!r}")
        async with self._lock:
            if not guard():
                result = ControlResult.skip()
                _log.info("scenario_action_skipped", action=_describe(action), at=self._clock.now())
                return result
            outcome = await self._run_handler(action, RUNNER_SESSION, "RUNNER")
        self._log(type(action).__name__, RUNNER_SESSION, outcome, origin="RUNNER",
                  action=_describe(action))
        if outcome.accepted:
            return ControlResult.ok(outcome.message)
        return ControlResult.rejected(outcome.reason_code.value, outcome.message)

    async def reset_for_new_session(self) -> None:
        """Reset the shared simulation for a new browser session (hosted demo).

        Runs under the control lock. It cancels the current scenario, restores the canonical
        devices and world state, and shows IDLE so the new session does not see the previous
        run's terminal status. A same-tab reconnect does not call this.
        """
        async with self._lock:
            self._cancel_running_scenario("new browser session")
            outcome = await self._reset("JUDGE")
            if outcome.accepted and self._scenarios is not None:
                self._scenarios.reset_status()

    # --- scenario controls -------------------------------------------------------------------

    async def run_scenario(self, scenario_id: object, *, session: str) -> ControlOutcome:
        """`sim.run_scenario`: start `scenario_id`, cancelling and replacing a running run
        (22.3, 22.4, 22.11). Runs under the control lock."""
        async with self._lock:
            runner = self._scenarios
            if runner is None or not runner.enabled:
                outcome = ControlOutcome(False, ReasonCode.SIM_DISABLED, _SIM_DISABLED_MESSAGE)
            else:
                outcome = _outcome_of(runner.start(scenario_id))
        self._log("sim.run_scenario", session, outcome, origin="JUDGE",
                  scenario_id=scenario_id if isinstance(scenario_id, str) else repr(scenario_id))
        return outcome

    async def cancel_scenario(self, *, session: str) -> ControlOutcome:
        """`sim.cancel_scenario`: cancel the running run; with none running, accept and leave
        the current Scenario_Status unchanged (22.11, 22.12). Runs under the control lock."""
        async with self._lock:
            runner = self._scenarios
            if runner is None or not runner.enabled:
                outcome = ControlOutcome(False, ReasonCode.SIM_DISABLED, _SIM_DISABLED_MESSAGE)
            else:
                outcome = _cancel_outcome(runner, "sim.cancel_scenario")
        self._log("sim.cancel_scenario", session, outcome, origin="JUDGE")
        return outcome

    # --- ControlHandler ------------------------------------------------------------------

    async def handle(self, control: BaseModel, session: ControlSession) -> ControlOutcome:
        ctype = str(getattr(control, "type", type(control).__name__))
        owner = UNWIRED_CONTROLS.get(ctype)
        if owner is not None:
            # E-Stop controls must never queue behind the control lock (25.1).
            outcome = ControlOutcome(
                False, ReasonCode.NOT_ALLOWED, f"control {ctype!r} is not wired yet ({owner})"
            )
            self._log(ctype, session.session_id, outcome)
            return outcome
        if isinstance(control, (UnitHaltControl, FleetHaltAllControl)):
            # E-Stop fast path: no control lock, no wait for a reasoning cycle (25.1).
            sid = session.session_id
            if isinstance(control, UnitHaltControl):
                outcome = await self._estop.halt(control.unit_id, sid)
            else:
                outcome = await self._estop.halt_all(sid)
            self._log(ctype, sid, outcome, origin="OPERATOR")
            return outcome
        if isinstance(control, (UnitRecoverControl, UnitReleaseControl, FleetReleaseAllControl)):
            return await self._unit_control(control, session.session_id)
        if isinstance(control, (IncidentRetryControl, IncidentCancelControl)):
            return await self._incident_control(control, session.session_id)
        if isinstance(control, SimReconnectUnitControl):
            return await self.reconnect(Reconnect(control.unit_id), session=session.session_id)
        if ctype == "sim.run_scenario":
            return await self.run_scenario(getattr(control, "scenario_id", None),
                                           session=session.session_id)
        if ctype == "sim.cancel_scenario":
            return await self.cancel_scenario(session=session.session_id)
        action = _action_of(control)
        if action is None:
            outcome = ControlOutcome(False, ReasonCode.NOT_ALLOWED, f"unknown control {ctype!r}")
            self._log(ctype, session.session_id, outcome)
            return outcome
        origin: ControlOrigin = "JUDGE" if ctype.startswith("sim.") else "OPERATOR"
        return await self.apply(action, session=session.session_id, origin=origin, control_type=ctype)

    async def apply(
        self,
        action: ScenarioAction,
        *,
        session: str,
        origin: ControlOrigin,
        control_type: str | None = None,
    ) -> ControlOutcome:
        """Validate and execute one command object under the control lock."""
        async with self._lock:
            outcome = await self._run_handler(action, session, origin)
        self._log(control_type or type(action).__name__, session, outcome, origin=origin,
                  action=_describe(action))
        return outcome

    async def _run_handler(
        self, action: ScenarioAction, session: str, origin: ControlOrigin
    ) -> ControlOutcome:
        """The shared handler for one command object. Caller holds the control lock."""
        try:
            if isinstance(action, Reset):
                if origin != "RUNNER" and self._simulator is not None:
                    # A Judge reset cancels a running scenario before resetting (22.11); the
                    # runner's own step-1 reset does not cancel its run (22.3).
                    self._cancel_running_scenario("judge reset")
                return await self._reset(origin)
            return await self._execute(action, session)
        except ValueError as exc:  # the simulator refused an argument (wiring guard)
            return _bad(str(exc))

    def _cancel_running_scenario(self, reason: str) -> None:
        runner = self._scenarios
        if runner is not None:
            runner.cancel(reason)

    async def _incident_control(
        self, control: IncidentRetryControl | IncidentCancelControl, session: str
    ) -> ControlOutcome:
        """Incident_Retry / Incident_Cancel under the control lock (Requirement 24)."""
        async with self._lock:
            if isinstance(control, IncidentRetryControl):
                outcome = await self._incidents.retry(control.incident_id, session)
            else:
                outcome = await self._incidents.cancel(control.incident_id, control.reason, session)
        self._log(control.type, session, outcome, origin="OPERATOR", incident_id=control.incident_id)
        return outcome

    async def _unit_control(
        self, control: UnitRecoverControl | UnitReleaseControl | FleetReleaseAllControl, session: str
    ) -> ControlOutcome:
        """Unit_Recover / Unit_Release under the control lock (25.5, 25.10-25.12)."""
        async with self._lock:
            if isinstance(control, UnitRecoverControl):
                outcome = await self._estop.recover(control.unit_id, session)
            elif isinstance(control, UnitReleaseControl):
                outcome = await self._estop.release(control.unit_id, session)
            else:
                outcome = await self._estop.release_all(session)
        self._log(control.type, session, outcome, origin="OPERATOR",
                  unit_id=getattr(control, "unit_id", None))
        return outcome

    async def halt(self, unit_ids: tuple[str, ...] | None, *, session: str) -> ControlOutcome:
        """E-Stop without a protocol model: `None` halts the fleet, else one Unit."""
        if unit_ids is None:
            return await self._estop.halt_all(session)
        if len(unit_ids) != 1:
            return ControlOutcome(False, ReasonCode.BAD_ARGUMENT, "halt names exactly one unit_id")
        return await self._estop.halt(unit_ids[0], session)

    async def reconnect(self, command: Reconnect, *, session: str) -> ControlOutcome:
        """`sim.reconnect_unit`: boot a killed simulated Unit again (Requirement 34). Runs under
        the control lock and is logged like every other control."""
        async with self._lock:
            outcome = await self._reconnect(command)
        self._log("sim.reconnect_unit", session, outcome, origin="JUDGE", unit_id=command.unit_id)
        return outcome

    async def retry_incident(self, incident_id: str, *, session: str) -> ControlOutcome:
        """`incident.retry` without a protocol model (tests and internal callers)."""
        return await self._incident_control(IncidentRetryControl(incident_id=incident_id), session)

    async def cancel_incident(self, incident_id: str, reason: str, *, session: str) -> ControlOutcome:
        """`incident.cancel` without a protocol model. `reason` is validated by the handler."""
        control = IncidentCancelControl.model_construct(
            type="incident.cancel", incident_id=incident_id, reason=reason
        )
        return await self._incident_control(control, session)

    # --- handlers --------------------------------------------------------------------------

    async def _execute(self, action: ScenarioAction, session: str) -> ControlOutcome:
        if isinstance(action, ClearObstacle):
            return await self._clear_obstacle(action, session)
        if isinstance(action, RestoreUnit):
            return await self._restore_unit(action, session)
        if isinstance(action, _SIM_ACTIONS):
            sim = self._simulator
            if sim is None:
                return ControlOutcome(
                    False, ReasonCode.SIM_DISABLED, "Simulator controls are disabled in HARDWARE mode"
                )
            if isinstance(action, TriggerAlert):
                return await self._trigger_alert(sim, action)
            if isinstance(action, PlaceObstacle):
                return self._place_obstacle(sim, action)
            if isinstance(action, Kill):
                return await self._kill(sim, action)
            return self._set_battery(sim, action)
        return ControlOutcome(
            False, ReasonCode.NOT_ALLOWED, f"{type(action).__name__} is not wired yet"
        )

    async def _reset(self, origin: ControlOrigin) -> ControlOutcome:
        """Simulation reset (12.7). Runs under the control lock."""
        sim = self._simulator
        if sim is None:
            return ControlOutcome(
                False, ReasonCode.SIM_DISABLED, "Simulator controls are disabled in HARDWARE mode"
            )
        started = self._clock.now()
        # 1. End the running reasoning cycle before anything changes, so none of its pending
        #    Tool_Calls is published (12.7).
        if self._cycle_runner is not None:
            await self._cycle_runner.cancel_all("reset")
        # 2-6. Device side is silenced while the core is reset (Requirement 33). Every step
        #    after the quiesce is in the try, so the devices resume even when a step fails.
        try:
            # 2. Stop every device from publishing; the returned per-Unit last sequence numbers
            #    are the floors the reset commits (33.1, 33.2).
            floors = await sim.quiesce()
            # 3. Apply what the Broker already delivered, so no pre-reset message is still
            #    queued when the reset commits (33.2, 33.3). A timeout is logged; the sequence
            #    floors still discard any such message that is applied later.
            if self._ingress_drain is not None and not await self._ingress_drain(RESET_DRAIN_S):
                _log.warning("reset_drain_timeout", timeout_s=RESET_DRAIN_S)
            # 4. Canonical device state: obstacles removed, killed Units reconnected, Units at
            #    their Home_Nodes, wayside LED green. Quiesced devices publish nothing here.
            await sim.reset()
            # 5. Canonical World_State_Graph: no Halt_Latch, no Recovery_Pending, no Incidents,
            #    extension state reset through `on_reset`. The floors discard any later message
            #    at or below the last sequence number each Unit published before the reset.
            r = await self._world.submit(wsg.Reset(seq_floor=floors))
            if not r.ok:
                _log.error("reset_world_failed", error=r.error)
                return ControlOutcome(False, ReasonCode.BAD_ARGUMENT, f"reset failed: {r.error}")
        finally:
            # 6. Devices publish again; each Unit continues from its floor (33.1).
            sim.resume()
        # 7. Triggers raised by device messages from before the reset concern state that no
        #    longer exists; drop them and any cycle they started.
        if self._cycle_runner is not None:
            await self._cycle_runner.cancel_all("reset")
        # The run's trace history belongs to the state that no longer exists. Clear it for
        # every session (Judge reset, new-session reset, and the runner's step-1 reset).
        if self._hub is not None:
            self._hub.clear_trace()
        elapsed = self._clock.now() - started
        if elapsed > RESET_BUDGET_S:
            _log.warning("reset_slow", elapsed_s=elapsed, budget_s=RESET_BUDGET_S, origin=origin)
        return _accepted("Simulation reset")

    async def _clear_obstacle(self, action: ClearObstacle, session: str) -> ControlOutcome:
        edge = action.edge_id
        if not is_edge(edge):
            return _bad(f"edge_id {edge!r} is not one of the 24 Grid Edges")
        locked = edge in self._world.current().locked_edges
        sim = self._simulator
        placed = sim is not None and sim.has_obstacle(edge)
        if not locked and not placed:
            return _bad(f"edge_id {edge} is neither a Locked_Edge nor holding a placed obstacle")
        # Remove the simulated obstacle first, so a Unit recovered after the unlock does not
        # meet it again.
        if placed:
            assert sim is not None
            sim.clear_obstacle(edge)
        if locked:
            r = await self._world.submit(wsg.ClearObstacle(edge, session))
            if not r.ok:
                return _bad(f"edge_id {edge}: {r.error}")
        parts = [p for p, on in (("unlocked", locked), ("simulated obstacle removed", placed)) if on]
        return _accepted(f"{edge} cleared ({', '.join(parts)})")

    async def _reconnect(self, command: Reconnect) -> ControlOutcome:
        """Boot a killed simulated Unit at its last Node. Caller holds the control lock."""
        sim = self._simulator
        if sim is None:
            return ControlOutcome(False, ReasonCode.SIM_DISABLED, _SIM_DISABLED_MESSAGE)
        unit_id = command.unit_id
        if not unit_id:
            return _bad("unit_id is missing")
        if unit_id not in HOME:
            return _bad(f"unit_id {unit_id!r} is not unit1 or unit2")
        if not sim.is_killed(unit_id):
            return _bad(f"unit_id {unit_id} is not killed")
        await sim.reconnect(unit_id)
        # The reducer sets AWAITING_RESTORE on the first telemetry (10.6); Restore_Unit confirms
        # the Node afterwards (Requirement 34.2).
        return _accepted(f"{unit_id} reconnected; Restore_Unit confirms its Node")

    async def _restore_unit(self, action: RestoreUnit, session: str) -> ControlOutcome:
        unit_id, node = action.unit_id, action.node
        snap = self._world.current()
        unit = snap.units.get(unit_id) if unit_id in HOME else None  # type: ignore[call-overload]
        if unit is None:
            return _bad(f"unit_id {unit_id!r} is not unit1 or unit2")
        if not is_node(node):
            return _bad(f"node {node!r} is not a Grid Node (A1-D4)")
        if unit.status is not UnitStatus.AWAITING_RESTORE:
            return _bad(f"unit_id {unit_id} is {unit.status}; Restore_Unit needs AWAITING_RESTORE")
        sim = self._simulator
        if sim is not None and sim.is_killed(unit_id):
            # Checked before the commit, so a refused Restore_Unit changes nothing.
            return _bad(f"unit_id {unit_id} is killed in the simulator; reconnect it first")
        for other in snap.units.values():
            if other.unit_id != unit_id and node in occupied(other):
                return _bad(f"node {node} is Occupied by {other.unit_id}")
        r = await self._world.submit(wsg.RestoreUnit(unit_id, node, session))  # type: ignore[arg-type]
        if not r.ok:
            return _bad(f"Restore_Unit {unit_id} at {node}: {r.error}")
        if sim is not None:
            # Requirement 34.5: the simulated Unit reports the confirmed Node in its next telemetry.
            sim.place_unit(unit_id, node)
        return _accepted(f"{unit_id} restored at {node}")

    async def _trigger_alert(self, sim: VirtualHardwareSimulator, action: TriggerAlert) -> ControlOutcome:
        if action.trigger not in ("SHORT", "LONG"):
            return _bad(f"trigger {action.trigger!r} must be SHORT or LONG")
        if await sim.trigger_alert(action.trigger):
            return _accepted(f"D2 alert {action.trigger} published")
        # The simulated button behaves like the real one: no alert while red or disconnected (8.3, 8.6).
        return _accepted(f"D2 {action.trigger} press published no alert (wayside LED red or disconnected)")

    def _place_obstacle(self, sim: VirtualHardwareSimulator, action: PlaceObstacle) -> ControlOutcome:
        if not is_edge(action.edge_id):
            return _bad(f"edge_id {action.edge_id!r} is not one of the 24 Grid Edges")
        sim.place_obstacle(action.edge_id)
        return _accepted(f"Obstacle placed on {action.edge_id}")

    async def _kill(self, sim: VirtualHardwareSimulator, action: Kill) -> ControlOutcome:
        if action.unit_id not in HOME:
            return _bad(f"unit_id {action.unit_id!r} is not unit1 or unit2")
        if sim.is_killed(action.unit_id):
            return _bad(f"unit_id {action.unit_id} is already killed")
        await sim.kill(action.unit_id)
        return _accepted(f"{action.unit_id} killed")

    def _set_battery(self, sim: VirtualHardwareSimulator, action: SetBattery) -> ControlOutcome:
        if action.unit_id not in HOME:
            return _bad(f"unit_id {action.unit_id!r} is not unit1 or unit2")
        level = action.level
        if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 100:
            return _bad(f"level {level!r} must be an integer from 0 to 100")
        sim.set_battery(action.unit_id, level)
        return _accepted(f"{action.unit_id} battery set to {level}%")

    # --- logging ---------------------------------------------------------------------------

    def _log(self, control_type: str, session: str, outcome: ControlOutcome, **extra: Any) -> None:
        _log.info(
            "control_handled",
            control_type=control_type,
            session=session,
            accepted=outcome.accepted,
            reason_code=outcome.reason_code.value,
            message=outcome.message,
            at=self._clock.now(),
            **extra,
        )


def _is_incident_cycles(runner: object) -> bool:
    return callable(getattr(runner, "enqueue", None)) and callable(
        getattr(runner, "cancel_for_incident", None)
    )


def _outcome_of(result: ControlResult) -> ControlOutcome:
    """A runner `ControlResult` as a Dashboard `ControlOutcome`."""
    try:
        code = ReasonCode(result.reason_code)
    except ValueError:
        code = ReasonCode.ACCEPTED if result.accepted else ReasonCode.BAD_ARGUMENT
    return ControlOutcome(result.accepted, code, result.message)


def _cancel_outcome(runner: DemoScenarioRunner, reason: str) -> ControlOutcome:
    was_running = runner.status().status is RunStatus.RUNNING
    status = runner.cancel(reason)
    message = f"Scenario {status.scenario_id} cancelled" if was_running else "No scenario running"
    # The control_result carries the Scenario_Status after the request (22.11, 22.12).
    return ControlOutcome(True, ReasonCode.ACCEPTED, message, scenario_status=status.to_dict())


def _describe(action: ScenarioAction) -> dict[str, Any]:
    return {"kind": type(action).__name__, **vars(action)}
