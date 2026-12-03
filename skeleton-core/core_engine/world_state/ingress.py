"""MqttIngress: Broker → Message_Codec → World_State_Graph inbox (design: concurrency model).

The ingress subscribes to the device-to-core topics, parses each received payload with the
Message_Codec, and forwards typed messages with the Core_Engine receipt time (Clock) to a sink,
which the World_State_Graph actor provides (task 4.4). A payload the codec rejects is logged
with its topic and the error, discarded without reaching the sink, and the loop continues with
the next message (Requirement 2.5). The ingress holds only a `SubscribeOnlyTransport`.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable

import structlog

from contracts.codec import CodecError, MessageCodec
from contracts.messages import TypedMessage
from core_engine.clock import Clock
from core_engine.mqtt.transport import SubscribeOnlyTransport

__all__ = ["INGRESS_TOPIC_FILTERS", "IngressSink", "MqttIngress"]

_log = structlog.get_logger(__name__)

_DRAIN_POLL_S = 0.005
"""How often `drain` re-checks the queue while it waits (real event-loop time)."""

INGRESS_TOPIC_FILTERS: tuple[tuple[str, int], ...] = (
    ("fleet/units/+/telemetry", 0),
    ("fleet/units/+/event", 1),
    ("fleet/sectors/+/alert", 1),
)
"""Topic filters and subscription QoS (Requirement 2.1)."""

IngressSink = Callable[[TypedMessage, float], Awaitable[None] | None]
"""Receives one parsed message and its Core_Engine receipt time in Clock seconds."""


class MqttIngress:
    def __init__(
        self,
        transport: SubscribeOnlyTransport,
        codec: MessageCodec,
        sink: IngressSink,
        clock: Clock,
    ) -> None:
        self._transport = transport
        self._codec = codec
        self._sink = sink
        self._clock = clock
        self.accepted = 0
        self.discarded = 0
        self._in_flight = 0  # messages inside `handle` (parsed or parsing, sink not yet returned)

    async def drain(self, timeout: float) -> bool:
        """Wait until every message the Broker has delivered has been applied (Requirement 33.3).

        Returns True once the transport reports no unread message (`pending_count() == 0`) and
        no message is inside `handle`, which covers the sink's commit. Returns False after
        `timeout` seconds. A transport without `pending_count` (an external Broker client) cannot
        report its queue, so the call returns True at once.

        The wait uses the event loop's clock, not the injected Clock, so it still ends when the
        Clock is a FakeClock that nobody advances.
        """
        pending = getattr(self._transport, "pending_count", None)
        if pending is None:
            return True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        while pending() != 0 or self._in_flight != 0:
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_DRAIN_POLL_S)
        return True

    async def subscribe(self) -> None:
        for topic_filter, qos in INGRESS_TOPIC_FILTERS:
            await self._transport.subscribe(topic_filter, qos)  # type: ignore[arg-type]

    async def run(self) -> None:
        """Subscribe, then process messages until the transport's message stream ends."""
        await self.subscribe()
        async for received in self._transport.messages():
            await self.handle(received.topic, received.payload)

    async def handle(self, topic: str, payload: bytes) -> TypedMessage | CodecError:
        """Process one received payload; never raises for bad input."""
        self._in_flight += 1
        try:
            return await self._handle(topic, payload)
        finally:
            self._in_flight -= 1

    async def _handle(self, topic: str, payload: bytes) -> TypedMessage | CodecError:
        received_at = self._clock.now()
        parsed = self._codec.parse(topic, payload)
        if isinstance(parsed, CodecError):
            self.discarded += 1
            _log.warning(
                "codec_error",
                topic=topic,
                failure=parsed.failure,
                field=parsed.field_or_failure_type,
                error=str(parsed),
            )
            return parsed
        try:
            result = self._sink(parsed, received_at)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # a sink failure must not stop the ingress loop
            self.discarded += 1
            _log.error("ingress_sink_error", topic=topic, error=f"{type(exc).__name__}: {exc}")
            return parsed
        self.accepted += 1
        return parsed
