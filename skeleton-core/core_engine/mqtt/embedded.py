"""EmbeddedBroker: the in-process MQTT broker used when `BONEYARD_BROKER_MODE=embedded`.

Requirement 27 (SIM demos without Mosquitto). The code was moved here from
`boneyard_testkit.broker` (task 26.1). `boneyard_testkit.broker` keeps `InMemoryBroker` as a
recording subclass so existing tests are unchanged. The broker opens no network listener.

Semantics:

- Topic filters with `+` (one level) and `#` (trailing, any levels) as in MQTT 3.1.1.
- Delivery QoS is the lower of the publish QoS and the subscription QoS. Each client receives
  a matching message once, even when several of its filters match (highest QoS wins).
- Clean sessions only: a message published while a client is disconnected is not kept for it,
  and nothing is retained.
- `abort()` (a connection closed without DISCONNECT) publishes the client's Last Will at once.
  `disconnect()` closes cleanly and discards the Will. A new connection with a client id that is
  already connected takes the session over; the old connection is dropped and its Will sent.
- `go_down()` / `come_up()` simulate a Broker outage: every client is dropped (no Wills, since
  the Broker itself is gone), and `connect` raises `BrokerUnavailable` until `come_up()`.
- Command ACL (Requirement 27.5): when `cmd_publisher_client_id` is set, a publish to
  `fleet/units/+/cmd` or `fleet/sectors/+/cmd` from any other client (including a Last Will
  on such a topic) is dropped, delivered to no subscriber, and logged as
  `embedded_broker_cmd_refused`. Only the Command_Publisher's client may write command topics.
- `published` records every accepted publish (including Wills) when `record=True`. It stays
  empty otherwise, so a long demo does not grow memory. Refused publishes are not recorded.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass

import structlog

from core_engine.mqtt.transport import (
    MAX_KEEPALIVE_S,
    BrokerUnavailable,
    LastWill,
    QoS,
    ReceivedMessage,
    validate_keepalive,
)

__all__ = ["EmbeddedBroker", "EmbeddedTransport", "PublishedRecord", "topic_matches"]

_log = structlog.get_logger(__name__)

_CMD_TOPIC_FILTERS: tuple[str, ...] = ("fleet/units/+/cmd", "fleet/sectors/+/cmd")


@dataclass(frozen=True)
class PublishedRecord:
    topic: str
    payload: bytes
    qos: QoS
    client_id: str
    is_will: bool = False


def _validate_filter(topic_filter: str) -> None:
    if not topic_filter:
        raise ValueError("topic filter must not be empty")
    levels = topic_filter.split("/")
    for i, level in enumerate(levels):
        if "#" in level and (level != "#" or i != len(levels) - 1):
            raise ValueError(f"'#' must be the whole last level: {topic_filter!r}")
        if "+" in level and level != "+":
            raise ValueError(f"'+' must be a whole level: {topic_filter!r}")


def _validate_topic(topic: str) -> None:
    if not topic or "+" in topic or "#" in topic:
        raise ValueError(f"invalid publish topic {topic!r}")


def topic_matches(topic_filter: str, topic: str) -> bool:
    """MQTT 3.1.1 topic-filter matching (`+` one level, trailing `#` any remaining levels)."""
    f_levels = topic_filter.split("/")
    t_levels = topic.split("/")
    for i, f in enumerate(f_levels):
        if f == "#":
            # '#' also matches the parent level ("a/#" matches "a"); '$' topics need explicit match
            return not (i == 0 and topic.startswith("$"))
        if i >= len(t_levels):
            return False
        if f == "+":
            if i == 0 and t_levels[0].startswith("$"):
                return False
            continue
        if f != t_levels[i]:
            return False
    return len(f_levels) == len(t_levels)


def _is_command_topic(topic: str) -> bool:
    return any(topic_matches(f, topic) for f in _CMD_TOPIC_FILTERS)


class EmbeddedBroker:
    def __init__(
        self, *, cmd_publisher_client_id: str | None = None, record: bool = False
    ) -> None:
        if cmd_publisher_client_id == "":
            raise ValueError("cmd_publisher_client_id must not be empty")
        self._cmd_publisher_client_id = cmd_publisher_client_id
        self._record = record
        self._sessions: dict[str, EmbeddedTransport] = {}
        self._up = True
        self.published: list[PublishedRecord] = []

    @property
    def is_up(self) -> bool:
        return self._up

    def client(self) -> EmbeddedTransport:
        """A new, unconnected transport bound to this broker."""
        return EmbeddedTransport(self)

    def connected_client_ids(self) -> frozenset[str]:
        return frozenset(self._sessions)

    def published_to(self, topic_filter: str) -> list[PublishedRecord]:
        return [r for r in self.published if topic_matches(topic_filter, r.topic)]

    def go_down(self) -> None:
        """Simulate a Broker outage: drop every client without sending Wills."""
        self._up = False
        for transport in list(self._sessions.values()):
            transport._drop()  # noqa: SLF001
        self._sessions.clear()

    def come_up(self) -> None:
        self._up = True

    # --- called by EmbeddedTransport ----------------------------------------

    def _register(self, transport: EmbeddedTransport) -> None:
        if not self._up:
            raise BrokerUnavailable("in-memory broker is down")
        old = self._sessions.get(transport.client_id)
        if old is not None and old is not transport:
            # Session takeover: the old connection is dropped and its Will published.
            self._drop_with_will(old)
        self._sessions[transport.client_id] = transport

    def _unregister(self, transport: EmbeddedTransport) -> None:
        if self._sessions.get(transport.client_id) is transport:
            del self._sessions[transport.client_id]

    def _drop_with_will(self, transport: EmbeddedTransport) -> None:
        self._unregister(transport)
        will = transport.will
        transport._drop()  # noqa: SLF001
        if will is not None and self._up:
            self._route(will.topic, will.payload, will.qos, transport.client_id, is_will=True)

    def _refuses(self, topic: str, client_id: str) -> bool:
        """True when the command ACL drops this publish (Requirement 27.5)."""
        if self._cmd_publisher_client_id is None:
            return False
        return client_id != self._cmd_publisher_client_id and _is_command_topic(topic)

    def _route(
        self, topic: str, payload: bytes, qos: QoS, client_id: str, *, is_will: bool = False
    ) -> None:
        if self._refuses(topic, client_id):
            _log.warning("embedded_broker_cmd_refused", client_id=client_id, topic=topic)
            return
        if self._record:
            self.published.append(PublishedRecord(topic, payload, qos, client_id, is_will))
        for sub in list(self._sessions.values()):
            granted = sub._match_qos(topic)  # noqa: SLF001
            if granted is not None:
                sub._deliver(ReceivedMessage(topic, payload, min(qos, granted)))  # type: ignore[arg-type]  # noqa: SLF001


class EmbeddedTransport:
    """`core_engine.mqtt.transport.MqttTransport` implementation bound to an `EmbeddedBroker`."""

    def __init__(self, broker: EmbeddedBroker) -> None:
        self._broker = broker
        self.client_id = ""
        self.will: LastWill | None = None
        self.keepalive: int = MAX_KEEPALIVE_S
        self._subs: dict[str, QoS] = {}
        self._queue: asyncio.Queue[ReceivedMessage | None] = asyncio.Queue()
        self._pending = 0
        self._connected = False
        self._closed = asyncio.Event()
        self._closed.set()

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def subscriptions(self) -> dict[str, QoS]:
        return dict(self._subs)

    def pending_count(self) -> int:
        """Messages delivered to this client and not yet read from `messages()`."""
        return self._pending

    async def connect(
        self, client_id: str, will: LastWill | None = None, keepalive: int = MAX_KEEPALIVE_S
    ) -> None:
        if self._connected:
            raise RuntimeError(f"client {self.client_id!r} is already connected")
        if not client_id:
            raise ValueError("client_id must not be empty")
        if will is not None:
            _validate_topic(will.topic)
        self.keepalive = validate_keepalive(keepalive)
        self.client_id = client_id
        self.will = will
        self._subs = {}  # clean session
        self._queue = asyncio.Queue()
        self._pending = 0
        self._closed = asyncio.Event()
        self._broker._register(self)  # noqa: SLF001 - may raise BrokerUnavailable
        self._connected = True

    async def subscribe(self, topic_filter: str, qos: QoS = 1) -> None:
        if not self._connected:
            raise BrokerUnavailable("not connected")
        _validate_filter(topic_filter)
        if qos not in (0, 1, 2):
            raise ValueError(f"qos must be 0, 1, or 2, got {qos!r}")
        self._subs[topic_filter] = qos

    async def publish(self, topic: str, payload: bytes, qos: QoS = 1) -> None:
        if not self._connected or not self._broker.is_up:
            raise BrokerUnavailable("not connected")
        _validate_topic(topic)
        if qos not in (0, 1, 2):
            raise ValueError(f"qos must be 0, 1, or 2, got {qos!r}")
        self._broker._route(topic, bytes(payload), qos, self.client_id)  # noqa: SLF001

    async def messages(self) -> AsyncIterator[ReceivedMessage]:
        queue = self._queue
        while True:
            item = await queue.get()
            if item is None:
                return
            if queue is self._queue:
                self._pending -= 1
            yield item

    async def wait_disconnected(self) -> None:
        await self._closed.wait()

    async def disconnect(self) -> None:
        if not self._connected:
            return
        self._broker._unregister(self)  # noqa: SLF001
        self._drop()

    async def abort(self) -> None:
        if not self._connected:
            return
        self._broker._drop_with_will(self)  # noqa: SLF001

    # --- broker side ----------------------------------------------------------

    def _match_qos(self, topic: str) -> QoS | None:
        best: QoS | None = None
        for f, q in self._subs.items():
            if topic_matches(f, topic) and (best is None or q > best):
                best = q
        return best

    def _deliver(self, msg: ReceivedMessage) -> None:
        if self._connected:
            self._queue.put_nowait(msg)
            self._pending += 1

    def _drop(self) -> None:
        if not self._connected:
            return
        self._connected = False
        self._queue.put_nowait(None)
        self._closed.set()
