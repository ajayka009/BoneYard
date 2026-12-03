"""Unit tests for the Embedded_Broker (task 26.2, Requirements 27.4 and 27.5).

No test opens a network connection. Delivery in `EmbeddedBroker` is synchronous, so a test
checks absence with `pending_count() == 0` right after a publish, without sleeping.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from structlog.testing import capture_logs

from boneyard_testkit.broker import InMemoryBroker
from contracts.codec import MessageCodec
from contracts.messages import StatusOffline
from core_engine.mqtt.embedded import EmbeddedBroker, EmbeddedTransport
from core_engine.mqtt.transport import LastWill, ReceivedMessage

CODEC = MessageCodec()
CORE_ID = "boneyard-core"
WILL_TOPIC = "fleet/units/unit1/event"
COMMAND_TOPICS = ["fleet/units/unit1/cmd", "fleet/sectors/D2/cmd"]


def _will(client_topic: str = WILL_TOPIC) -> LastWill:
    payload = CODEC.serialize(client_topic, StatusOffline(unit_id="unit1", lwt=True))
    assert isinstance(payload, bytes)
    return LastWill(client_topic, payload, qos=1)


async def _connect(
    broker: EmbeddedBroker, client_id: str, will: LastWill | None = None
) -> EmbeddedTransport:
    transport = broker.client()
    await transport.connect(client_id, will)
    return transport


async def _next(it: AsyncIterator[ReceivedMessage]) -> ReceivedMessage:
    return await asyncio.wait_for(anext(it), 1.0)


async def test_plus_wildcard_matches_exactly_one_level() -> None:
    broker = EmbeddedBroker()
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/units/+/telemetry")
    device = await _connect(broker, "sim-unit1")

    await device.publish("fleet/units/unit1/telemetry", b"one", 1)
    await device.publish("fleet/units/unit2/telemetry", b"two", 1)
    await device.publish("fleet/units/unit1/event", b"not-matched", 1)
    await device.publish("fleet/units/unit1/extra/telemetry", b"too-deep", 1)

    assert watcher.pending_count() == 2
    it = watcher.messages()
    assert (await _next(it)).topic == "fleet/units/unit1/telemetry"
    assert (await _next(it)).topic == "fleet/units/unit2/telemetry"


async def test_hash_wildcard_matches_all_remaining_levels_and_parent() -> None:
    broker = EmbeddedBroker()
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/#")
    device = await _connect(broker, "sim-unit1")

    await device.publish("fleet/units/unit1/event", b"a", 1)
    await device.publish("fleet/sectors/D2/alert", b"b", 1)
    await device.publish("fleet", b"c", 1)
    await device.publish("other/topic", b"d", 1)

    assert watcher.pending_count() == 3


@pytest.mark.parametrize(
    ("publish_qos", "subscribe_qos", "delivered_qos"),
    [(2, 0, 0), (0, 1, 0), (1, 2, 1), (2, 1, 1), (2, 2, 2)],
)
async def test_delivered_qos_is_the_minimum_of_publish_and_subscription(
    publish_qos: int, subscribe_qos: int, delivered_qos: int
) -> None:
    broker = EmbeddedBroker()
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/units/+/telemetry", subscribe_qos)
    device = await _connect(broker, "sim-unit1")

    await device.publish("fleet/units/unit1/telemetry", b"x", publish_qos)

    msg = await _next(watcher.messages())
    assert msg.qos == delivered_qos


async def test_last_will_is_delivered_on_abort() -> None:
    broker = EmbeddedBroker()
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/units/+/event")
    will = _will()
    device = await _connect(broker, "sim-unit1", will)

    await device.abort()

    assert not device.is_connected
    assert watcher.pending_count() == 1
    msg = await _next(watcher.messages())
    assert msg.topic == WILL_TOPIC
    assert msg.payload == will.payload


async def test_disconnect_discards_the_last_will() -> None:
    broker = EmbeddedBroker()
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/units/+/event")
    device = await _connect(broker, "sim-unit1", _will())

    await device.disconnect()

    assert not device.is_connected
    assert watcher.pending_count() == 0


async def test_session_takeover_publishes_the_old_will() -> None:
    broker = EmbeddedBroker()
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/units/+/event")
    old_will = _will()
    old = await _connect(broker, "sim-unit1", old_will)

    new = await _connect(broker, "sim-unit1")

    assert not old.is_connected
    assert new.is_connected
    assert broker.connected_client_ids() == {"watcher", "sim-unit1"}
    assert watcher.pending_count() == 1
    msg = await _next(watcher.messages())
    assert msg.topic == WILL_TOPIC
    assert msg.payload == old_will.payload


@pytest.mark.parametrize("topic", COMMAND_TOPICS)
async def test_command_publish_from_another_client_is_refused_and_logged(topic: str) -> None:
    broker = EmbeddedBroker(cmd_publisher_client_id=CORE_ID)
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/units/+/cmd")
    await watcher.subscribe("fleet/sectors/+/cmd")
    intruder = await _connect(broker, "sim-unit1")

    with capture_logs() as logs:
        await intruder.publish(topic, b"forged", 1)

    assert watcher.pending_count() == 0
    refused = [entry for entry in logs if entry.get("event") == "embedded_broker_cmd_refused"]
    assert refused, "the refused publish must be logged"
    assert refused[-1]["client_id"] == "sim-unit1"
    assert refused[-1]["topic"] == topic


@pytest.mark.parametrize("topic", COMMAND_TOPICS)
async def test_command_publish_from_the_command_publisher_is_delivered(topic: str) -> None:
    broker = EmbeddedBroker(cmd_publisher_client_id=CORE_ID)
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/units/+/cmd")
    await watcher.subscribe("fleet/sectors/+/cmd")
    core = await _connect(broker, CORE_ID)

    await core.publish(topic, b"approved", 1)

    assert watcher.pending_count() == 1
    msg = await _next(watcher.messages())
    assert msg.topic == topic
    assert msg.payload == b"approved"


async def test_telemetry_from_any_client_is_delivered_with_the_acl_on() -> None:
    broker = EmbeddedBroker(cmd_publisher_client_id=CORE_ID)
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/units/+/telemetry")
    device = await _connect(broker, "sim-unit1")

    await device.publish("fleet/units/unit1/telemetry", b"t", 0)

    assert watcher.pending_count() == 1
    assert (await _next(watcher.messages())).topic == "fleet/units/unit1/telemetry"


async def test_record_false_keeps_published_empty() -> None:
    broker = EmbeddedBroker()
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/#")
    device = await _connect(broker, "sim-unit1")

    await device.publish("fleet/units/unit1/telemetry", b"t", 1)

    assert watcher.pending_count() == 1
    assert broker.published == []


async def test_in_memory_broker_records_publishes_and_has_no_acl() -> None:
    broker = InMemoryBroker()
    assert isinstance(broker, EmbeddedBroker)
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/units/+/cmd")
    intruder = await _connect(broker, "sim-unit1")

    await intruder.publish("fleet/units/unit1/cmd", b"not-refused", 1)

    assert watcher.pending_count() == 1
    assert len(broker.published) == 1
    record = broker.published[0]
    assert record.topic == "fleet/units/unit1/cmd"
    assert record.client_id == "sim-unit1"
    assert record.payload == b"not-refused"


async def test_pending_count_counts_messages_not_yet_read() -> None:
    broker = EmbeddedBroker()
    watcher = await _connect(broker, "watcher")
    await watcher.subscribe("fleet/#")
    device = await _connect(broker, "sim-unit1")
    for topic in ("fleet/units/unit1/telemetry", "fleet/units/unit2/telemetry", "fleet/sectors/D2/alert"):
        await device.publish(topic, b"m", 1)
    assert watcher.pending_count() == 3

    it = watcher.messages()
    await _next(it)
    assert watcher.pending_count() == 2
    await _next(it)
    await _next(it)
    assert watcher.pending_count() == 0
