"""MQTT transport abstraction (design: "MQTT client (Python)", "CommandPublisher").

Production code talks to the Broker only through the `MqttTransport` protocol. Three
implementations exist:

- `AiomqttTransport`: the aiomqtt 2.x (paho-backed) adapter used against Mosquitto. Its
  `abort()` closes the TCP socket without sending DISCONNECT, so the Broker publishes the
  client's Last Will (Requirement 12.6).
- `ReconnectingTransport`: wraps any transport factory for the Core_Engine client. On Broker
  loss it reconnects with exponential backoff from 0.5 s to 5 s and replays its subscriptions.
  While the connection is down, `publish` raises `BrokerUnavailable` and nothing is queued
  (Requirement 6.6).
- `boneyard_testkit.broker.InMemoryBroker` clients, used by every test (no network).

`SubscribeOnlyTransport` is the read-only view handed to every Core_Engine component other
than the CommandPublisher (design: "CommandPublisher is the only holder of a MqttTransport
reference with publish rights").

Every connection uses a clean session and a keepalive of at most 5 s (Requirement 2.10).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

import structlog

from core_engine.clock import Clock, SystemClock

__all__ = [
    "MAX_KEEPALIVE_S",
    "AiomqttTransport",
    "BrokerUnavailable",
    "LastWill",
    "MqttTransport",
    "QoS",
    "ReceivedMessage",
    "ReconnectingTransport",
    "SubscribeOnlyTransport",
    "validate_keepalive",
]

_log = structlog.get_logger(__name__)

QoS = Literal[0, 1, 2]

MAX_KEEPALIVE_S = 5
"""Upper bound on the MQTT keepalive of every BONE-YARD client (Requirement 2.10)."""

RECONNECT_MIN_BACKOFF_S = 0.5
RECONNECT_MAX_BACKOFF_S = 5.0


class BrokerUnavailable(ConnectionError):
    """The Broker connection is down (or could not be established)."""


@dataclass(frozen=True)
class LastWill:
    """A Last Will message registered at connect time."""

    topic: str
    payload: bytes
    qos: QoS = 1


@dataclass(frozen=True)
class ReceivedMessage:
    """One message delivered to a subscriber."""

    topic: str
    payload: bytes
    qos: QoS


def validate_keepalive(keepalive: float) -> int:
    """Return `keepalive` as int seconds, or raise if it is not in 1..MAX_KEEPALIVE_S."""
    if isinstance(keepalive, bool) or not isinstance(keepalive, int | float):
        raise ValueError(f"keepalive must be a number of seconds, got {keepalive!r}")
    if keepalive != int(keepalive) or not 1 <= keepalive <= MAX_KEEPALIVE_S:
        raise ValueError(
            f"keepalive must be an integer from 1 to {MAX_KEEPALIVE_S} s, got {keepalive!r}"
        )
    return int(keepalive)


def _check_qos(qos: int) -> QoS:
    if qos not in (0, 1, 2) or isinstance(qos, bool):
        raise ValueError(f"qos must be 0, 1, or 2, got {qos!r}")
    return qos  # type: ignore[return-value]


@runtime_checkable
class MqttTransport(Protocol):
    """One MQTT client connection.

    `messages()` yields received messages until the connection is closed or lost, then ends.
    `wait_disconnected()` returns once the connection is closed or lost.
    """

    @property
    def is_connected(self) -> bool: ...

    async def connect(
        self, client_id: str, will: LastWill | None = None, keepalive: int = MAX_KEEPALIVE_S
    ) -> None: ...

    async def subscribe(self, topic_filter: str, qos: QoS = 1) -> None: ...

    async def publish(self, topic: str, payload: bytes, qos: QoS = 1) -> None:
        """Send one message. Raises `BrokerUnavailable` when the connection is down."""
        ...

    def messages(self) -> AsyncIterator[ReceivedMessage]: ...

    async def wait_disconnected(self) -> None: ...

    async def disconnect(self) -> None:
        """Close cleanly with DISCONNECT; the Broker does not publish the Last Will."""
        ...

    async def abort(self) -> None:
        """Drop the connection without DISCONNECT; the Broker publishes the Last Will."""
        ...


class SubscribeOnlyTransport:
    """Read-only view of a transport: no `publish`, `connect`, `disconnect`, or `abort`."""

    __slots__ = ("_inner",)

    def __init__(self, inner: MqttTransport) -> None:
        self._inner = inner

    @property
    def is_connected(self) -> bool:
        return self._inner.is_connected

    @property
    def pending_count(self) -> Callable[[], int]:
        """The wrapped transport's `pending_count()` (Requirement 33.2).

        Present only when the wrapped transport defines it, so `getattr(view, "pending_count",
        None)` tells whether the connection can report unread messages. The Embedded_Broker has
        it; an external Broker client does not.
        """
        pending = getattr(self._inner, "pending_count", None)
        if pending is None:
            raise AttributeError("the wrapped transport has no pending_count()")
        return pending  # type: ignore[no-any-return]

    async def subscribe(self, topic_filter: str, qos: QoS = 1) -> None:
        await self._inner.subscribe(topic_filter, qos)

    def messages(self) -> AsyncIterator[ReceivedMessage]:
        return self._inner.messages()

    async def wait_disconnected(self) -> None:
        await self._inner.wait_disconnected()


# --- aiomqtt 2.x adapter ------------------------------------------------------


class AiomqttTransport:
    """`MqttTransport` over aiomqtt 2.x (paho-mqtt backed).

    aiomqtt is pinned to the 2.x line because `abort()` needs the underlying paho socket
    (design: technology table). All aiomqtt specifics are kept in this class.
    """

    def __init__(
        self,
        hostname: str = "127.0.0.1",
        port: int = 1883,
        *,
        username: str | None = None,
        password: str | None = None,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._hostname = hostname
        self._port = port
        self._username = username
        self._password = password
        self._client_factory = client_factory
        self._client: Any = None
        self._connected = False
        self._closed = asyncio.Event()

    @property
    def is_connected(self) -> bool:
        if not self._connected or self._client is None:
            return False
        disconnected = getattr(self._client, "_disconnected", None)
        return not (disconnected is not None and disconnected.done())

    async def connect(
        self, client_id: str, will: LastWill | None = None, keepalive: int = MAX_KEEPALIVE_S
    ) -> None:
        import aiomqtt

        keepalive = validate_keepalive(keepalive)
        factory = self._client_factory or aiomqtt.Client
        aio_will = (
            aiomqtt.Will(topic=will.topic, payload=will.payload, qos=_check_qos(will.qos))
            if will is not None
            else None
        )
        client = factory(
            hostname=self._hostname,
            port=self._port,
            identifier=client_id,
            username=self._username,
            password=self._password,
            will=aio_will,
            clean_session=True,
            keepalive=keepalive,
        )
        try:
            await client.__aenter__()
        except Exception as exc:  # aiomqtt.MqttError, OSError
            raise BrokerUnavailable(f"cannot connect to {self._hostname}:{self._port}: {exc}") from exc
        self._client = client
        self._connected = True
        self._closed = asyncio.Event()

    async def subscribe(self, topic_filter: str, qos: QoS = 1) -> None:
        if not self.is_connected:
            raise BrokerUnavailable("not connected")
        try:
            await self._client.subscribe(topic_filter, qos=_check_qos(qos))
        except Exception as exc:
            raise BrokerUnavailable(f"subscribe {topic_filter!r} failed: {exc}") from exc

    async def publish(self, topic: str, payload: bytes, qos: QoS = 1) -> None:
        if not self.is_connected:
            raise BrokerUnavailable("not connected")
        try:
            await self._client.publish(topic, payload=payload, qos=_check_qos(qos), retain=False)
        except Exception as exc:
            raise BrokerUnavailable(f"publish to {topic!r} failed: {exc}") from exc

    async def messages(self) -> AsyncIterator[ReceivedMessage]:  # type: ignore[override]
        if self._client is None:
            return
        try:
            async for msg in self._client.messages:
                payload = msg.payload
                if isinstance(payload, str):
                    payload = payload.encode("utf-8")
                elif not isinstance(payload, bytes | bytearray):
                    payload = b"" if payload is None else str(payload).encode("utf-8")
                yield ReceivedMessage(str(msg.topic), bytes(payload), msg.qos)
        except Exception:  # aiomqtt.MqttError on connection loss ends the stream
            return
        finally:
            self._mark_closed()

    async def wait_disconnected(self) -> None:
        if self._client is None:
            return
        fut = getattr(self._client, "_disconnected", None)
        if fut is None:
            await self._closed.wait()
            return
        with contextlib.suppress(BaseException):
            await asyncio.shield(fut)
        self._mark_closed()

    async def disconnect(self) -> None:
        if self._client is None:
            return
        with contextlib.suppress(Exception):
            await self._client.__aexit__(None, None, None)
        self._mark_closed()

    async def abort(self) -> None:
        """Close the paho socket without DISCONNECT, then release the aiomqtt client."""
        client = self._client
        if client is None:
            return
        paho = getattr(client, "_client", None)
        if paho is not None:
            paho._sock_close()  # noqa: SLF001 - sends nothing; the Broker sees a dropped link
        fut = getattr(client, "_disconnected", None)
        if fut is not None and not fut.done():
            import aiomqtt

            fut.set_exception(aiomqtt.MqttError("connection aborted"))
            fut.exception()  # mark retrieved
        with contextlib.suppress(Exception):
            await client.__aexit__(None, None, None)
        self._mark_closed()

    def _mark_closed(self) -> None:
        self._connected = False
        self._closed.set()


# --- reconnecting wrapper for the Core_Engine client -----------------------------


class ReconnectingTransport:
    """Core_Engine client: reconnects with exponential backoff and replays subscriptions.

    `factory()` returns a fresh, unconnected transport for each attempt. The first `connect`
    retries with backoff until it succeeds. After a loss, a supervisor task retries with
    delays 0.5 s, 1 s, 2 s, 4 s, 5 s, 5 s, ... on the injected Clock, resubscribes every filter,
    and resets the backoff after a successful reconnect. `messages()` spans reconnections.
    `publish` while down raises `BrokerUnavailable` and queues nothing (Requirement 6.6).
    """

    def __init__(
        self,
        factory: Callable[[], MqttTransport],
        *,
        clock: Clock | None = None,
        min_backoff_s: float = RECONNECT_MIN_BACKOFF_S,
        max_backoff_s: float = RECONNECT_MAX_BACKOFF_S,
    ) -> None:
        if not 0 < min_backoff_s <= max_backoff_s:
            raise ValueError("backoff bounds must satisfy 0 < min <= max")
        self._factory = factory
        self._clock = clock or SystemClock()
        self._min = min_backoff_s
        self._max = max_backoff_s
        self._inner: MqttTransport | None = None
        self._subscriptions: dict[str, QoS] = {}
        self._queue: asyncio.Queue[ReceivedMessage | None] = asyncio.Queue()
        self._client_id = ""
        self._will: LastWill | None = None
        self._keepalive = MAX_KEEPALIVE_S
        self._supervisor: asyncio.Task[None] | None = None
        self._pump: asyncio.Task[None] | None = None
        self._stopped = False
        self.reconnect_delays: list[float] = []
        """Backoff delays slept so far, for observability and tests."""

    @property
    def is_connected(self) -> bool:
        return self._inner is not None and self._inner.is_connected

    async def connect(
        self, client_id: str, will: LastWill | None = None, keepalive: int = MAX_KEEPALIVE_S
    ) -> None:
        self._client_id = client_id
        self._will = will
        self._keepalive = validate_keepalive(keepalive)
        self._stopped = False
        await self._establish()
        self._supervisor = asyncio.create_task(self._supervise(), name=f"mqtt-supervisor:{client_id}")

    async def subscribe(self, topic_filter: str, qos: QoS = 1) -> None:
        self._subscriptions[topic_filter] = _check_qos(qos)
        if self.is_connected:
            assert self._inner is not None
            with contextlib.suppress(BrokerUnavailable):
                await self._inner.subscribe(topic_filter, qos)  # replayed on reconnect if lost

    async def publish(self, topic: str, payload: bytes, qos: QoS = 1) -> None:
        inner = self._inner
        if inner is None or not inner.is_connected:
            raise BrokerUnavailable("broker connection is down")
        await inner.publish(topic, payload, qos)

    async def messages(self) -> AsyncIterator[ReceivedMessage]:  # type: ignore[override]
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def wait_disconnected(self) -> None:
        if self._inner is not None:
            await self._inner.wait_disconnected()

    async def disconnect(self) -> None:
        await self._stop(abort=False)

    async def abort(self) -> None:
        await self._stop(abort=True)

    async def _stop(self, *, abort: bool) -> None:
        self._stopped = True
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
        if self._inner is not None:
            await (self._inner.abort() if abort else self._inner.disconnect())
        if self._pump is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump
        self._queue.put_nowait(None)

    async def _try_once(self) -> bool:
        inner = self._factory()
        try:
            await inner.connect(self._client_id, self._will, self._keepalive)
            for topic_filter, qos in self._subscriptions.items():
                await inner.subscribe(topic_filter, qos)
        except BrokerUnavailable as exc:
            _log.warning("mqtt_connect_failed", client_id=self._client_id, error=str(exc))
            with contextlib.suppress(Exception):
                await inner.abort()
            return False
        self._inner = inner
        self._pump = asyncio.create_task(self._pump_from(inner))
        _log.info("mqtt_connected", client_id=self._client_id)
        return True

    async def _establish(self, *, wait_first: bool = False) -> None:
        """Connect, sleeping 0.5, 1, 2, 4, 5, 5, ... s between failed attempts.

        After a loss (`wait_first`), the first attempt also waits the minimum backoff, so a
        Broker that drops connections at once cannot cause a tight reconnect loop.
        """
        delay = self._min
        if wait_first:
            self.reconnect_delays.append(delay)
            await self._clock.sleep(delay)
            delay = min(delay * 2, self._max)
        while not self._stopped and not await self._try_once():
            self.reconnect_delays.append(delay)
            await self._clock.sleep(delay)
            delay = min(delay * 2, self._max)

    async def _pump_from(self, inner: MqttTransport) -> None:
        async for msg in inner.messages():
            self._queue.put_nowait(msg)

    async def _supervise(self) -> None:
        while not self._stopped:
            assert self._inner is not None
            await self._inner.wait_disconnected()
            if self._stopped:
                return
            _log.warning("mqtt_connection_lost", client_id=self._client_id)
            await self._establish(wait_first=True)
