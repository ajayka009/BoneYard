"""Wayside COMPLETE retry in the SystemActionScheduler (task 29.2, Requirements 14.7, 32.1-32.4).

A discarded wayside `COMPLETE` is recorded per Sector. A 0.5 s Clock loop retries it when the
link has just come back or the last attempt was at least 2 s ago. A record is dropped when a retry
publishes, when the Sector gets an Open_Incident, when a reset happens, or 300 s after its first
failure. The Incident is never changed.

A real WorldStateGraph, BasePolicyGate, ActionResolver, CommandPublisher, and SystemActionScheduler
run on a FakeClock over the InMemoryBroker (the embedded broker), so `go_down` and `come_up` model
Broker outages. `reported` drives `is_connected`, which the container wires to the transport. It is
separate from the Broker state only in the test where the link reports up while publishes still
fail. No LLM, no network, no devices.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from contracts.messages import SectorAlert
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ProposedAction, ReasonCode
from core_engine.actions.resolver import ActionResolver
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.mqtt.embedded import EmbeddedTransport
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.system_actions import (
    WAYSIDE_RETRY_CAP_S,
    PendingWaysideComplete,
    SystemActionOutcome,
    SystemActionScheduler,
)
from core_engine.world_state.graph import ApplySectorAlert, Reset, WorldStateGraph
from structlog.testing import capture_logs

SECTOR_FILTER = "fleet/sectors/+/cmd"
START = 100.0


@dataclass
class Rig:
    clock: FakeClock
    graph: WorldStateGraph
    broker: InMemoryBroker
    transport: EmbeddedTransport
    scheduler: SystemActionScheduler
    failures: list[float]
    reported: dict[str, bool]

    async def link_down(self) -> None:
        self.broker.go_down()
        self.reported["up"] = False

    async def link_up(self) -> None:
        self.broker.come_up()
        await self.transport.connect("boneyard-core")
        self.reported["up"] = True

    async def run(self, seconds: float) -> None:
        await self.clock.advance_and_settle(seconds, step=0.5)
        await _settle()

    def completes(self) -> list[dict[str, Any]]:
        """Every wayside COMPLETE that reached the Broker."""
        bodies = [json.loads(r.payload) for r in self.broker.published_to(SECTOR_FILTER)]
        return [b for b in bodies if b.get("cmd") == "COMPLETE"]

    def pending(self) -> dict[str, PendingWaysideComplete]:
        return dict(self.scheduler.pending_wayside_completes)

    async def alert(self, trigger: str = "SHORT") -> None:
        alert = SectorAlert(sector="D2", trigger=trigger, ts_ms=1)  # type: ignore[arg-type]
        result = await self.graph.submit(ApplySectorAlert(alert, self.clock.now()))
        assert result.committed, result.error

    async def fail_complete(self, incident_id: str | None = None) -> SystemActionOutcome:
        """Take the link down and request the wayside COMPLETE, which the publisher discards."""
        await self.link_down()
        outcome = await self.scheduler.request_sector_complete("D2", incident_id=incident_id)
        await _settle()
        return outcome


async def _settle(rounds: int = 50) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    clock = FakeClock(START)
    registry = builtin_registry()
    broker = InMemoryBroker()
    transport = broker.client()
    await transport.connect("boneyard-core")
    failures: list[float] = []
    reported = {"up": True}
    holder: dict[str, Any] = {}

    def on_publish_failed(action: ProposedAction) -> None:
        failures.append(clock.now())
        holder["scheduler"].note_publish_failed(action)

    graph = WorldStateGraph(
        clock,
        (),
        run_id="r1",
        command_index=lambda: holder["publisher"].known_command_ids(),
        tools=registry,
    )
    publisher = CommandPublisher(transport, graph, on_publish_failed=on_publish_failed)
    holder["publisher"] = publisher
    scheduler = SystemActionScheduler(
        graph,
        ActionResolver(registry, run_id="r1"),
        BasePolicyGate(clock=clock, registry=registry),
        publisher,
        clock=clock,
        is_connected=lambda: reported["up"],
    )
    holder["scheduler"] = scheduler
    graph.start()
    scheduler.start()
    r = Rig(clock, graph, broker, transport, scheduler, failures, reported)
    yield r
    await scheduler.aclose()
    await graph.aclose()


# --- recording ------------------------------------------------------------------------------


async def test_discarded_wayside_complete_is_recorded_for_its_sector(rig: Rig) -> None:
    outcome = await rig.fail_complete()

    assert outcome.reason_code is ReasonCode.PUBLISH_FAILED
    assert rig.pending() == {
        "D2": PendingWaysideComplete(
            sector="D2", incident_id=None, created_at=START, last_attempt_at=START, reset_count=0
        )
    }
    assert rig.completes() == []


async def test_other_discarded_actions_are_not_retried(rig: Rig) -> None:
    await rig.link_down()
    outcome = await rig.scheduler.submit("__pad_state__", {"pad": "A1", "state": "CLEAR"})

    assert outcome.reason_code is ReasonCode.PUBLISH_FAILED
    assert rig.pending() == {}


async def test_a_published_complete_records_nothing(rig: Rig) -> None:
    outcome = await rig.scheduler.request_sector_complete("D2")

    assert outcome.published
    assert rig.pending() == {}
    assert len(rig.completes()) == 1


# --- retry timing (32.2) ----------------------------------------------------------------------


async def test_disconnected_link_gets_no_retry(rig: Rig) -> None:
    await rig.fail_complete()
    await rig.run(10.0)

    assert len(rig.failures) == 1  # no attempt was made while disconnected
    assert rig.completes() == []
    assert set(rig.pending()) == {"D2"}


async def test_reconnect_submits_one_complete_within_one_second(rig: Rig) -> None:
    await rig.fail_complete()
    await rig.run(2.0)
    await rig.link_up()
    await rig.run(0.5)  # the next tick after reconnecting is well inside 1 s

    assert [c["cmd"] for c in rig.completes()] == ["COMPLETE"]
    assert rig.completes()[0]["sector"] == "D2"
    assert rig.pending() == {}
    assert len(rig.failures) == 1


async def test_reconnect_inside_the_two_second_window_retries_at_once(rig: Rig) -> None:
    await rig.fail_complete()  # last attempt at START
    await rig.run(0.5)
    await rig.link_up()  # 0.5 s after the last attempt, so the 2 s rule alone would not retry
    await rig.run(0.5)

    assert len(rig.completes()) == 1


async def test_failed_retry_is_attempted_again_two_seconds_later(rig: Rig) -> None:
    await rig.fail_complete()  # first failure at START
    rig.reported["up"] = True  # the link reports up, but the Broker still refuses publishes
    await rig.run(4.0)

    assert rig.failures == pytest.approx([START, START + 2.0, START + 4.0])
    record = rig.pending()["D2"]
    assert record.created_at == START  # the 300 s cap still counts from the first failure
    assert record.last_attempt_at == pytest.approx(START + 4.0)


async def test_successful_retry_removes_the_record_and_logs_published(rig: Rig) -> None:
    await rig.fail_complete()
    await rig.run(2.0)
    with capture_logs() as logs:
        await rig.link_up()
        await rig.run(1.0)

    assert len(rig.completes()) == 1
    assert rig.pending() == {}
    done = [e for e in logs if e.get("event") == "wayside_complete_retry_done"]
    assert [(e["sector"], e["reason"]) for e in done] == [("D2", "published")]


# --- removal conditions (32.3) ----------------------------------------------------------------


async def test_a_new_open_incident_removes_the_record_without_a_retry(rig: Rig) -> None:
    await rig.fail_complete()
    await rig.alert()  # the Sector now has an Open_Incident
    with capture_logs() as logs:
        await rig.run(0.5)

    assert rig.pending() == {}
    done = [e for e in logs if e.get("event") == "wayside_complete_retry_done"]
    assert [e["reason"] for e in done] == ["new_incident"]
    await rig.link_up()
    await rig.run(3.0)
    assert rig.completes() == []


async def test_a_simulation_reset_removes_the_record(rig: Rig) -> None:
    await rig.fail_complete()
    assert (await rig.graph.submit(Reset())).committed
    with capture_logs() as logs:
        await rig.run(0.5)

    assert rig.pending() == {}
    done = [e for e in logs if e.get("event") == "wayside_complete_retry_done"]
    assert [e["reason"] for e in done] == ["reset"]
    await rig.link_up()
    await rig.run(3.0)
    assert rig.completes() == []


async def test_the_record_is_dropped_300_seconds_after_its_first_failure(rig: Rig) -> None:
    await rig.fail_complete()  # created at START; the link stays down
    await rig.run(WAYSIDE_RETRY_CAP_S - 0.5)
    assert set(rig.pending()) == {"D2"}

    with capture_logs() as logs:
        await rig.run(0.5)  # now exactly 300 s after the first failure

    assert rig.pending() == {}
    done = [e for e in logs if e.get("event") == "wayside_complete_retry_done"]
    assert [e["reason"] for e in done] == ["expired"]
    await rig.link_up()
    await rig.run(3.0)
    assert rig.completes() == []


async def test_a_retry_that_is_never_published_stops_at_the_cap(rig: Rig) -> None:
    """A permanent refusal (for example a serialization failure, which the publisher reports
    through the same hook) keeps retrying, but only until the cap."""
    await rig.fail_complete()  # created at START
    rig.reported["up"] = True
    attempts: list[float] = []

    async def refused(
        sector: str, *, incident_id: str | None = None, session: str | None = None
    ) -> SystemActionOutcome:
        attempts.append(rig.clock.now())
        return SystemActionOutcome("__sector_complete__", ReasonCode.GATE_ERROR, "refused")

    rig.scheduler.request_sector_complete = refused  # type: ignore[method-assign]
    await rig.run(WAYSIDE_RETRY_CAP_S)

    assert rig.pending() == {}
    assert attempts[0] == pytest.approx(START + 2.0)
    assert all(b - a == pytest.approx(2.0) for a, b in pairwise(attempts))
    assert attempts[-1] < START + WAYSIDE_RETRY_CAP_S


# --- one record per Sector ----------------------------------------------------------------------


async def test_repeated_failures_for_one_sector_keep_one_record(rig: Rig) -> None:
    await rig.fail_complete(incident_id=None)  # START
    await rig.run(1.0)  # still disconnected
    await rig.scheduler.request_sector_complete("D2", incident_id="INC-r1-7")  # a newer failure
    await _settle()

    assert len(rig.pending()) == 1
    record = rig.pending()["D2"]
    assert (record.incident_id, record.created_at, record.last_attempt_at) == (
        "INC-r1-7",
        START + 1.0,
        START + 1.0,
    )
