"""InMemoryBroker: the test double for the Embedded_Broker (design: "Test helper names").

The broker moved into `core_engine.mqtt.embedded` (task 26.1) so the SIM Core_Engine can run
without Mosquitto. This module is a shim that keeps the test-facing names:

- `InMemoryBroker` is an `EmbeddedBroker` that records every accepted publish in `published` and
  has no command ACL, so tests can count publishes (Property 18).
- `InMemoryTransport` is `EmbeddedTransport`.

Tests use it in place of Mosquitto, so no test opens a network connection.
"""

from __future__ import annotations

from core_engine.mqtt.embedded import (
    EmbeddedBroker,
    EmbeddedTransport,
    PublishedRecord,
    topic_matches,
)

__all__ = ["InMemoryBroker", "InMemoryTransport", "PublishedRecord", "topic_matches"]

InMemoryTransport = EmbeddedTransport


class InMemoryBroker(EmbeddedBroker):
    """An `EmbeddedBroker` that records every accepted publish, with no command ACL."""

    def __init__(self) -> None:
        super().__init__(record=True)
