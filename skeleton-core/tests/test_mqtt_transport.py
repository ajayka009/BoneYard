"""Unit tests for MqttTransport, InMemoryBroker, ReconnectingTransport, and MqttIngress (task 4.3).

No test opens a network connection: the broker is `InMemoryBroker`, and the aiomqtt adapter is
exercised with a recording client factory.
"""

from __future__ import annotations

import asyncio

import pytest
from structlog.testing import capture_logs

from boneyard_testkit.broker import InMemoryBroker, topic_matches
from boneyard_testkit.fake_clock import FakeClock
from contracts.codec import MessageCodec
from contracts.messages import StatusOffline, Telemetry
from core_engine.mqtt.transport import (
    AiomqttTransport,
    BrokerUnavailable,
    LastWill,
    MqttTransport,
    ReconnectingTransport,
    SubscribeOnlyTransport,
    validate_keepalive,
)
from core_engine.world_state.ingress import MqttIngress

CODEC = MessageCodec()
WILL_TOPIC = "fleet/units/unit1/event"


def _will() -> LastWill:
    payload = CODEC.serialize(WILL_TOPIC, StatusOffline(unit_id="unit1", lwt=True))
    assert isinstance(payload, bytes)
    return LastWill(WILL_TOPIC, payload, qos=1)


def _telemetry(seq: int = 1) -> bytes:
    msg = Telemetry(
        unit_id="unit1", seq=seq, ts_ms=1000, node="A1", edge_id="", status="IDLE",
        battery_pct=90, flight_level_ft=None,
    )
    out = CODEC.serialize("fleet/units/unit1/telemetry", msg)
    assert isinstance(out, bytes)
    return out


async def _next(transport: MqttTransport, timeout: float = 1.0):
    it = transport.messages()
    return await asyncio.wait_for(anext(it), timeout)


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


# --- topic matching and keepalive ---------------------------------------------------


@pytest.mark.parametrize(
    ("flt", "topic", "expected"),
    [
        ("fleet/units/+/event", "fleet/units/unit1/event", True),
        ("fleet/units/+/event", "fleet/units/unit1/telemetry", False),
        ("fleet/#", "fleet/units/unit1/cmd", True),
        ("fleet/#", "fleet", True),
        ("fleet/units/+", "fleet/units/unit1/event", False),
        ("#", "$SYS/broker", False),
        ("fleet/sectors/D2/alert", "fleet/sectors/D2/alert", True),
    ],
)
def test_topic_matches(flt: str, topic: str, expected: bool) -> None:
    assert topic_matches(flt, topic) is expected


@pytest.mark.parametrize("bad", [0, 6, 60, 2.5, True, "5"])
def test_keepalive_above_5_s_is_rejected(bad: object) -> None:
    with pytest.raises(ValueError):
        validate_keepalive(bad)  # type: ignore[arg-type]


async def test_in_memory_connect_rejects_long_keepalive() -> None:
    with pytest.raises(ValueError):
        await InMemoryBroker().client().connect("unit1", keepalive=60)


# --- InMemoryBroker semantics ---------------------------------------------------------


async def test_publish_delivers_to_matching_subscribers_with_min_qos() -> None:
    broker = InMemoryBroker()
    sub, other, pub = broker.client(), broker.client(), broker.client()
    await sub.connect("core")
    await other.connect("other")
    await pub.connect("unit1")
    await sub.subscribe("fleet/units/+/telemetry", qos=0)
    await sub.subscribe("fleet/#", qos=1)  # overlapping filter: delivered once, highest QoS
    await other.subscribe("fleet/sectors/+/alert")

    await pub.publish("fleet/units/unit1/telemetry", b"x", qos=1)

    msg = await _next(sub)
    assert (msg.topic, msg.payload, msg.qos) == ("fleet/units/unit1/telemetry", b"x", 1)
    assert sub._queue.empty()  # noqa: SLF001
    assert other._queue.empty()  # noqa: SLF001
    assert len(broker.published_to("fleet/units/+/telemetry")) == 1


async def test_abort_delivers_last_will_immediately_and_disconnect_does_not() -> None:
    broker = InMemoryBroker()
    core = broker.client()
    await core.connect("core")
    await core.subscribe("fleet/units/+/event")

    unit = broker.client()
    await unit.connect("unit1", will=_will())
    await unit.abort()
    msg = await _next(core)
    assert msg.topic == WILL_TOPIC and msg.qos == 1
    parsed = CODEC.parse(msg.topic, msg.payload)
    assert isinstance(parsed, StatusOffline) and parsed.lwt is True
    assert not unit.is_connected
    await unit.wait_disconnected()

    clean = broker.client()
    await clean.connect("unit1", will=_will())
    await clean.disconnect()
    await _settle()
    assert core._queue.empty()  # noqa: SLF001
    assert [r.is_will for r in broker.published] == [True]


async def test_session_takeover_sends_old_will() -> None:
    broker = InMemoryBroker()
    core = broker.client()
    await core.connect("core")
    await core.subscribe("fleet/units/unit1/event")
    old = broker.client()
    await old.connect("unit1", will=_will())
    new = broker.client()
    await new.connect("unit1", will=_will())
    assert not old.is_connected and new.is_connected
    assert (await _next(core)).topic == WILL_TOPIC


async def test_offline_subscriber_gets_nothing_and_publish_while_down_raises() -> None:
    broker = InMemoryBroker()
    pub = broker.client()
    await pub.connect("unit1")
    broker.go_down()
    assert not pub.is_connected
    with pytest.raises(BrokerUnavailable):
        await pub.publish("fleet/units/unit1/telemetry", b"x")
    with pytest.raises(BrokerUnavailable):
        await broker.client().connect("unit2")
    # A Broker outage sends no Wills.
    assert broker.published == []


async def test_messages_stream_ends_on_disconnect() -> None:
    broker = InMemoryBroker()
    t = broker.client()
    await t.connect("core")
    got: list[str] = []

    async def consume() -> None:
        async for m in t.messages():
            got.append(m.topic)

    task = asyncio.create_task(consume())
    await t.subscribe("a/#")
    await t.publish("a/b", b"1")
    await _settle()
    await t.disconnect()
    await asyncio.wait_for(task, 1)
    assert got == ["a/b"]


# --- SubscribeOnlyTransport -----------------------------------------------------------


async def test_subscribe_only_view_has_no_publish() -> None:
    broker = InMemoryBroker()
    inner = broker.client()
    await inner.connect("core")
    view = SubscribeOnlyTransport(inner)
    for name in ("publish", "connect", "disconnect", "abort"):
        assert not hasattr(view, name)
    await view.subscribe("x/#")
    assert inner.subscriptions == {"x/#": 1}
    assert view.is_connected


# --- ReconnectingTransport -----------------------------------------------------------


async def test_reconnect_with_backoff_and_resubscribe() -> None:
    broker = InMemoryBroker()
    clock = FakeClock()
    core = ReconnectingTransport(broker.client, clock=clock)
    await core.connect("boneyard-core")
    await core.subscribe("fleet/units/+/telemetry", qos=0)

    broker.go_down()
    await _settle()
    assert not core.is_connected
    with pytest.raises(BrokerUnavailable):  # nothing queued while down (6.6)
        await core.publish("fleet/units/unit1/cmd", b"x")

    # Failed attempts back off 0.5, 1, 2, 4, 5, 5 s.
    await clock.advance_and_settle(17.5, step=0.25)
    # (the 7th delay has already started when the 6th elapses at t = 17.5 s)
    assert core.reconnect_delays[:6] == [0.5, 1.0, 2.0, 4.0, 5.0, 5.0]
    assert set(core.reconnect_delays[6:]) <= {5.0}
    assert not core.is_connected

    broker.come_up()
    await clock.advance_and_settle(5.0, step=0.25)
    assert core.is_connected

    unit = broker.client()
    await unit.connect("unit1")
    await unit.publish("fleet/units/unit1/telemetry", b"after", qos=0)
    msg = await _next(core)
    assert msg.payload == b"after"
    assert "boneyard-core" in broker.connected_client_ids()
    await core.disconnect()


async def test_reconnecting_initial_connect_retries_until_broker_up() -> None:
    broker = InMemoryBroker()
    broker.go_down()
    clock = FakeClock()
    core = ReconnectingTransport(broker.client, clock=clock)
    task = asyncio.create_task(core.connect("boneyard-core"))
    await clock.advance_and_settle(1.5, step=0.25)
    assert not task.done()
    broker.come_up()
    await clock.advance_and_settle(2.0, step=0.25)
    await asyncio.wait_for(task, 1)
    assert core.is_connected
    assert core.reconnect_delays[:2] == [0.5, 1.0]
    await core.disconnect()


# --- AiomqttTransport (no network: recording client factory) ------------------------


class _FakeAioClient:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.published: list[tuple] = []
        loop = asyncio.get_running_loop()
        self._disconnected: asyncio.Future[None] = loop.create_future()
        self.sock_closed = False
        self.graceful = False

        class _Paho:
            def _sock_close(inner) -> None:  # noqa: N805
                self.sock_closed = True

        self._client = _Paho()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object) -> None:
        if not self._disconnected.done():
            self.graceful = True
            self._disconnected.set_result(None)

    async def publish(self, topic, payload, qos, retain):
        self.published.append((topic, payload, qos, retain))


async def test_aiomqtt_adapter_maps_will_keepalive_and_clean_session() -> None:
    made: list[_FakeAioClient] = []

    def factory(**kw: object) -> _FakeAioClient:
        made.append(_FakeAioClient(**kw))
        return made[-1]

    t = AiomqttTransport("broker.local", 1884, username="core", client_factory=factory)
    with pytest.raises(BrokerUnavailable):
        await t.publish("a", b"x")
    await t.connect("boneyard-core", will=_will(), keepalive=5)
    kw = made[0].kwargs
    assert kw["identifier"] == "boneyard-core" and kw["keepalive"] == 5
    assert kw["clean_session"] is True and kw["hostname"] == "broker.local"
    will = kw["will"]
    assert will.topic == WILL_TOPIC and will.qos == 1  # type: ignore[attr-defined]
    await t.publish("fleet/units/unit1/cmd", b"p", qos=1)
    assert made[0].published == [("fleet/units/unit1/cmd", b"p", 1, False)]

    # abort closes the socket without the graceful DISCONNECT path.
    await t.abort()
    assert made[0].sock_closed and not made[0].graceful
    assert not t.is_connected
    with pytest.raises(BrokerUnavailable):
        await t.publish("a", b"x")


async def test_aiomqtt_adapter_rejects_long_keepalive() -> None:
    t = AiomqttTransport(client_factory=lambda **kw: pytest.fail("must not construct"))
    with pytest.raises(ValueError):
        await t.connect("x", keepalive=60)


# --- MqttIngress -----------------------------------------------------------------


async def test_ingress_forwards_valid_and_logs_and_discards_invalid() -> None:
    broker = InMemoryBroker()
    core = broker.client()
    await core.connect("boneyard-core")
    clock = FakeClock(start=42.0)
    received: list[tuple[object, float]] = []

    async def sink(msg, at: float) -> None:
        received.append((msg, at))

    ingress = MqttIngress(SubscribeOnlyTransport(core), CODEC, sink, clock)
    task = asyncio.create_task(ingress.run())
    await _settle()
    assert set(core.subscriptions) == {
        "fleet/units/+/telemetry", "fleet/units/+/event", "fleet/sectors/+/alert",
    }

    unit = broker.client()
    await unit.connect("unit1")
    with capture_logs() as logs:
        await unit.publish("fleet/units/unit1/telemetry", b"{not json", qos=0)
        await unit.publish("fleet/units/unit9/telemetry", _telemetry(), qos=0)
        await unit.publish("fleet/units/unit1/telemetry", b"x" * 5000, qos=0)
        await unit.publish("fleet/units/unit1/telemetry", _telemetry(7), qos=0)
        await _settle()

    assert len(received) == 1
    msg, at = received[0]
    assert isinstance(msg, Telemetry) and msg.seq == 7 and at == 42.0
    errors = [e for e in logs if e["event"] == "codec_error"]
    assert len(errors) == 3
    assert {e["topic"] for e in errors} == {
        "fleet/units/unit1/telemetry", "fleet/units/unit9/telemetry",
    }
    assert all(e["error"] for e in errors)
    assert (ingress.accepted, ingress.discarded) == (1, 3)

    await core.disconnect()
    await asyncio.wait_for(task, 1)


async def test_ingress_survives_sink_errors() -> None:
    calls: list[int] = []

    def sink(msg, at: float) -> None:
        calls.append(msg.seq)
        if msg.seq == 1:
            raise RuntimeError("boom")

    ingress = MqttIngress(
        SubscribeOnlyTransport(InMemoryBroker().client()), CODEC, sink, FakeClock()
    )
    with capture_logs() as logs:
        await ingress.handle("fleet/units/unit1/telemetry", _telemetry(1))
        await ingress.handle("fleet/units/unit1/telemetry", _telemetry(2))
    assert calls == [1, 2]
    assert any(e["event"] == "ingress_sink_error" for e in logs)
