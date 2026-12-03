"""App 1 Foreman_Agent and Scripted_Fallback_Policy, end to end (task 18.4; Requirements 4.2, 4.3,
14.1, 14.2, 14.5, 14.7, 14.8, 26.6, 26.9, 26.14).

The stack is the real one: the World_State_Graph with the App 1 extensions and handlers, the
PTC_Gate, the ActionResolver, the Command_Publisher, and an in-memory broker. The LLM slot holds a
`ScriptedChatModel` (no LLM, no network). Commands reach the broker only through the
Command_Publisher. The fallback sends no LLM request, so the model's `request_count` stays 0.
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
from contracts.messages import NodeReached, RouteComplete, SectorAlert, StatusOffline
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ReasonCode
from core_engine.actions.resolver import ActionResolver
from core_engine.actions.tools import ToolRegistry
from core_engine.agent.budget import TokenBudget
from core_engine.agent.fallback import AgentMode, ToolCallSpec
from core_engine.agent.foreman import BaseForemanAgent, ForemanDeps
from core_engine.agent.graph import CycleOutcome
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.settings import BoneyardSettings
from core_engine.world_state.graph import ApplySectorAlert, ApplyUnitMessage, WorldStateGraph
from core_engine.world_state.models import IncidentStatus, WorldSnapshot
from core_engine.world_state.reducer import Trigger
from yard_dispatcher.fallback import YardScriptedFallbackPolicy
from yard_dispatcher.foreman import SYSTEM_PROMPT, YardForemanAgent, domain_context
from yard_dispatcher.gate import PTCBlockSignalingGate
from yard_dispatcher.plugin import YardDispatcherPlugin
from yard_dispatcher.state import (
    MANIFESTS_KEY,
    ManifestsExtension,
    ManifestsState,
    ReservedEdgesExtension,
)
from yard_dispatcher.tools import yard_domain_tools

EXTENSIONS = (ManifestsExtension(), ReservedEdgesExtension())
RUN = "r1"
CMD_TOPIC = "fleet/+/+/cmd"  # the subscription filter used to read every command record
DOCK_ROUTE_FROM_A4 = ["A4", "A3", "A2", "B2", "C2", "D2"]


def _app_handlers() -> Any:
    settings = BoneyardSettings.load({"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"})
    return YardDispatcherPlugin(settings).event_handlers()


HANDLERS = _app_handlers()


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
    policy: Any = field(default_factory=YardScriptedFallbackPolicy)
    model: ScriptedChatModel | None = None

    def __post_init__(self) -> None:
        self.clock = FakeClock(10.0)
        self.registry: ToolRegistry = builtin_registry()
        for spec in yard_domain_tools():
            self.registry.register(spec)
        self.broker = InMemoryBroker()
        self.transport = self.broker.client()
        self.graph = WorldStateGraph(
            self.clock,
            EXTENSIONS,
            tools=self.registry,
            event_handlers=HANDLERS,
            run_id=RUN,
            command_index=lambda: self.pub.known_command_ids(),
        )
        self.pub = CommandPublisher(self.transport, self.graph)
        self.foreman: BaseForemanAgent = YardForemanAgent(
            ForemanDeps(
                world=self.graph,
                gate=PTCBlockSignalingGate(clock=self.clock, registry=self.registry),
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

    async def alert(self, trigger: str = "LONG") -> str:
        r = await self.graph.submit(
            ApplySectorAlert(SectorAlert(sector="D2", trigger=trigger, ts_ms=1), 10.0)
        )  # type: ignore[arg-type]
        (new,) = [t for t in r.triggers if t.kind == "NEW_INCIDENT"]
        assert new.incident_id is not None
        return new.incident_id

    async def unit_message(self, message: Any) -> list[Trigger]:
        return list((await self.graph.submit(ApplyUnitMessage(message, 11.0))).triggers)

    async def walk(self, unit_id: str, nodes: tuple[str, ...]) -> list[Trigger]:
        """The Unit reports each Node reached in order (NODE_REACHED, 7.1)."""
        triggers: list[Trigger] = []
        for node in nodes:
            triggers += await self.unit_message(
                NodeReached(unit_id=unit_id, node=node, seq=self._next(unit_id), ts_ms=1)
            )  # type: ignore[arg-type, call-arg]
        return triggers

    def _next(self, unit_id: str) -> int:
        self._seq[unit_id] = self._seq.get(unit_id, 0) + 1
        return self._seq[unit_id]

    async def cycle(
        self, trigger: Trigger, mode: AgentMode = AgentMode.SCRIPTED_FALLBACK, **kw: Any
    ) -> CycleOutcome:
        return await self.foreman.run_cycle(trigger, mode=mode, **kw)

    def manifests(self) -> ManifestsState:
        state = self.graph.current().ext[MANIFESTS_KEY]
        assert isinstance(state, ManifestsState)
        return state

    def only_manifest(self) -> Any:
        (manifest,) = self.manifests().manifests.values()
        return manifest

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


def _new_incident(incident_id: str) -> Trigger:
    return Trigger("NEW_INCIDENT", 10.0, incident_id=incident_id)


def _trigger_of(triggers: list[Trigger], kind: str) -> Trigger:
    (found,) = [t for t in triggers if t.kind == kind]
    return found


# --- the Foreman's App 1 surface ---------------------------------------------------------


def test_yard_foreman_supplies_only_app_hooks_and_keeps_the_core_cycle() -> None:
    assert YardForemanAgent.build_graph is BaseForemanAgent.build_graph
    assert YardForemanAgent.run_cycle is BaseForemanAgent.run_cycle
    assert YardForemanAgent.system_prompt is not BaseForemanAgent.system_prompt


def test_system_prompt_fixes_no_route_or_edge() -> None:
    assert re.search(r"[A-D][1-4]_[A-D][1-4]", SYSTEM_PROMPT) is None
    assert re.search(r"[A-D][1-4]\s*(->|→|,)\s*[A-D][1-4]", SYSTEM_PROMPT) is None
    assert "dispatch_unit" in SYSTEM_PROMPT and "Path_Planner" in SYSTEM_PROMPT


async def test_domain_context_lists_custody_and_reservations(make: Callable[..., Any]) -> None:
    s = await make()
    incident_id = await s.alert("LONG")
    await s.cycle(_new_incident(incident_id))

    text = domain_context(s.graph.current())

    assert "MAN-1" in text and "custody unit1" in text
    assert "unit1: status IDLE" in text and "Locked_Edges: none" in text
    assert "A1_A2" in text  # the reservation shows state; the prompt itself fixes no Route


# --- new incident (14.1, 14.2) through the fallback ------------------------------------------


async def test_fallback_dispatches_a_new_incident_with_no_llm_request(
    make: Callable[..., Any],
) -> None:
    model = ScriptedChatModel(script=lambda trigger, snapshot: [])
    s = await make(model=model)
    incident_id = await s.alert("LONG")
    budget = TokenBudget(cycle_cap=8_000, run_budget=2_000_000)

    outcome = await s.cycle(_new_incident(incident_id), budget=budget)

    assert outcome.end == "DONE"
    assert outcome.llm_requests == 0 and model.request_count == 0  # 26.9
    assert budget.run_used == 0  # no tokens counted
    assert [r.reason_code for r in outcome.results] == [ReasonCode.APPROVED, ReasonCode.APPROVED]

    manifest = s.only_manifest()
    assert manifest.custody_unit == "unit1"
    (route,) = s.routes_to("unit1")
    assert route["waypoints"] == ["A1", "A2", "B2", "C2", "D2"]  # the Path_Planner Route
    assert manifest.manifest_route_command == route["command_id"]  # 14.10
    assert s.graph.current().incidents[incident_id].status is IncidentStatus.IN_PROGRESS  # 14.2


async def test_scripted_llm_path_and_fallback_leave_the_same_state(
    make: Callable[..., Any],
) -> None:
    def script(trigger: Trigger, snapshot: WorldSnapshot) -> list[Any]:
        return [
            scripted_call("assign_manifest", manifest_id="MAN-1", unit_id="unit1"),
            scripted_call("dispatch_unit", unit_id="unit1", destination="D2"),
        ]

    llm = await make(model=ScriptedChatModel(script=script))
    incident_id = await llm.alert("LONG")
    llm_outcome = await llm.cycle(_new_incident(incident_id), mode=AgentMode.LLM)

    fallback = await make()
    fallback_incident = await fallback.alert("LONG")
    await fallback.cycle(_new_incident(fallback_incident))

    assert llm_outcome.llm_requests >= 1
    assert llm.model is not None and llm.model.request_count >= 1
    assert fallback.model is None
    assert [(r.topic, r.payload) for r in llm.published()] == [
        (r.topic, r.payload) for r in fallback.published()
    ]
    assert llm.manifests().model_dump() == fallback.manifests().model_dump()


# --- custody after a failed Unit (14.4, 14.5, 14.7, 14.8) ------------------------------------


async def test_lost_custody_unit_is_handed_over_and_sent_to_dock(make: Callable[..., Any]) -> None:
    s = await make()
    incident_id = await s.alert("LONG")
    await s.cycle(_new_incident(incident_id))
    assert s.only_manifest().custody_unit == "unit1"

    offline = _trigger_of(
        await s.unit_message(StatusOffline(unit_id="unit1", lwt=True)), "STATUS_OFFLINE"
    )
    outcome = await s.cycle(offline)

    assert [r.reason_code for r in outcome.results] == [ReasonCode.APPROVED]
    manifest = s.only_manifest()
    assert manifest.custody_unit == "unit2"
    (log,) = s.manifests().handoffs
    assert (log.from_unit, log.to_unit, log.cause) == ("unit1", "unit2", "STATUS_OFFLINE")  # 14.5
    (route,) = s.routes_to("unit2")
    assert route["waypoints"] == DOCK_ROUTE_FROM_A4  # Path_Planner Route, unit1 excluded
    assert manifest.manifest_route_command == route["command_id"]  # 14.11, then 14.10


async def test_dock_delivery_completes_after_the_custody_unit_reaches_dock(
    make: Callable[..., Any],
) -> None:
    s = await make()
    incident_id = await s.alert("LONG")
    await s.cycle(_new_incident(incident_id))
    offline = _trigger_of(
        await s.unit_message(StatusOffline(unit_id="unit1", lwt=True)), "STATUS_OFFLINE"
    )
    await s.cycle(offline)
    route_id = s.only_manifest().manifest_route_command
    assert route_id is not None

    walked = await s.walk("unit2", tuple(DOCK_ROUTE_FROM_A4[1:]))
    assert walked == []  # NODE_REACHED raises no trigger
    complete = await s.unit_message(
        RouteComplete(
            unit_id="unit2", command_id=route_id, node="D2", seq=s._next("unit2"), ts_ms=1
        )  # type: ignore[arg-type, call-arg]
    )
    outcome = await s.cycle(_trigger_of(complete, "ROUTE_COMPLETE"))

    assert [r.reason_code for r in outcome.results] == [ReasonCode.APPROVED]
    manifest = s.only_manifest()
    assert manifest.delivered and manifest.sla_result == "MET"  # 14.7
    assert s.graph.current().incidents[incident_id].status is IncidentStatus.COMPLETE
    (sector,) = s.published_for("D2")
    assert json.loads(sector.payload)["cmd"] == "COMPLETE"  # wayside COMPLETE to D2


async def test_no_idle_unit_means_no_proposal_and_no_command(make: Callable[..., Any]) -> None:
    s = await make()
    incident_id = await s.alert("LONG")
    await s.unit_message(StatusOffline(unit_id="unit1", lwt=True))
    await s.unit_message(StatusOffline(unit_id="unit2", lwt=True))

    outcome = await s.cycle(_new_incident(incident_id))

    assert outcome.end == "DONE" and outcome.results == ()
    assert s.only_manifest().custody_unit is None
    assert s.published() == []


# --- the policy cannot reach system actions ------------------------------------------------


async def test_gate_rejects_a_system_action_proposed_by_the_policy(
    make: Callable[..., Any],
) -> None:
    s = await make(policy=_SystemActionPolicy())
    incident_id = await s.alert("LONG")

    outcome = await s.cycle(_new_incident(incident_id))

    (result,) = outcome.results
    assert not result.approved
    assert result.reason_code is ReasonCode.INVALID_ACTION
    assert s.published() == []
