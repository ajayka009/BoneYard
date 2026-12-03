"""App 2 Foreman_Agent and Scripted_Fallback_Policy, end to end (task 21.5; Requirements 4.2, 4.3,
16.1, 16.4, 16.5, 16.6, 17.8, 18.5, 18.10, 26.6, 26.9, 26.14).

The stack is the real one: the World_State_Graph with the App 2 extensions and handlers, the
UTMAirspacePolicyGate, the ActionResolver, the Command_Publisher, and an in-memory broker. The LLM
slot holds a `ScriptedChatModel` (no LLM, no network). Commands reach the broker only through the
Command_Publisher. The fallback sends no LLM request, so `request_count` stays 0.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker, PublishedRecord
from boneyard_testkit.fake_clock import FakeClock
from boneyard_testkit.scripted_llm import ScriptedChatModel, scripted_call
from contracts.messages import (
    FaultObstacle,
    NodeReached,
    RouteComplete,
    SectorAlert,
    StatusOffline,
    Telemetry,
)
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ReasonCode
from core_engine.actions.resolver import ActionResolver
from core_engine.actions.tools import ToolRegistry
from core_engine.agent.fallback import AgentMode, ToolCallSpec
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.agent.graph import CycleOutcome
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.settings import BoneyardSettings
from core_engine.world_state.graph import ApplySectorAlert, ApplyUnitMessage, WorldStateGraph
from core_engine.world_state.models import IncidentStatus, UnitStatus, WorldSnapshot
from core_engine.world_state.reducer import Trigger
from drone_dfr_utm.fallback import DfrScriptedFallbackPolicy
from drone_dfr_utm.foreman import SYSTEM_PROMPT, DfrForemanAgent, domain_context
from drone_dfr_utm.gate import UTMAirspacePolicyGate
from drone_dfr_utm.plugin import DroneDfrUtmPlugin
from drone_dfr_utm.state import (
    FLIGHT_PLANS_KEY,
    TFRS_KEY,
    flight_plans_of,
    overwatch_of,
    tfrs_of,
)
from drone_dfr_utm.tools import domain_tools

RUN = "r1"
CMD_TOPIC = "fleet/+/+/cmd"
SORTIE_TO_D2_FROM_A1 = ["A1", "A2", "B2", "C2", "D2"]
BYPASS_FROM_A4 = ["A4", "A3", "A2", "B2", "C2", "D2"]
TFR_BYPASS_FROM_A4 = ["A4", "A3", "B3", "C3", "C2", "D2"]
SYSTEM_TOOL_NAMES = {"__recover__", "__halt__", "__sector_complete__", "__pad_state__"}
APP2_TOOLS = {
    "launch_dfr_sortie",
    "execute_bingo_fuel_rth",
    "declare_tfr_airspace",
    "handoff_overwatch_station",
}


def _settings() -> BoneyardSettings:
    return BoneyardSettings.load({"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app2"})


PLUGIN = DroneDfrUtmPlugin(_settings())


class _DispatchPolicy:
    """Proposes `dispatch_unit`, which App 2 refuses (16.9). The gate must reject it."""

    def propose(
        self, trigger: Trigger, snapshot: WorldSnapshot, results: tuple[Any, ...]
    ) -> list[ToolCallSpec]:
        if results:
            return []
        return [ToolCallSpec("dispatch_unit", {"unit_id": "unit1", "destination": "D2"})]


class _SystemActionPolicy:
    """Proposes `__halt__`, a system action. The gate must reject it for agent-origin calls."""

    def propose(
        self, trigger: Trigger, snapshot: WorldSnapshot, results: tuple[Any, ...]
    ) -> list[ToolCallSpec]:
        if results:
            return []
        return [ToolCallSpec("__halt__", {"unit_id": "unit1"})]


@dataclass
class Stack:
    policy: Any = field(default_factory=DfrScriptedFallbackPolicy)
    model: ScriptedChatModel | None = None

    def __post_init__(self) -> None:
        self.clock = FakeClock(10.0)
        self.registry: ToolRegistry = builtin_registry()
        for spec in domain_tools():
            self.registry.register(spec)
        self.broker = InMemoryBroker()
        self.transport = self.broker.client()
        self.graph = WorldStateGraph(
            self.clock,
            PLUGIN.world_state_extensions(),
            tools=self.registry,
            event_handlers=PLUGIN.event_handlers(),
            run_id=RUN,
            command_index=lambda: self.pub.known_command_ids(),
        )
        self.pub = CommandPublisher(self.transport, self.graph)
        self.foreman: BaseForemanAgent = DfrForemanAgent(
            ForemanDeps(
                world=self.graph,
                gate=UTMAirspacePolicyGate(clock=self.clock, registry=self.registry),
                resolver=ActionResolver(self.registry, run_id=RUN),
                publisher=self.pub,
                clock=self.clock,
                chat_model=self.model,
                fallback_policy=self.policy,
            )
        )
        self._seq: dict[str, int] = {}

    async def start(self) -> None:
        await self.transport.connect("boneyard-core")
        self.graph.start()

    async def close(self) -> None:
        await self.graph.aclose()

    async def alert(self, trigger: str = "SHORT") -> str:
        r = await self.graph.submit(
            ApplySectorAlert(SectorAlert(sector="D2", trigger=trigger, ts_ms=1), 10.0)  # type: ignore[arg-type]
        )
        (new,) = [t for t in r.triggers if t.kind == "NEW_INCIDENT"]
        assert new.incident_id is not None
        return new.incident_id

    def _next(self, unit_id: str) -> int:
        self._seq[unit_id] = self._seq.get(unit_id, 0) + 1
        return self._seq[unit_id]

    async def unit_message(self, message: Any, at: float = 11.0) -> list[Trigger]:
        return list((await self.graph.submit(ApplyUnitMessage(message, at))).triggers)

    async def telemetry(
        self,
        unit_id: str,
        node: str,
        status: str,
        battery: int,
        fl: int | None,
        edge: str = "",
    ) -> list[Trigger]:
        message = Telemetry(
            unit_id=unit_id,  # type: ignore[arg-type]
            seq=self._next(unit_id),  # type: ignore[arg-type]
            ts_ms=1,  # type: ignore[arg-type]
            node=node,  # type: ignore[arg-type]
            edge_id=edge,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            battery_pct=battery,  # type: ignore[arg-type]
            flight_level_ft=fl,  # type: ignore[arg-type]
        )
        return await self.unit_message(message)

    async def walk(self, unit_id: str, nodes: list[str]) -> None:
        """The Unit reports each Node reached in order (NODE_REACHED, 7.1)."""
        for node in nodes:
            await self.unit_message(
                NodeReached(unit_id=unit_id, node=node, seq=self._next(unit_id), ts_ms=1)  # type: ignore[arg-type, call-arg]
            )

    async def route_complete(self, unit_id: str, command_id: str, node: str) -> Trigger:
        triggers = await self.unit_message(
            RouteComplete(
                unit_id=unit_id, command_id=command_id, node=node, seq=self._next(unit_id), ts_ms=1
            )  # type: ignore[arg-type, call-arg]
        )
        return _trigger_of(triggers, "ROUTE_COMPLETE")

    async def cycle(
        self, trigger: Trigger, mode: AgentMode = AgentMode.SCRIPTED_FALLBACK
    ) -> CycleOutcome:
        return await self.foreman.run_cycle(trigger, mode=mode)

    def snapshot(self) -> WorldSnapshot:
        return self.graph.current()

    def station_unit(self, incident_id: str) -> str | None:
        return overwatch_of(self.snapshot()).stations[incident_id].assigned_unit

    def incident_status(self, incident_id: str) -> IncidentStatus:
        return self.snapshot().incidents[incident_id].status

    def routes_to(self, unit_id: str) -> list[dict[str, Any]]:
        commands = [json.loads(r.payload) for r in self.published_for(unit_id)]
        return [c for c in commands if c["cmd"] == "ROUTE"]

    def published(self) -> list[PublishedRecord]:
        return self.broker.published_to(CMD_TOPIC)

    def published_for(self, segment: str) -> list[PublishedRecord]:
        """Command records whose topic's identifier segment (Unit ID or Sector) is `segment`."""
        return [r for r in self.published() if r.topic.split("/")[2] == segment]


@pytest.fixture
async def make() -> AsyncIterator[Callable[..., Any]]:
    stacks: list[Stack] = []

    async def _make(**kw: Any) -> Stack:
        s = Stack(**kw)
        await s.start()
        stacks.append(s)
        return s

    yield _make
    for s in stacks:
        await s.close()


def _trigger_of(triggers: list[Trigger], kind: str) -> Trigger:
    (found,) = [t for t in triggers if t.kind == kind]
    return found


def _new_incident(incident_id: str) -> Trigger:
    return Trigger("NEW_INCIDENT", 10.0, incident_id=incident_id)


def _codes(outcome: CycleOutcome) -> list[ReasonCode]:
    return [r.reason_code for r in outcome.results]


async def _launch_and_reach_dock(s: Stack, incident_id: str) -> str:
    """Launch unit1 to D2 at FL150, fly it there, and report ROUTE_COMPLETE. Returns the command
    id."""
    await s.cycle(_new_incident(incident_id))
    (route,) = s.routes_to("unit1")
    await s.telemetry("unit1", "A1", "MOVING", 100, 150)
    await s.walk("unit1", SORTIE_TO_D2_FROM_A1[1:])
    await s.route_complete("unit1", route["command_id"], "D2")
    await s.telemetry("unit1", "D2", "IDLE", 100, 150)
    return route["command_id"]


# --- the Foreman's App 2 surface ---------------------------------------------------------------


def test_dfr_foreman_supplies_only_app_hooks_and_keeps_the_core_cycle() -> None:
    assert DfrForemanAgent.build_graph is BaseForemanAgent.build_graph
    assert DfrForemanAgent.run_cycle is BaseForemanAgent.run_cycle
    assert DfrForemanAgent.system_prompt is not BaseForemanAgent.system_prompt


def test_system_prompt_fixes_no_route_or_edge_and_states_the_bingo_and_level_rules() -> None:
    assert re.search(r"[A-D][1-4]_[A-D][1-4]", SYSTEM_PROMPT) is None
    assert re.search(r"[A-D][1-4]\s*(->|→|,)\s*[A-D][1-4]", SYSTEM_PROMPT) is None
    assert "35%" in SYSTEM_PROMPT and "150" in SYSTEM_PROMPT and "300" in SYSTEM_PROMPT
    assert "not certified avionics" in " ".join(SYSTEM_PROMPT.split())
    assert "dispatch_unit" in SYSTEM_PROMPT  # named only to forbid it


async def test_domain_context_lists_station_plans_tfrs_and_battery(
    make: Callable[..., Any],
) -> None:
    s = await make()
    incident_id = await s.alert("SHORT")
    await s.cycle(_new_incident(incident_id))

    text = domain_context(s.snapshot())

    assert "Overwatch_Station unit1 at GND" in text  # no telemetry yet, so no level
    assert "unit1: status IDLE" in text
    assert "unit1 at FL150: A1 then A2 then B2 then C2 then D2" in text  # the approved plan
    assert "Locked_Edges: none" in text and "TFRs:\n- none" in text
    assert "accumulated overwatch 0 s" in text


async def test_foreman_exposes_the_four_app2_tools_and_no_system_action(
    make: Callable[..., Any],
) -> None:
    s = await make()
    names = {spec.name for spec in s.foreman.tools}
    assert names >= APP2_TOOLS
    assert not names & SYSTEM_TOOL_NAMES


# --- new incident (16.1, 16.4, 16.5) through the fallback ------------------------------------


async def test_fallback_launches_the_sortie_with_no_llm_request(make: Callable[..., Any]) -> None:
    model = ScriptedChatModel(script=lambda trigger, snapshot: [])
    s = await make(model=model)
    incident_id = await s.alert("SHORT")

    outcome = await s.cycle(_new_incident(incident_id))

    assert outcome.end == "DONE"
    assert outcome.llm_requests == 0 and model.request_count == 0  # 26.9
    assert _codes(outcome) == [ReasonCode.APPROVED]
    (route,) = s.routes_to("unit1")
    assert route["waypoints"] == SORTIE_TO_D2_FROM_A1  # the Route from the Grid, not the prompt
    assert route["flight_level_ft"] == 150 and route["end_action"] == "HOLD"
    assert s.station_unit(incident_id) == "unit1"  # 16.5
    assert s.incident_status(incident_id) is IncidentStatus.IN_PROGRESS  # 16.5


async def test_scripted_llm_path_and_fallback_leave_the_same_state(
    make: Callable[..., Any],
) -> None:
    def script(trigger: Trigger, snapshot: WorldSnapshot) -> list[Any]:
        return [
            scripted_call(
                "launch_dfr_sortie",
                unit_id="unit1",
                flight_level_ft=150,
                route=SORTIE_TO_D2_FROM_A1,
            )
        ]

    llm = await make(model=ScriptedChatModel(script=script))
    llm_incident = await llm.alert("SHORT")
    llm_outcome = await llm.cycle(_new_incident(llm_incident), mode=AgentMode.LLM)

    fallback = await make()
    fallback_incident = await fallback.alert("SHORT")
    # Proposal on the cycle-start snapshot, before the fallback cycle changes the station.
    proposed = DfrScriptedFallbackPolicy().propose(
        _new_incident(fallback_incident), fallback.snapshot(), ()
    )
    await fallback.cycle(_new_incident(fallback_incident))

    assert llm_outcome.llm_requests >= 1
    assert llm.model is not None and llm.model.request_count >= 1
    assert fallback.model is None
    # The fallback proposes the same Tool_Call the scripted model proposed.
    assert proposed == [
        ToolCallSpec(
            "launch_dfr_sortie",
            {"unit_id": "unit1", "flight_level_ft": 150, "route": SORTIE_TO_D2_FROM_A1},
        )
    ]
    assert [(r.topic, r.payload) for r in llm.published()] == [
        (r.topic, r.payload) for r in fallback.published()
    ]
    assert (
        flight_plans_of(llm.snapshot()).model_dump()
        == flight_plans_of(fallback.snapshot()).model_dump()
    )
    assert (
        overwatch_of(llm.snapshot()).model_dump() == overwatch_of(fallback.snapshot()).model_dump()
    )


# --- obstacle failover (17.6, 18.5, D12, the d2_daa flow) -------------------------------------


async def test_obstacle_fault_declares_a_tfr_hands_over_and_launches_the_relief_at_300(
    make: Callable[..., Any],
) -> None:
    s = await make()
    incident_id = await s.alert("SHORT")
    await s.cycle(_new_incident(incident_id))
    # unit1 flies out to B2 and faults on B2_C2.
    await s.telemetry("unit1", "A1", "MOVING", 100, 150)
    await s.walk("unit1", ["A2", "B2"])
    fault = await s.unit_message(
        FaultObstacle(
            unit_id="unit1",  # type: ignore[arg-type]
            seq=s._next("unit1"),  # type: ignore[arg-type]
            ts_ms=1,  # type: ignore[arg-type]
            edge_id="B2_C2",  # type: ignore[arg-type]
            node="B2",  # type: ignore[arg-type]
            flight_level_ft=150,  # type: ignore[arg-type]
            cause="SIM_OBSTACLE",  # type: ignore[arg-type]
        )
    )
    outcome = await s.cycle(_trigger_of(fault, "FAULT_OBSTACLE"))

    assert _codes(outcome) == [ReasonCode.APPROVED] * 3  # TFR, handover, relief sortie
    assert [r.tool for r in outcome.results] == [
        "declare_tfr_airspace",
        "handoff_overwatch_station",
        "launch_dfr_sortie",
    ]
    assert "B2_C2" in tfrs_of(s.snapshot()).active  # 17.2
    assert s.snapshot().locked_edges["B2_C2"].value == "FAULT_OBSTACLE"  # the lock keeps its reason
    assert s.station_unit(incident_id) == "unit2"  # 18.5
    (relief,) = s.routes_to("unit2")
    assert relief["flight_level_ft"] == 300
    assert relief["waypoints"] == TFR_BYPASS_FROM_A4  # the Path_Planner Route with B2_C2 locked


# --- LWT failover (18.4, 18.10, the lwt_c2 flow) ---------------------------------------------


async def test_offline_station_unit_is_handed_over_and_the_relief_flies_at_300(
    make: Callable[..., Any],
) -> None:
    s = await make()
    incident_id = await s.alert("SHORT")
    await _launch_and_reach_dock(s, incident_id)
    offline = await s.unit_message(StatusOffline(unit_id="unit1", lwt=True))  # type: ignore[arg-type]
    outcome = await s.cycle(_trigger_of(offline, "STATUS_OFFLINE"))

    assert [r.tool for r in outcome.results] == ["handoff_overwatch_station", "launch_dfr_sortie"]
    assert _codes(outcome) == [ReasonCode.APPROVED] * 2
    assert s.station_unit(incident_id) == "unit2"
    assert "B2_C2" not in tfrs_of(s.snapshot()).active  # an offline Unit gets no TFR
    (relief,) = s.routes_to("unit2")
    assert relief["waypoints"] == BYPASS_FROM_A4 and relief["flight_level_ft"] == 300


# --- bingo fuel relief (17.7, D13, the bingo_fuel_relief flow) -------------------------------


async def test_bingo_below_35_percent_hands_over_to_a_stacked_relief_and_returns_home(
    make: Callable[..., Any],
) -> None:
    s = await make()
    incident_id = await s.alert("SHORT")
    await _launch_and_reach_dock(s, incident_id)

    # unit1 drops below 35% on station. The relief is launched at 300 ft.
    await s.telemetry("unit1", "D2", "IDLE", 34, 150)
    bingo = Trigger("BATTERY_THRESHOLD", 12.0, unit_id="unit1", threshold=35)
    first = await s.cycle(bingo)
    assert [r.tool for r in first.results] == ["launch_dfr_sortie"]
    assert _codes(first) == [ReasonCode.APPROVED]
    (relief_route,) = s.routes_to("unit2")
    assert relief_route["flight_level_ft"] == 300
    assert relief_route["waypoints"] == BYPASS_FROM_A4
    assert s.station_unit(incident_id) == "unit1"  # not handed over until the relief is on station

    # The relief reaches D2 at 300 ft.
    await s.telemetry("unit2", "A4", "MOVING", 100, 300)
    await s.walk("unit2", BYPASS_FROM_A4[1:])
    done = await s.route_complete("unit2", relief_route["command_id"], "D2")
    await s.telemetry("unit2", "D2", "IDLE", 100, 300)

    # With the relief on station, the planned handover and unit1's RTH go in one batch.
    second = await s.cycle(done)
    assert [r.tool for r in second.results] == [
        "handoff_overwatch_station",
        "execute_bingo_fuel_rth",
    ]
    assert _codes(second) == [ReasonCode.APPROVED] * 2
    assert s.station_unit(incident_id) == "unit2"  # 18.5
    original, rth = s.routes_to("unit1")  # the sortie launched earlier, then this RTH
    assert original["flight_level_ft"] == 150
    assert rth["waypoints"] == ["D2", "C2", "B2", "A2", "A1"]  # nearest vertiport
    assert rth["end_action"] == "LAND" and rth["flight_level_ft"] == 150  # 16.6


# --- the gate still decides (4.4, 16.9, 5.11) ------------------------------------------------


async def test_a_gate_rejection_returns_its_reason_and_publishes_nothing(
    make: Callable[..., Any],
) -> None:
    s = await make(policy=_DispatchPolicy())
    incident_id = await s.alert("SHORT")

    outcome = await s.cycle(_new_incident(incident_id))

    (result,) = outcome.results
    assert not result.approved
    assert result.reason_code is ReasonCode.FLIGHT_PLAN_REQUIRED  # 16.9
    assert s.published() == []


async def test_a_system_action_proposed_by_the_policy_is_rejected(make: Callable[..., Any]) -> None:
    s = await make(policy=_SystemActionPolicy())
    incident_id = await s.alert("SHORT")

    outcome = await s.cycle(_new_incident(incident_id))

    (result,) = outcome.results
    assert result.reason_code is ReasonCode.INVALID_ACTION
    assert s.published() == []


async def test_a_healthy_station_with_no_pending_work_publishes_nothing(
    make: Callable[..., Any],
) -> None:
    s = await make()
    incident_id = await s.alert("SHORT")
    await s.cycle(_new_incident(incident_id))
    before = s.published()

    outcome = await s.cycle(_new_incident(incident_id))

    assert outcome.end == "DONE" and outcome.results == ()
    assert s.published() == before
    assert s.station_unit(incident_id) == "unit1"
    assert (
        flight_plans_of(s.snapshot()).by_unit["unit1"].command_id
        == s.routes_to("unit1")[0]["command_id"]
    )
    assert FLIGHT_PLANS_KEY in s.snapshot().ext and TFRS_KEY in s.snapshot().ext
    assert s.snapshot().units["unit1"].status is UnitStatus.IDLE
