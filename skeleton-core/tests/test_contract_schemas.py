"""Checks of the versioned JSON Schemas and golden vectors in `contracts` (task 2.1).

These tests use `jsonschema` directly. The Message_Codec (task 2.2) and its
property tests (tasks 2.3, 2.4) build on the same files.
"""
from __future__ import annotations

import json
from importlib.resources import files
from itertools import pairwise
from typing import Any

import pytest
from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry, Resource

SCHEMA_FILES = {
    "defs": "defs.v1.json",
    "telemetry": "telemetry.v1.json",
    "event": "event.v1.json",
    "unit-cmd": "unit-cmd.v1.json",
    "sector-alert": "sector-alert.v1.json",
    "sector-cmd": "sector-cmd.v1.json",
}
SCHEMA_IDS = {
    "telemetry": "boneyard/telemetry/v1",
    "event": "boneyard/event/v1",
    "unit-cmd": "boneyard/unit-cmd/v1",
    "sector-alert": "boneyard/sector-alert/v1",
    "sector-cmd": "boneyard/sector-cmd/v1",
}
KINDS = list(SCHEMA_IDS)
FAILURE_TYPES = {"schema", "version", "json", "topic"}

# Grid of D1, written out independently of the schema enums.
NODES = [f"{c}{r}" for c in "ABCD" for r in "1234"]
EDGES = sorted(
    {"_".join(sorted((f"{c}{r}", f"{n}{r}"))) for r in "1234" for c, n in pairwise("ABCD")}
    | {"_".join(sorted((f"{c}{r}", f"{c}{n}"))) for c in "ABCD" for r, n in pairwise("1234")}
)

SCHEMAS_DIR = files("contracts") / "schemas"
VECTORS_DIR = files("contracts") / "vectors"


def _load(path: Any) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _schemas() -> dict[str, dict[str, Any]]:
    return {kind: _load(SCHEMAS_DIR / name) for kind, name in SCHEMA_FILES.items()}


def _registry() -> Registry:
    return Registry().with_resources(
        (s["$id"], Resource.from_contents(s)) for s in _schemas().values()
    )


def _validator(kind: str) -> Draft202012Validator:
    return Draft202012Validator(_schemas()[kind], registry=_registry())


def _vectors(kind: str, validity: str) -> dict[str, Any]:
    return _load(VECTORS_DIR / kind / f"{validity}.json")


def _cases(validity: str) -> list[tuple[str, dict[str, Any]]]:
    return [(kind, case) for kind in KINDS for case in _vectors(kind, validity)["cases"]]


def _all_errors(errors: list[ValidationError]) -> list[ValidationError]:
    out: list[ValidationError] = []
    for e in errors:
        out.append(e)
        out.extend(_all_errors(list(e.context or [])))
    return out


def _names_field(errors: list[ValidationError], field: str) -> bool:
    for e in _all_errors(errors):
        if field in list(e.absolute_path) or f"'{field}'" in e.message:
            return True
    return False


def _object_schemas(node: Any) -> list[dict[str, Any]]:
    """Every sub-schema that declares `properties` (a message object or branch)."""
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if "properties" in node and "schema" in node["properties"]:
            found.append(node)
        for value in node.values():
            found.extend(_object_schemas(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_object_schemas(value))
    return found


# --- schema files -----------------------------------------------------------


@pytest.mark.parametrize("kind", list(SCHEMA_FILES))
def test_schema_is_valid_draft_2020_12(kind: str) -> None:
    schema = _schemas()[kind]
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    Draft202012Validator.check_schema(schema)


@pytest.mark.parametrize("kind", KINDS)
def test_schema_declares_its_version(kind: str) -> None:
    schema = _schemas()[kind]
    assert schema["title"] == SCHEMA_IDS[kind]
    assert "schema" in schema["required"]
    assert schema["properties"]["schema"] == {"const": SCHEMA_IDS[kind]}


@pytest.mark.parametrize("kind", KINDS)
def test_every_message_object_is_closed_and_requires_schema(kind: str) -> None:
    # Top-level objects that dispatch through oneOf/allOf leave closure to the
    # branches; every branch (and every flat message) is closed.
    branches = [
        s for s in _object_schemas(_schemas()[kind])
        if "oneOf" not in s and "allOf" not in s
    ]
    assert branches
    for branch in branches:
        assert branch.get("additionalProperties") is False, branch.get("properties")
        assert "schema" in branch["required"]
        assert branch["properties"]["schema"] == {"const": SCHEMA_IDS[kind]}


def test_grid_enums_match_d1() -> None:
    defs = _schemas()["defs"]["$defs"]
    assert defs["NodeName"]["enum"] == NODES
    assert len(EDGES) == 24
    assert sorted(defs["EdgeId"]["enum"]) == EDGES
    assert defs["UnitId"]["enum"] == ["unit1", "unit2"]


def test_halt_and_halted_are_in_the_contract() -> None:
    schemas = _schemas()
    assert "HALT" in schemas["unit-cmd"]["properties"]["cmd"]["enum"]
    assert set(schemas["unit-cmd"]["$defs"]["Halt"]["properties"]) == {
        "schema", "unit_id", "command_id", "cmd",
    }
    halted = schemas["event"]["$defs"]["Halted"]
    assert set(halted["required"]) >= {"command_id", "node", "edge_id", "flight_level_ft"}
    assert "cause" not in halted["properties"]
    reasons = schemas["event"]["$defs"]["CmdRejected"]["properties"]["reason"]["enum"]
    assert "UNIT_FAULTED" in reasons


# --- golden vectors ---------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("validity", ["valid", "invalid"])
def test_vector_files_are_well_formed(kind: str, validity: str) -> None:
    doc = _vectors(kind, validity)
    assert doc["kind"] == kind
    assert doc["schema"] == SCHEMA_IDS[kind]
    names = [c["name"] for c in doc["cases"]]
    assert names and len(names) == len(set(names))
    for case in doc["cases"]:
        assert case["topic"].startswith(("fleet/units/", "fleet/sectors/"))
        if validity == "valid":
            assert set(case) == {"name", "topic", "payload"}
            continue
        assert case["failure"] in FAILURE_TYPES
        assert ("payload" in case) != ("payload_raw" in case)
        if case["failure"] == "json":
            assert "payload_raw" in case
        else:
            assert "payload" in case and case["field"]


@pytest.mark.parametrize(("kind", "case"), _cases("valid"), ids=lambda v: v if isinstance(v, str) else v["name"])
def test_valid_vector_passes_its_schema(kind: str, case: dict[str, Any]) -> None:
    errors = list(_validator(kind).iter_errors(case["payload"]))
    assert not errors, [e.message for e in errors]


@pytest.mark.parametrize(("kind", "case"), _cases("invalid"), ids=lambda v: v if isinstance(v, str) else v["name"])
def test_invalid_vector_fails_as_declared(kind: str, case: dict[str, Any]) -> None:
    failure = case["failure"]
    if failure == "json":
        raw = case["payload_raw"]
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return
        # Parses, but is not a JSON object, so it is no message.
        assert not isinstance(parsed, dict)
        return
    errors = list(_validator(kind).iter_errors(case["payload"]))
    if failure == "topic":
        # The payload itself is valid; only the codec's topic check rejects it.
        assert not errors, [e.message for e in errors]
        return
    assert errors
    assert _names_field(errors, case["field"]), [e.message for e in _all_errors(errors)]
