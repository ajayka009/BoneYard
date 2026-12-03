"""App 1 `complete_dock_delivery` with the Broker down (task 29.2, Requirements 14.7 and 32).

The delivery really happened (the Custody_Unit reached D2 and published its ROUTE_COMPLETE), so an
approved `complete_dock_delivery` keeps its Incident `COMPLETE` even when the wayside COMPLETE
cannot be published. The publish is refused with `PUBLISH_FAILED`, and the Command_Publisher's
failure hook hands the COMPLETE to the SystemActionScheduler for retry.

The flow runs through the real PTC_Gate, the real Command_Publisher on the embedded broker, and the
real SystemActionScheduler, so the Manifest_Route_Command and NOT_AT_DOCK rules are checked, not
bypassed.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import RouteComplete, SectorAlert
from core_engine.actions.models import (
    ProposedAction,
    ReasonCode,
    SectorCommand,
    ToolCall,
    ValidationResult,
)
from core_engine.actions.resolver import ActionResolver
from core_engine.plugin import build_tool_registry
from core_engine.publishing.command_publisher import CommandPublisher, PublishOutcome
from core_engine.settings import BoneyardSettings
from core_engine.system_actions import SystemActionScheduler
from core_engine.world_state.graph import (
    ApplyApprovedAction,
    ApplySectorAlert,
    ApplyUnitMessage,
    WorldStateGraph,
)
from core_engine.world_state.models import IncidentStatus
from yard_dispatcher.plugin import YardDispatcherPlugin
from yard_dispatcher.state import MANIFESTS_KEY, ManifestsState
from yard_dispatcher.tools import ASSIGN_MANIFEST, COMPLETE_DOCK_DELIVERY

RUN_ID = "r1"


def _wayside_records(env: Env) -> list[Any]:
    """Every message that reached a wayside command topic. The test only reads the broker; it
    never names a command topic as one literal, which the Boundary_Check forbids in app code."""
    return [
        r
        for r in env.broker.published
        if r.topic.startswith("fleet/sectors/") and r.topic.endswith("/cmd")
    ]


def _settings() -> BoneyardSettings:
    return BoneyardSettings.load({"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"})


@dataclass
class Env:
    clock: FakeClock
    graph: WorldStateGraph
    broker: InMemoryBroker
    transport: Any
    gate: Any
    resolver: ActionResolver
    publisher: CommandPublisher
    scheduler: SystemActionScheduler
    failed: list[ProposedAction]

    async def run(
        self, tool: str, args: dict[str, Any], *, incident_id: str | None = None
    ) -> tuple[ProposedAction, ValidationResult, PublishOutcome]:
        """One Tool_Call through the Foreman's path: resolve, gate and apply, then publish."""
        action = self.resolver.resolve(
            ToolCall(call_id=f"call-{tool}", tool=tool, args=args),
            self.graph.current(),
            incident_id=incident_id,
        )
        assert isinstance(action, ProposedAction), action
        result = await self.graph.submit(ApplyApprovedAction(action, self.gate))
        assert result.validation is not None and result.validation.approved, result.validation
        outcome = await self.publisher.publish(action, result.validation)
        return action, result.validation, outcome


async def _settle(rounds: int = 50) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    settings = _settings()
    plugin = YardDispatcherPlugin(settings)
    clock = FakeClock(10.0)
    registry = build_tool_registry(plugin)
    gate = plugin.create_gate(settings, clock, registry)
    broker = InMemoryBroker()
    transport = broker.client()
    await transport.connect("boneyard-core")
    holder: dict[str, Any] = {}
    failed: list[ProposedAction] = []

    def on_publish_failed(action: ProposedAction) -> None:
        failed.append(action)
        holder["scheduler"].note_publish_failed(action)

    graph = WorldStateGraph(
        clock,
        plugin.world_state_extensions(),
        run_id=RUN_ID,
        tools=registry,
        event_handlers=plugin.event_handlers(),
        command_index=lambda: holder["publisher"].known_command_ids(),
    )
    publisher = CommandPublisher(transport, graph, on_publish_failed=on_publish_failed)
    holder["publisher"] = publisher
    # One resolver for the run, as the container does, so command ids stay unique (6.4).
    resolver = ActionResolver(registry, run_id=RUN_ID)
    scheduler = SystemActionScheduler(
        graph,
        resolver,
        gate,
        publisher,
        clock=clock,
        is_connected=lambda: transport.is_connected,
    )
    holder["scheduler"] = scheduler
    graph.start()
    env = Env(clock, graph, broker, transport, gate, resolver, publisher, scheduler, failed)
    yield env
    await scheduler.aclose()
    await graph.aclose()


async def _deliver_to_dock(env: Env) -> str:
    """Raise a HEAVY alert, give the Manifest to unit1, and dispatch unit1 to D2. The ROUTE is
    published while the Broker is up, and unit1 then reports ROUTE_COMPLETE at D2 for that
    command, which is the only state in which the PTC_Gate lets the delivery through (14.8).
    Returns the Incident id."""
    alert = SectorAlert(sector="D2", trigger="LONG", ts_ms=1)  # type: ignore[arg-type]
    await env.graph.submit(ApplySectorAlert(alert, env.clock.now()))
    (incident_id,) = env.graph.current().incidents.keys()
    assign_args = {"manifest_id": "MAN-1", "unit_id": "unit1"}
    await env.run(ASSIGN_MANIFEST, assign_args, incident_id=incident_id)
    route, _, dispatched = await env.run(
        "dispatch_unit", {"unit_id": "unit1", "destination": "D2"}, incident_id=incident_id
    )
    assert dispatched.published
    command_id = route.command_ids[0]
    done = RouteComplete(
        unit_id="unit1",  # type: ignore[arg-type]
        seq=1,
        ts_ms=1,
        command_id=command_id,
        node="D2",  # type: ignore[arg-type]
    )
    await env.graph.submit(ApplyUnitMessage(done, env.clock.now()))
    env.clock.advance(30.0)
    return incident_id


def _sector_commands(actions: list[ProposedAction]) -> list[SectorCommand]:
    return [c for a in actions for c in a.commands if isinstance(c, SectorCommand)]


async def test_refused_wayside_complete_keeps_the_delivery_complete(env: Env) -> None:
    incident_id = await _deliver_to_dock(env)
    env.broker.go_down()

    _, _, outcome = await env.run(
        COMPLETE_DOCK_DELIVERY, {"zone_id": "D2"}, incident_id=incident_id
    )

    assert outcome.reason_code is ReasonCode.PUBLISH_FAILED
    snapshot = env.graph.current()
    assert snapshot.incidents[incident_id].status is IncidentStatus.COMPLETE
    manifests = snapshot.ext[MANIFESTS_KEY]
    assert isinstance(manifests, ManifestsState)
    manifest = manifests.manifests["MAN-1"]
    assert manifest.delivered and manifest.sla_result == "MET"
    assert _wayside_records(env) == []  # nothing reached the wayside


async def test_publish_failure_hook_receives_the_wayside_complete(env: Env) -> None:
    incident_id = await _deliver_to_dock(env)
    env.broker.go_down()

    await env.run(COMPLETE_DOCK_DELIVERY, {"zone_id": "D2"}, incident_id=incident_id)

    assert len(env.failed) == 1
    assert _sector_commands(env.failed) == [SectorCommand(cmd="COMPLETE", sector="D2")]
    assert env.failed[0].incident_id == incident_id


async def test_failed_complete_is_recorded_for_the_retry(env: Env) -> None:
    incident_id = await _deliver_to_dock(env)
    env.broker.go_down()
    await env.run(COMPLETE_DOCK_DELIVERY, {"zone_id": "D2"}, incident_id=incident_id)
    await _settle()

    record = env.scheduler.pending_wayside_completes["D2"]
    assert record.incident_id == incident_id
    assert record.created_at == pytest.approx(env.clock.now())


async def test_the_wayside_complete_arrives_once_the_broker_is_back(env: Env) -> None:
    incident_id = await _deliver_to_dock(env)
    env.broker.go_down()
    await env.run(COMPLETE_DOCK_DELIVERY, {"zone_id": "D2"}, incident_id=incident_id)
    await _settle()
    env.scheduler.start()  # the retry loop runs on the same FakeClock as the Core_Engine
    await env.clock.advance_and_settle(2.0, step=0.5)  # the link stays down for these seconds
    await _settle()

    env.broker.come_up()
    await env.transport.connect("boneyard-core")
    await env.clock.advance_and_settle(1.0, step=0.5)
    await _settle()

    bodies = [json.loads(r.payload) for r in _wayside_records(env)]
    completes = [body for body in bodies if body.get("cmd") == "COMPLETE"]
    assert len(completes) == 1
    assert completes[0]["sector"] == "D2"
    assert env.scheduler.pending_wayside_completes == {}
    assert env.graph.current().incidents[incident_id].status is IncidentStatus.COMPLETE
