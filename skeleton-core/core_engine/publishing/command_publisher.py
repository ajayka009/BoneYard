"""CommandPublisher: the only Core_Engine component that writes a `.../cmd` topic.

Design sections "CommandPublisher", "Action pipeline", and "Halt_Latch ordering"; Requirements
5.17 and 6.1-6.8; steering Rule 1.

`publish(action, result)` runs these checks in order. Any failure logs `UNGATED_ACTION` with the
action id and publishes nothing (6.1, 6.2, 6.5):

1. `result.approved` is true.
2. `result.action_id == action.action_id`.
3. `result.action_digest == action.digest()`, so the tool name, arguments, commands, and command
   ids are the ones the Policy_Gate validated.
4. `action.action_id` has not been published before. The id is recorded as soon as checks 1-4
   pass, before the first publish attempt, so a retry of the same approval is always refused.

Then, under `publish_lock`:

5. For every unit command other than `HALT`, the target Unit's Halt_Latch is read from
   `world.current()`. If any is set, nothing of the action is published, `HALT_LATCHED` is
   logged and returned, and `CompensateHaltLatched(action_id)` is submitted so the app releases
   Reserved_Edges or rolls back its Flight_Plan state (6.8). The check and the transport call
   that enqueues the message run with no `await` between them, and `HALT` publishes take the same
   lock, so a non-`HALT` command is either enqueued before a latch commit or refused (5.17).
6. Each command is serialized by the Message_Codec with the command id the ActionResolver
   allocated and published at QoS 1. `command_id -> (action_id, incident_id)` is recorded for
   Concerned_Incident lookup of later `ROUTE_COMPLETE`, `HALTED`, and `CMD_REJECTED` events.

If the Broker is down, the command is discarded (no queue), the failure is logged with the action
id, `PUBLISH_FAILED` is returned, and `CompensatePublishFailure(action_id)` is submitted (6.6,
16.13). When an `on_publish_failed` callback was given, it is then called once with the action
(Requirement 32.1). An exception from the callback is logged and does not change the result.

The publisher is the only holder of a transport with publish rights; every other component gets
a `SubscribeOnlyTransport` (see `subscribe_only()`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Protocol

import structlog
from contracts.codec import CodecError, MessageCodec, topic_for
from contracts.messages import (
    AuxActionCmd,
    CompleteCmd,
    HaltCmd,
    PadStateCmd,
    RecoverCmd,
    RouteCmd,
    TypedMessage,
)
from pydantic import ValidationError

from core_engine.actions.models import (
    AuxCommand,
    Command,
    HaltCommand,
    ProposedAction,
    ReasonCode,
    RecoverCommand,
    RouteCommand,
    SectorCommand,
    ValidationResult,
)
from core_engine.mqtt.transport import BrokerUnavailable, MqttTransport, SubscribeOnlyTransport
from core_engine.world_state.graph import (
    CompensateHaltLatched,
    CompensatePublishFailure,
    Mutation,
    MutationResult,
)
from core_engine.world_state.models import WorldSnapshot

__all__ = [
    "CommandPublisher",
    "CommandRecord",
    "PublishOutcome",
    "WorldView",
    "to_wire",
]

_log = structlog.get_logger(__name__)

COMMAND_QOS = 1


class WorldView(Protocol):
    """What the publisher needs from the World_State_Graph."""

    def current(self) -> WorldSnapshot: ...

    async def submit(self, m: Mutation) -> MutationResult: ...


@dataclass(frozen=True)
class CommandRecord:
    """Which approved action (and Concerned_Incident) a published command belongs to."""

    action_id: str
    incident_id: str | None


@dataclass(frozen=True)
class PublishOutcome:
    """Result of one `publish` call.

    `reason_code` is `APPROVED` when every command was published, otherwise `UNGATED_ACTION`,
    `HALT_LATCHED`, or `PUBLISH_FAILED`. `command_ids` lists the commands actually published.
    """

    reason_code: ReasonCode
    message: str
    action_id: str
    command_ids: tuple[str, ...] = ()

    @property
    def published(self) -> bool:
        return self.reason_code is ReasonCode.APPROVED


def to_wire(command: Command, command_id: str) -> TypedMessage:
    """Build the wire message for an internal command. Raises `ValidationError` when the command
    cannot be represented on the wire (for example an unknown Unit ID)."""
    if isinstance(command, RouteCommand):
        return RouteCmd(
            unit_id=command.unit_id,  # type: ignore[arg-type]
            command_id=command_id,
            waypoints=command.waypoints,  # type: ignore[arg-type]
            flight_level_ft=command.flight_level_ft,
            end_action=command.end_action,
        )
    if isinstance(command, HaltCommand):
        return HaltCmd(unit_id=command.unit_id, command_id=command_id)  # type: ignore[arg-type]
    if isinstance(command, RecoverCommand):
        return RecoverCmd(unit_id=command.unit_id, command_id=command_id)  # type: ignore[arg-type]
    if isinstance(command, AuxCommand):
        return AuxActionCmd(
            unit_id=command.unit_id,  # type: ignore[arg-type]
            command_id=command_id,
            pattern=command.pattern,  # type: ignore[arg-type]
        )
    if isinstance(command, SectorCommand):
        if command.cmd == "COMPLETE":
            return CompleteCmd(sector=command.sector, command_id=command_id)  # type: ignore[arg-type]
        return PadStateCmd(
            sector=command.sector,  # type: ignore[arg-type]
            command_id=command_id,
            state=command.state,  # type: ignore[arg-type]
        )
    raise TypeError(f"not a command: {type(command).__name__}")


def _latch_target(command: Command) -> str | None:
    """The Unit whose Halt_Latch must be clear for `command`, or None (HALT, sector commands)."""
    if isinstance(command, (RouteCommand, RecoverCommand, AuxCommand)):
        return command.unit_id
    return None


class CommandPublisher:
    """Publishes approved actions to `fleet/units/{id}/cmd` and `fleet/sectors/{zone}/cmd`."""

    def __init__(
        self,
        transport: MqttTransport,
        world: WorldView,
        codec: MessageCodec | None = None,
        *,
        on_publish_failed: Callable[[ProposedAction], None] | None = None,
    ) -> None:
        self._transport = transport
        self._world = world
        self._codec = codec or MessageCodec()
        self._on_publish_failed = on_publish_failed
        self._published_ids: set[str] = set()
        self._commands: dict[str, CommandRecord] = {}
        self.publish_lock = asyncio.Lock()

    # --- read API ------------------------------------------------------------

    def subscribe_only(self) -> SubscribeOnlyTransport:
        """A read-only view of the transport for components that must not publish."""
        return SubscribeOnlyTransport(self._transport)

    @property
    def command_index(self) -> Mapping[str, CommandRecord]:
        """`command_id -> (action_id, incident_id)` of every published command."""
        return _ReadOnly(self._commands)

    def known_command_ids(self) -> frozenset[str]:
        """Command ids of published approved actions (the World_State_Graph `command_index`)."""
        return frozenset(self._commands)

    def lookup(self, command_id: str) -> CommandRecord | None:
        return self._commands.get(command_id)

    def was_published(self, action_id: str) -> bool:
        return action_id in self._published_ids

    # --- publishing ----------------------------------------------------------

    async def publish(self, action: ProposedAction, result: ValidationResult) -> PublishOutcome:
        refusal = self._gate_check(action, result)
        if refusal is not None:
            _log.warning(
                "command_refused",
                reason_code=str(ReasonCode.UNGATED_ACTION),
                action_id=action.action_id,
                tool=action.tool,
                detail=refusal,
            )
            return PublishOutcome(ReasonCode.UNGATED_ACTION, refusal, action.action_id)
        self._published_ids.add(action.action_id)  # before the first attempt (6.5)

        if not action.commands:
            return PublishOutcome(ReasonCode.APPROVED, "no commands to publish", action.action_id)

        try:
            messages = self._serialize_all(action)
        except _SerializeFailed as exc:
            _log.error(
                "command_publish_failed",
                reason_code=str(ReasonCode.PUBLISH_FAILED),
                action_id=action.action_id,
                tool=action.tool,
                detail=str(exc),
            )
            await self._compensate(CompensatePublishFailure(action.action_id))
            self._notify_publish_failed(action)
            return PublishOutcome(ReasonCode.PUBLISH_FAILED, str(exc), action.action_id)

        outcome = await self._publish_locked(action, messages)
        if outcome.reason_code is ReasonCode.HALT_LATCHED:
            await self._compensate(CompensateHaltLatched(action.action_id))
        elif outcome.reason_code is ReasonCode.PUBLISH_FAILED:
            await self._compensate(CompensatePublishFailure(action.action_id))
            self._notify_publish_failed(action)
        return outcome

    def _notify_publish_failed(self, action: ProposedAction) -> None:
        """Call the `on_publish_failed` hook once for a discarded action (Requirement 32.1)."""
        if self._on_publish_failed is None:
            return
        try:
            self._on_publish_failed(action)
        except Exception:
            _log.exception("publish_failed_callback_error", action_id=action.action_id)

    def _gate_check(self, action: ProposedAction, result: ValidationResult) -> str | None:
        if not isinstance(result, ValidationResult) or not result.approved:
            return "no approved Validation_Result"
        if result.action_id != action.action_id:
            return f"Validation_Result is for action {result.action_id}, not {action.action_id}"
        try:
            digest = action.digest()
        except Exception as exc:  # an action that cannot be digested was never validated
            return f"action cannot be digested: {type(exc).__name__}"
        if result.action_digest != digest:
            return "action differs from the validated Tool_Call (digest mismatch)"
        if action.action_id in self._published_ids:
            return f"action {action.action_id} was already published"
        return None

    def _serialize_all(self, action: ProposedAction) -> list[tuple[Command, str, str, bytes]]:
        out: list[tuple[Command, str, str, bytes]] = []
        for command, command_id in zip(action.commands, action.command_ids, strict=True):
            try:
                wire = to_wire(command, command_id)
            except ValidationError as exc:
                raise _SerializeFailed(f"command {command_id} has no wire form: {exc}") from exc
            topic = topic_for(wire)
            payload = self._codec.serialize(topic, wire)
            if isinstance(payload, CodecError):
                raise _SerializeFailed(f"command {command_id}: {payload}")
            out.append((command, command_id, topic, payload))
        return out

    def _latched_target(self, commands: list[tuple[Command, str, str, bytes]]) -> str | None:
        units = self._world.current().units
        for command, _, _, _ in commands:
            unit_id = _latch_target(command)
            if unit_id is None:
                continue
            unit = units.get(unit_id)  # type: ignore[call-overload]
            if unit is not None and unit.halt_latch:
                return unit_id
        return None

    async def _publish_locked(
        self, action: ProposedAction, messages: list[tuple[Command, str, str, bytes]]
    ) -> PublishOutcome:
        published: list[str] = []
        async with self.publish_lock:
            latched = self._latched_target(messages)
            if latched is not None:
                return self._halt_latched(action, latched)
            for i, (_, command_id, topic, payload) in enumerate(messages):
                if i > 0:
                    # Re-check right before each later enqueue: the previous publish awaited.
                    latched = self._latched_target(messages[i : i + 1])
                    if latched is not None:
                        return self._halt_latched(action, latched, tuple(published))
                # No await between the latch check above and this call starting the enqueue.
                try:
                    await self._transport.publish(topic, payload, COMMAND_QOS)
                except BrokerUnavailable as exc:
                    _log.error(
                        "command_publish_failed",
                        reason_code=str(ReasonCode.PUBLISH_FAILED),
                        action_id=action.action_id,
                        command_id=command_id,
                        topic=topic,
                        detail=str(exc),
                    )
                    return PublishOutcome(
                        ReasonCode.PUBLISH_FAILED,
                        f"Broker connection is down; command {command_id} discarded",
                        action.action_id,
                        tuple(published),
                    )
                self._commands[command_id] = CommandRecord(action.action_id, action.incident_id)
                published.append(command_id)
                _log.info(
                    "command_published",
                    action_id=action.action_id,
                    command_id=command_id,
                    topic=topic,
                    incident_id=action.incident_id,
                    session=action.session,
                )
        return PublishOutcome(
            ReasonCode.APPROVED,
            f"published {len(published)} command(s)",
            action.action_id,
            tuple(published),
        )

    def _halt_latched(
        self, action: ProposedAction, unit_id: str, published: tuple[str, ...] = ()
    ) -> PublishOutcome:
        _log.warning(
            "command_refused",
            reason_code=str(ReasonCode.HALT_LATCHED),
            action_id=action.action_id,
            tool=action.tool,
            unit_id=unit_id,
        )
        return PublishOutcome(
            ReasonCode.HALT_LATCHED,
            f"{unit_id} is halt-latched; nothing published",
            action.action_id,
            published,
        )

    async def _compensate(self, m: Mutation) -> None:
        try:
            r = await self._world.submit(m)
        except Exception:
            _log.exception("compensation_submit_failed", mutation=type(m).__name__)
            return
        if r.error is not None:
            _log.warning("compensation_refused", mutation=type(m).__name__, error=r.error)


class _SerializeFailed(Exception):
    pass


class _ReadOnly(Mapping[str, CommandRecord]):
    __slots__ = ("_d",)

    def __init__(self, d: dict[str, CommandRecord]) -> None:
        self._d = d

    def __getitem__(self, key: str) -> CommandRecord:
        return self._d[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._d)

    def __len__(self) -> int:
        return len(self._d)
