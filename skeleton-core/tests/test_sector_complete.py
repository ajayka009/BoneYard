"""SECTOR_COMPLETE trigger and the gated wayside COMPLETE (Requirements 6.7, 18.8, 24.6, 14.7).

A real WorldStateGraph, BasePolicyGate, ActionResolver, CommandPublisher, and
SystemActionScheduler run on a FakeClock, with the InMemoryBroker as the transport. A test
extension plays the part of an app: on its tick it completes an Incident, or raises
`SECTOR_COMPLETE` in the same transaction, or does neither. No LLM, no network, no devices.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, ClassVar

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.resolver import ActionResolver
from core_engine.agent.triggers import is_foreman_trigger
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.operator.incidents import IncidentHandlers
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.system_actions import SystemActionScheduler
from core_engine.world_state.draft import WorldDraft
from core_engine.world_state.graph import AppTick, WorldStateGraph
from core_engine.world_state.models import (
    TERMINAL,
    Incident,
    IncidentStatus,
    WorldSnapshot,
    WorldStateExtension,
    initial_snapshot,
)
from core_engine.world_state.reducer import sector_complete_trigger
from pydantic import BaseModel

INC = "INC-r1-1"
SECTOR_TOPIC = "fleet/sectors/D2/cmd"
SECTOR_FILTER = "fleet/sectors/+/cmd"


class _NoState(BaseModel):
    pass


class _TestApp(WorldStateExtension):
    """Stands in for an app. `mode` decides what its tick does:

    - `complete`: set the Incident to COMPLETE and raise SECTOR_COMPLETE in one transaction;
    - `silent`: set the Incident to COMPLETE and raise nothing (the App 1 pattern);
    - `emit_only`: raise SECTOR_COMPLETE for the Incident, whatever its status.
    """

    key: ClassVar[str] = "test.sector"
    state_model: ClassVar[type[BaseModel]] = _NoState

    def __init__(self, mode: str) -> None:
        self.mode = mode

    def initial(self) -> BaseModel:
        return _NoState()

    def on_tick(self, draft: WorldDraft, now: float) -> None:
        incident = draft.incidents.get(INC)
        if self.mode == "emit_only":
            draft.emit(sector_complete_trigger(INC, "D2", now))
            return
        if incident is None or incident.status in TERMINAL:
            return
        draft.update_incident(INC, status=IncidentStatus.COMPLETE)
        if self.mode == "complete":
            draft.emit(sector_complete_trigger(INC, incident.sector, now))


@dataclass
class _Rig:
    clock: FakeClock
    graph: WorldStateGraph
    broker: InMemoryBroker
    publisher: CommandPublisher
    scheduler: SystemActionScheduler
    app: _TestApp
    handlers: IncidentHandlers

    async def tick(self) -> None:
        self.clock.advance(0.25)
        result = await self.graph.submit(AppTick(_TestApp.key, self.clock.now()))
        assert result.ok, result.error

    def sector_commands(self) -> list[dict[str, Any]]:
        return [json.loads(r.payload) for r in self.broker.published_to(SECTOR_FILTER)]


def _snapshot(status: IncidentStatus) -> WorldSnapshot:
    snap = initial_snapshot([_TestApp("complete")])  # type: ignore[arg-type]
    incident = Incident(
        incident_id=INC, sector="D2", trigger="SHORT", created_at=10.0, status=status
    )
    return snap.model_copy(update={"incidents": {INC: incident}})


@pytest.fixture
async def make() -> AsyncIterator[Callable[..., Any]]:
    rigs: list[_Rig] = []

    async def _make(mode: str, status: IncidentStatus = IncidentStatus.IN_PROGRESS) -> _Rig:
        clock = FakeClock(10.0)
        app = _TestApp(mode)
        reg = builtin_registry()
        broker = InMemoryBroker()
        transport = broker.client()
        await transport.connect("boneyard-core")
        holder: dict[str, CommandPublisher] = {}
        graph = WorldStateGraph(
            clock,
            [app],
            run_id="r1",
            initial=_snapshot(status),
            command_index=lambda: holder["pub"].known_command_ids(),
            tools=reg,
        )
        publisher = CommandPublisher(transport, graph)
        holder["pub"] = publisher
        gate = BasePolicyGate(clock=clock, registry=reg)
        scheduler = SystemActionScheduler(graph, ActionResolver(reg, run_id="r1"), gate, publisher)
        handlers = IncidentHandlers(graph, clock, system_actions=scheduler)
        graph.start()
        scheduler.start()
        rig = _Rig(clock, graph, broker, publisher, scheduler, app, handlers)
        rigs.append(rig)
        return rig

    yield _make
    for rig in rigs:
        await rig.scheduler.aclose()
        await rig.graph.aclose()


async def _settle(rounds: int = 200) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


async def _until(predicate: Callable[[], bool], rounds: int = 5000) -> None:
    for _ in range(rounds):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


async def test_completing_transaction_publishes_one_gated_d2_complete(
    make: Callable[..., Any],
) -> None:
    rig = await make("complete")
    await rig.tick()
    await _until(lambda: len(rig.sector_commands()) == 1)
    await _settle()
    await rig.tick()  # later ticks on a COMPLETE Incident raise nothing
    await _settle()

    commands = rig.sector_commands()
    assert len(commands) == 1
    assert commands[0]["cmd"] == "COMPLETE" and commands[0]["sector"] == "D2"
    assert rig.broker.published_to(SECTOR_FILTER)[0].topic == SECTOR_TOPIC
    assert rig.graph.current().incidents[INC].status is IncidentStatus.COMPLETE
    # The command went through the publisher, so its id is in the command index (6.1, 6.4).
    assert commands[0]["command_id"] in rig.publisher.known_command_ids()


async def test_completion_without_the_trigger_sends_no_sector_command(
    make: Callable[..., Any],
) -> None:
    """The App 1 pattern: an Incident completes through its own tool and raises no trigger, so
    the core sends no sector COMPLETE from this path."""
    rig = await make("silent")
    await rig.tick()
    await _settle()
    assert rig.graph.current().incidents[INC].status is IncidentStatus.COMPLETE
    assert rig.sector_commands() == []


async def test_trigger_for_an_incident_that_is_not_complete_sends_nothing(
    make: Callable[..., Any],
) -> None:
    rig = await make("emit_only", IncidentStatus.IN_PROGRESS)
    await rig.tick()
    await _settle()
    assert rig.graph.current().incidents[INC].status is IncidentStatus.IN_PROGRESS
    assert rig.sector_commands() == []


async def test_cancel_path_sends_one_complete_and_a_stray_trigger_adds_none(
    make: Callable[..., Any],
) -> None:
    rig = await make("silent", IncidentStatus.OPEN)
    outcome = await rig.handlers.cancel(INC, "dock blocked by maintenance", "operator-1")
    assert outcome.accepted
    await _until(lambda: len(rig.sector_commands()) == 1)  # 24.6: the cancel's COMPLETE

    rig.app.mode = "emit_only"  # a stray SECTOR_COMPLETE for the CANCELLED Incident
    await rig.tick()
    await _settle()
    assert rig.graph.current().incidents[INC].status is IncidentStatus.CANCELLED
    assert len(rig.sector_commands()) == 1


async def test_sector_complete_trigger_is_not_a_foreman_trigger() -> None:
    trigger = sector_complete_trigger(INC, "D2", 12.5)
    assert trigger.kind == "SECTOR_COMPLETE"
    assert (trigger.incident_id, trigger.sector, trigger.at) == (INC, "D2", 12.5)
    assert not is_foreman_trigger(trigger)  # it starts no reasoning cycle
