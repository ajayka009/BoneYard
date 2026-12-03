"""Message_Codec: parse and serialize MQTT payloads against the versioned JSON Schemas.

Parse pipeline (Requirements 2.2-2.4, design "MessageCodec"):

1. size <= 4,096 bytes
2. UTF-8 JSON object (no NaN/Infinity, no duplicate keys)
3. topic pattern and `{id}` / `{zone}` segment check
4. `schema` field looked up among the versions supported for that topic kind
5. JSON Schema validation (draft 2020-12)
6. payload identifier (`unit_id` / `sector`) equals the topic segment
7. Pydantic model

Every failure returns a `CodecError` naming the topic and the failing field (or the failure
type when no field applies) and no typed message. `serialize` runs the same schema and topic
checks before producing compact, key-sorted JSON (2.6, 2.7).

Schemas are loaded from the package (`importlib.resources`) and their `$ref`s are resolved
through a local `referencing.Registry`. Nothing is ever fetched over the network.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from typing import Any, Literal, get_args

from jsonschema import Draft202012Validator, ValidationError
from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError
from referencing import Registry, Resource

from contracts.messages import (
    EVENT_V1,
    SECTOR_ALERT_V1,
    SECTOR_CMD_V1,
    TELEMETRY_V1,
    UNIT_CMD_V1,
    Event,
    EventMessage,
    SectorAlert,
    SectorCommand,
    SectorCommandMessage,
    Telemetry,
    TypedMessage,
    UnitCommand,
    UnitCommandMessage,
)

MAX_PAYLOAD_BYTES = 4096

TopicKind = Literal["telemetry", "event", "unit-cmd", "sector-alert", "sector-cmd"]
FailureType = Literal["size", "json", "topic", "version", "schema", "model"]

UNIT_IDS = frozenset({"unit1", "unit2"})
ALERT_ZONES = frozenset({"D2"})
SECTOR_CMD_ZONES = frozenset({"D2", "A1", "A4"})

_UNIT_TOPIC = re.compile(r"^fleet/units/([^/]+)/(telemetry|event|cmd)$")
_SECTOR_TOPIC = re.compile(r"^fleet/sectors/([^/]+)/(alert|cmd)$")
_UNIT_SUFFIX_KIND: dict[str, TopicKind] = {
    "telemetry": "telemetry",
    "event": "event",
    "cmd": "unit-cmd",
}
_SECTOR_SUFFIX_KIND: dict[str, TopicKind] = {"alert": "sector-alert", "cmd": "sector-cmd"}


@dataclass(frozen=True)
class CodecError:
    """Why a payload could not be parsed or a message could not be serialized.

    `field` is the failing payload field, or None when no field applies (size, JSON). `fields`
    lists every failing field found, in report order, with `field` first.
    """

    topic: str
    failure: FailureType
    field: str | None
    detail: str
    fields: tuple[str, ...] = ()

    @property
    def field_or_failure_type(self) -> str:
        return self.field if self.field is not None else self.failure

    def __str__(self) -> str:
        return f"{self.topic}: {self.failure} error ({self.field_or_failure_type}): {self.detail}"


@dataclass(frozen=True)
class TopicInfo:
    """A parsed topic: its kind and the identifier segment (`unit_id` or `sector`)."""

    kind: TopicKind
    id_field: Literal["unit_id", "sector"]
    segment: str


@dataclass(frozen=True)
class _Version:
    schema_file: str
    adapter: TypeAdapter[Any]
    # Discriminator field for `oneOf` schemas, used to report the matching branch's errors.
    discriminator: str | None
    message_types: tuple[type, ...]


def _types(union: Any) -> tuple[type, ...]:
    return tuple(get_args(union)) or (union,)


@cache
def _versions() -> dict[TopicKind, dict[str, _Version]]:
    return {
        "telemetry": {
            TELEMETRY_V1: _Version("telemetry.v1.json", TypeAdapter(Telemetry), None, (Telemetry,))
        },
        "event": {
            EVENT_V1: _Version("event.v1.json", TypeAdapter(Event), "type", _types(EventMessage))
        },
        "unit-cmd": {
            UNIT_CMD_V1: _Version(
                "unit-cmd.v1.json", TypeAdapter(UnitCommand), "cmd", _types(UnitCommandMessage)
            )
        },
        "sector-alert": {
            SECTOR_ALERT_V1: _Version(
                "sector-alert.v1.json", TypeAdapter(SectorAlert), None, (SectorAlert,)
            )
        },
        "sector-cmd": {
            SECTOR_CMD_V1: _Version(
                "sector-cmd.v1.json", TypeAdapter(SectorCommand), None, _types(SectorCommandMessage)
            )
        },
    }


@cache
def _schemas() -> dict[str, dict[str, Any]]:
    """Every schema file in the package, keyed by file name."""
    out: dict[str, dict[str, Any]] = {}
    for entry in (files("contracts") / "schemas").iterdir():
        if entry.name.endswith(".json"):
            out[entry.name] = json.loads(entry.read_text(encoding="utf-8"))
    return out


@cache
def _registry() -> Registry:
    # No `retrieve` callable: an unknown `$ref` raises instead of being fetched.
    return Registry().with_resources(
        (s["$id"], Resource.from_contents(s)) for s in _schemas().values()
    )


@cache
def _validator(schema_file: str) -> Draft202012Validator:
    return Draft202012Validator(_schemas()[schema_file], registry=_registry())


@cache
def _branch_validators(schema_file: str, discriminator: str) -> dict[str, Draft202012Validator]:
    """Map each discriminator value of a `oneOf` schema to a validator for that branch only."""
    schema = _schemas()[schema_file]
    out: dict[str, Draft202012Validator] = {}
    for name, sub in schema.get("$defs", {}).items():
        const = sub.get("properties", {}).get(discriminator, {}).get("const")
        if isinstance(const, str):
            ref = {"$ref": f"{schema['$id']}#/$defs/{name}"}
            out[const] = Draft202012Validator(ref, registry=_registry())
    return out


def parse_topic(topic: str) -> TopicInfo | CodecError:
    """Match a topic against the five patterns and check its `{id}` / `{zone}` segment (2.4)."""
    if m := _UNIT_TOPIC.match(topic):
        segment, suffix = m.groups()
        if segment not in UNIT_IDS:
            return CodecError(
                topic,
                "topic",
                "unit_id",
                f"unit id {segment!r} is not unit1 or unit2",
                ("unit_id",),
            )
        return TopicInfo(_UNIT_SUFFIX_KIND[suffix], "unit_id", segment)
    if m := _SECTOR_TOPIC.match(topic):
        segment, suffix = m.groups()
        kind = _SECTOR_SUFFIX_KIND[suffix]
        allowed = ALERT_ZONES if kind == "sector-alert" else SECTOR_CMD_ZONES
        if segment not in allowed:
            return CodecError(
                topic,
                "topic",
                "sector",
                f"zone {segment!r} is not one of {sorted(allowed)} for {kind}",
                ("sector",),
            )
        return TopicInfo(kind, "sector", segment)
    return CodecError(topic, "topic", None, "topic matches no BONE-YARD topic pattern")


def topic_for(message: TypedMessage) -> str:
    """The topic a typed message belongs on."""
    if isinstance(message, Telemetry):
        return f"fleet/units/{message.unit_id}/telemetry"
    if isinstance(message, SectorAlert):
        return f"fleet/sectors/{message.sector}/alert"
    if isinstance(message, _types(EventMessage)):
        return f"fleet/units/{message.unit_id}/event"  # type: ignore[union-attr]
    if isinstance(message, _types(UnitCommandMessage)):
        return f"fleet/units/{message.unit_id}/cmd"  # type: ignore[union-attr]
    if isinstance(message, _types(SectorCommandMessage)):
        return f"fleet/sectors/{message.sector}/cmd"  # type: ignore[union-attr]
    raise TypeError(f"not a typed message: {type(message).__name__}")


# --- schema error reporting ---------------------------------------------------


def _error_fields(error: ValidationError) -> list[str]:
    """Top-level payload field(s) a jsonschema error is about."""
    path = list(error.absolute_path)
    if path and isinstance(path[0], str):
        return [path[0]]
    instance = error.instance
    if not isinstance(instance, dict):
        return []
    if error.validator == "required":
        return [p for p in error.validator_value if p not in instance]
    if error.validator == "additionalProperties":
        declared = set(error.schema.get("properties", {}))
        return sorted(k for k in instance if k not in declared)
    return []


def _schema_errors(version: _Version, payload: dict[str, Any]) -> list[ValidationError]:
    errors = list(_validator(version.schema_file).iter_errors(payload))
    if not errors or version.discriminator is None:
        return errors
    # A `oneOf` failure lists every branch's errors. Report the errors of the branch the
    # discriminator selects instead, so the error names the real failing field.
    top = [e for e in errors if e.validator != "oneOf"]
    branch = _branch_validators(version.schema_file, version.discriminator).get(
        payload.get(version.discriminator)  # type: ignore[arg-type]
    )
    if branch is None:
        return top or errors
    return top + list(branch.iter_errors(payload))


def _schema_codec_error(topic: str, errors: Iterable[ValidationError]) -> CodecError:
    fields: list[str] = []
    messages: list[str] = []
    for e in errors:
        for f in _error_fields(e):
            if f not in fields:
                fields.append(f)
        where = "/".join(str(p) for p in e.absolute_path) or "<root>"
        messages.append(f"{where}: {e.message}")
    return CodecError(
        topic, "schema", fields[0] if fields else None, "; ".join(messages), tuple(fields)
    )


# --- JSON decoding --------------------------------------------------------------


class _JsonRejected(ValueError):
    pass


def _reject_constant(name: str) -> Any:
    raise _JsonRejected(f"non-standard JSON constant {name}")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _JsonRejected(f"duplicate key {key!r}")
        out[key] = value
    return out


def _decode(payload: bytes) -> dict[str, Any] | str:
    """Return the JSON object, or a reason string when the payload is not one."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        return f"payload is not UTF-8: {exc}"
    try:
        value = json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_no_duplicates)
    except (json.JSONDecodeError, _JsonRejected, RecursionError) as exc:
        return f"payload is not valid JSON: {exc}"
    if not isinstance(value, dict):
        return f"payload is a JSON {type(value).__name__}, not an object"
    return value


def _identity_error(topic: str, info: TopicInfo, payload: dict[str, Any]) -> CodecError | None:
    value = payload.get(info.id_field)
    if value != info.segment:
        return CodecError(
            topic,
            "topic",
            info.id_field,
            f"payload {info.id_field} {value!r} differs from topic segment {info.segment!r}",
            (info.id_field,),
        )
    return None


def _model_error_field(
    exc: PydanticValidationError, version: _Version, payload: dict[str, Any]
) -> str | None:
    for err in exc.errors():
        loc = [p for p in err["loc"] if isinstance(p, str)]
        if (
            version.discriminator is not None
            and loc
            and loc[0] == payload.get(version.discriminator)
        ):
            loc = loc[1:]
        if loc:
            return "schema" if loc[0] == "schema_id" else loc[0]
    return None


def _iter_versions(kind: TopicKind) -> Iterator[str]:
    yield from sorted(_versions()[kind])


# --- public API -----------------------------------------------------------------


class MessageCodec:
    """Parses received payloads into typed messages and serializes typed messages to payloads."""

    def parse(
        self, topic: str, payload: bytes | bytearray | memoryview | str
    ) -> TypedMessage | CodecError:
        raw = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        if len(raw) > MAX_PAYLOAD_BYTES:
            return CodecError(
                topic, "size", None, f"payload is {len(raw)} bytes, limit {MAX_PAYLOAD_BYTES}"
            )
        decoded = _decode(raw)
        if isinstance(decoded, str):
            return CodecError(topic, "json", None, decoded)
        info = parse_topic(topic)
        if isinstance(info, CodecError):
            return info
        declared = decoded.get("schema")
        version = _versions()[info.kind].get(declared) if isinstance(declared, str) else None
        if version is None:
            supported = ", ".join(_iter_versions(info.kind))
            return CodecError(
                topic,
                "version",
                "schema",
                f"schema {declared!r} is not supported for {info.kind} (supported: {supported})",
                ("schema",),
            )
        errors = _schema_errors(version, decoded)
        if errors:
            return _schema_codec_error(topic, errors)
        if (mismatch := _identity_error(topic, info, decoded)) is not None:
            return mismatch
        try:
            message: TypedMessage = version.adapter.validate_python(decoded)
        except PydanticValidationError as exc:
            field = _model_error_field(exc, version, decoded)
            return CodecError(topic, "model", field, str(exc), (field,) if field else ())
        return message

    def serialize(self, topic: str, message: TypedMessage) -> bytes | CodecError:
        info = parse_topic(topic)
        if isinstance(info, CodecError):
            return info
        declared = getattr(message, "schema_id", None)
        version = _versions()[info.kind].get(declared) if isinstance(declared, str) else None
        if version is None or not isinstance(message, version.message_types):
            return CodecError(
                topic,
                "version",
                "schema",
                f"{type(message).__name__} with schema {declared!r} cannot be sent on a "
                f"{info.kind} topic",
                ("schema",),
            )
        try:
            data = message.model_dump(
                mode="json", by_alias=True, exclude_none=False, warnings=False
            )
        except Exception as exc:  # unserializable field values, e.g. from model_construct
            return CodecError(topic, "schema", None, f"message cannot be dumped: {exc}")
        errors = _schema_errors(version, data)
        if errors:
            return _schema_codec_error(topic, errors)
        if (mismatch := _identity_error(topic, info, data)) is not None:
            return mismatch
        try:
            out = json.dumps(
                data, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
        except ValueError as exc:
            return CodecError(topic, "schema", None, f"message is not valid JSON: {exc}")
        if len(out) > MAX_PAYLOAD_BYTES:
            return CodecError(
                topic, "size", None, f"payload would be {len(out)} bytes, limit {MAX_PAYLOAD_BYTES}"
            )
        return out


__all__ = [
    "ALERT_ZONES",
    "MAX_PAYLOAD_BYTES",
    "SECTOR_CMD_ZONES",
    "UNIT_IDS",
    "CodecError",
    "FailureType",
    "MessageCodec",
    "TopicInfo",
    "TopicKind",
    "parse_topic",
    "topic_for",
]
