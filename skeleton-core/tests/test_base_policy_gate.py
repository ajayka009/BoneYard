"""Unit tests for BasePolicyGate (task 6.2, Requirement 5).

Actions are built directly as ProposedActions so each core rule can be exercised in isolation.
The model-based property tests (Properties 13-17, 60) arrive in tasks 6.6-6.16.
"""

from __future__ import annotations

import itertools

import pytest
from pydantic import BaseModel, ConfigDict

from boneyard_testkit.fake_clock import FakeClock
from core_engine.actions.models import (
    HaltCommand,
    ProposedAction,
    ReasonCode,
    RecoverCommand,
    RouteCommand,
    SectorCommand,
)
from core_engine.actions.tools import ToolRegistry, ToolSpec
from core_engine.gate import APPROVE, BasePolicyGate, Reject
from core_engine.world_state.models import LockReason, UnitStatus, initial_snapshot

R = ReasonCode
_ids = itertools.count(1)


class _Parsed(BaseModel):
    model_config = ConfigDict(extra="allow")


def act(tool="t", args=None, commands=(), origin="AGENT", parsed=True) -> ProposedAction:
    commands = tuple(commands)
    return ProposedAction(
        action_id=f"a{next(_ids)}",
        tool=tool,
        args=args or {},
        parsed_args=_Parsed(**(args or {})) if parsed else None,
        commands=commands,
        command_ids=tuple(f"r-{next(_ids):06d}" for _ in commands),
        origin=origin,
    )


def route(unit, *wp, fl=None):
    return RouteCommand(unit_id=unit, waypoints=wp, flight_level_ft=fl)


def snap(**units):
    s = initial_snapshot()
    new_units = dict(s.units)
    for uid, changes in units.items():
        new_units[uid] = new_units[uid].model_copy(update=changes)
    return s.model_copy(update={"units": new_units})


def with_locks(s, *edges):
    return s.model_copy(update={"locked_edges": {e: LockReason.FAULT_OBSTACLE for e in edges}})


GATE = BasePolicyGate(clock=FakeClock())
DEMO = ("A1", "A2", "B2", "C2", "D2")


def code(action, s=None, gate=GATE):
    return gate.validate_action(action, s or initial_snapshot()).reason_code


# --- result shape and determinism (5.1, 5.9) ------------------------------------


def test_approved_result_is_well_formed_and_deterministic():
    a = act(args={"unit_id": "unit1"}, commands=[route("unit1", *DEMO)])
    s = initial_snapshot()
    r1, r2 = GATE.validate_action(a, s), GATE.validate_action(a, s)
    assert r1 == r2
    assert r1.approved and r1.reason_code is R.APPROVED and r1.message
    assert r1.action_id == a.action_id and r1.action_digest == a.digest()
    assert s == initial_snapshot()


# --- rule 1: INVALID_ACTION (5.6, 3.5) ------------------------------------------


@pytest.mark.parametrize(
    "action",
    [
        act(parsed=False),
        act(tool="__recover__", args={"unit_id": "unit1"}),  # system tool from the agent
        act(args={"unit_id": "unit9"}),
        act(args={"destination": "E5"}),
        act(args={"edge_id": "A1_B2"}),
        act(args={"route": ["A1", "Z9"]}),
        act(commands=[route("unit1", "A1", "Z9")]),
        act(commands=[route("unit1", "A2", "B2")]),  # does not start at the Unit's Node
        act(commands=[route("unit1", "A1", "B2")]),  # not adjacent
        act(commands=[RecoverCommand(unit_id="unit7")]),
        act(commands=[HaltCommand(unit_id="unit1")]),  # HALT only via __halt__
    ],
)
def test_invalid_action(action):
    assert code(action) is R.INVALID_ACTION


def test_registry_rejects_unregistered_tool():
    class A(BaseModel):
        pass

    gate = BasePolicyGate(registry=ToolRegistry([ToolSpec(name="known", args_model=A)]))
    assert code(act(tool="unknown"), gate=gate) is R.INVALID_ACTION
    assert code(act(tool="known"), gate=gate) is R.APPROVED


def test_sector_command_passes_core_rules():
    a = act(tool="__sector_complete__", origin="SYSTEM", commands=[SectorCommand(cmd="COMPLETE", sector="D2")])
    assert code(a) is R.APPROVED


# --- rule 2: HALT_LATCHED (5.15) ------------------------------------------------


def test_halt_latched_targets_and_failed_party_exemption():
    s = snap(unit1={"halt_latch": True})
    assert code(act(commands=[route("unit1", *DEMO)]), s) is R.HALT_LATCHED
    assert code(act(args={"to_unit": "unit1"}), s) is R.HALT_LATCHED
    assert code(act(tool="__recover__", origin="SYSTEM", args={"unit_id": "unit1"},
                    commands=[RecoverCommand(unit_id="unit1")]), s) is R.HALT_LATCHED
    # from_unit / outgoing_unit name only the failed party
    assert code(act(args={"from_unit": "unit1", "to_unit": "unit2"}), s) is R.APPROVED
    assert code(act(args={"outgoing_unit": "unit1", "relief_unit": "unit2"}), s) is R.APPROVED


# --- rule 3: UNIT_UNAVAILABLE (5.4) ---------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [{"status": UnitStatus.FAULTED}, {"status": UnitStatus.OFFLINE},
     {"status": UnitStatus.AWAITING_RESTORE}, {"stale": True}],
)
def test_route_to_unavailable_unit(changes):
    assert code(act(commands=[route("unit1", *DEMO)]), snap(unit1=changes)) is R.UNIT_UNAVAILABLE


def test_recover_requires_faulted_not_stale():
    rec = act(tool="__recover__", origin="SYSTEM", args={"unit_id": "unit1"},
              commands=[RecoverCommand(unit_id="unit1")])
    assert code(rec) is R.UNIT_UNAVAILABLE
    assert code(rec, snap(unit1={"status": UnitStatus.FAULTED, "stale": True})) is R.UNIT_UNAVAILABLE
    assert code(rec, snap(unit1={"status": UnitStatus.FAULTED})) is R.APPROVED


# --- rule 4: BATTERY_LOW (5.5, D9) ----------------------------------------------


def test_battery_boundary_and_return_to_base_exemption():
    out = act(commands=[route("unit1", *DEMO)])
    assert code(out, snap(unit1={"battery_pct": 14})) is R.BATTERY_LOW
    assert code(out, snap(unit1={"battery_pct": 15})) is R.APPROVED
    home = act(commands=[route("unit1", "A2", "A1")])
    assert code(home, snap(unit1={"battery_pct": 0, "node": "A2"})) is R.APPROVED


# --- rule 5: EDGE_LOCKED (5.2) --------------------------------------------------


def test_edge_locked_for_route_and_recover():
    assert code(act(commands=[route("unit1", *DEMO)]), with_locks(initial_snapshot(), "B2_C2")) is R.EDGE_LOCKED
    s = with_locks(snap(unit1={"status": UnitStatus.FAULTED, "node": "B2", "edge": "B2_C2",
                               "halted_edge": "B2_C2", "far_node": "C2"}), "B2_C2")
    rec = act(tool="__recover__", origin="SYSTEM", args={"unit_id": "unit1"},
              commands=[RecoverCommand(unit_id="unit1")])
    assert code(rec, s) is R.EDGE_LOCKED


# --- rule 6: EDGE_CONFLICT (5.3, D8, 5.12) --------------------------------------


def test_edge_conflict_ground_and_altitude():
    s = snap(unit2={"node": "B2", "status": UnitStatus.OFFLINE})
    assert code(act(commands=[route("unit1", *DEMO)]), s) is R.EDGE_CONFLICT
    air = snap(unit2={"node": "B2", "flight_level_ft": 300})
    assert code(act(commands=[route("unit1", *DEMO, fl=150)]), air) is R.APPROVED
    assert code(act(commands=[route("unit1", *DEMO, fl=150)]), air,
                BasePolicyGate(vertical_conflict_band_ft=150)) is R.EDGE_CONFLICT
    # A Unit on an Edge occupies only that Edge, not its endpoints.
    on_edge = snap(unit2={"node": "B2", "edge": "B2_B3"})
    assert code(act(commands=[route("unit1", *DEMO)]), on_edge) is R.APPROVED


def test_recover_far_node_conflict():
    s = snap(unit1={"status": UnitStatus.FAULTED, "node": "B2", "edge": "B2_C2",
                    "halted_edge": "B2_C2", "far_node": "C2"},
             unit2={"node": "C2"})
    rec = act(tool="__recover__", origin="SYSTEM", args={"unit_id": "unit1"},
              commands=[RecoverCommand(unit_id="unit1")])
    assert code(rec, s) is R.EDGE_CONFLICT


# --- order (5.10) ---------------------------------------------------------------


def test_first_failing_rule_wins_over_all_commands():
    s = with_locks(snap(unit1={"battery_pct": 5}, unit2={"stale": True}), "A1_A2")
    a = act(commands=[route("unit1", *DEMO), route("unit2", "A4", "A3")])
    # unit1 fails BATTERY_LOW and EDGE_LOCKED; unit2 fails UNIT_UNAVAILABLE, which is earlier.
    assert code(a, s) is R.UNIT_UNAVAILABLE
    latched = snap(unit1={"battery_pct": 5, "halt_latch": True})
    assert code(act(commands=[route("unit1", "A1", "Z9")]), latched) is R.INVALID_ACTION
    assert code(act(commands=[route("unit1", *DEMO)]), latched) is R.HALT_LATCHED


# --- domain hook (5.7, 5.8) and GATE_ERROR (5.11) -------------------------------


class _Recording(BasePolicyGate):
    def __init__(self, outcome=APPROVE, **kw):
        super().__init__(**kw)
        self.calls = 0
        self.outcome = outcome

    def check_domain_rules(self, action, world_state):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_hook_runs_only_after_core_rules_pass_and_can_only_add():
    gate = _Recording(Reject(R.BLOCK_RESERVED, "reserved"))
    assert code(act(commands=[route("unit1", "A1", "B2")]), gate=gate) is R.INVALID_ACTION
    assert gate.calls == 0
    assert code(act(commands=[route("unit1", *DEMO)]), gate=gate) is R.BLOCK_RESERVED
    assert gate.calls == 1


@pytest.mark.parametrize("bad", [RuntimeError("boom"), "not an outcome"])
def test_hook_errors_fail_closed(bad):
    gate = _Recording(bad) if isinstance(bad, Exception) else _Recording()
    if not isinstance(bad, Exception):
        gate.outcome = bad
    r = gate.validate_action(act(), initial_snapshot())
    assert not r.approved and r.reason_code is R.GATE_ERROR and r.message


def test_reject_refuses_approved_code():
    with pytest.raises(ValueError):
        Reject(R.APPROVED, "no")


# --- HALT path (5.13, 5.14) -----------------------------------------------------


def halt(unit="unit1", origin="SYSTEM", commands=None):
    return act(tool="__halt__", origin=origin, args={"unit_id": unit},
               commands=commands if commands is not None else [HaltCommand(unit_id=unit)])


def test_halt_approved_in_any_state_without_hook():
    gate = _Recording(Reject(R.BINGO_FUEL, "no"))
    worst = with_locks(
        snap(unit1={"status": UnitStatus.OFFLINE, "stale": True, "halt_latch": True,
                    "battery_pct": 0, "node": "B2", "edge": "B2_C2"},
             unit2={"node": "C2"}),
        "B2_C2",
    )
    for s in (initial_snapshot(), worst):
        assert gate.validate_action(halt(), s).reason_code is R.APPROVED
    assert gate.calls == 0


@pytest.mark.parametrize(
    "action",
    [halt(unit="unit9", commands=[HaltCommand(unit_id="unit9")]), halt(origin="AGENT"),
     halt(commands=[]), halt(commands=[HaltCommand(unit_id="unit2")])],
)
def test_malformed_halt_rejected(action):
    gate = _Recording()
    assert code(action, gate=gate) is R.INVALID_ACTION
    assert gate.calls == 0


# --- subclass guard (steering Rule 4) -------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["validate_action", "_result", "_decide_halt", "_rule_invalid_action", "_rule_halt_latched",
     "_rule_unit_unavailable", "_rule_battery_low", "_rule_edge_locked", "_rule_edge_conflict",
     "__init_subclass__"],
)
def test_subclass_override_raises(name):
    with pytest.raises(TypeError, match=name):
        type("Bad", (BasePolicyGate,), {name: lambda *a, **k: None})


def test_override_through_intermediate_class_raises():
    class Middle(BasePolicyGate):
        pass

    with pytest.raises(TypeError):
        class Leaf(Middle):  # noqa: F841
            def _rule_edge_locked(self, action, s):
                return APPROVE
