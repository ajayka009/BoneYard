"""BasePolicyGate: the deterministic interlock every app gate inherits (Requirement 5, D7).

`validate_action` is a final template method (steering Rule 4):

1. A `__halt__` action is decided by `_decide_halt` from core rules alone; the domain hook is
   never consulted, so no subclass can block an E-Stop (5.13, 5.14).
2. Every other action runs the core rules in the fixed 5.10 order: `INVALID_ACTION`,
   `HALT_LATCHED`, `UNIT_UNAVAILABLE`, `BATTERY_LOW`, `EDGE_LOCKED`, `EDGE_CONFLICT`. The first
   failing rule decides the result. `HALT_LATCHED` runs once over every Unit the action targets;
   rules 3-6 run over each derived unit command in command order, and the first rule that fails
   for any command wins.
3. Only when all core rules pass is `check_domain_rules` called (5.7). Subclasses override only
   that hook and may only add rejections.
4. Any exception, in a core rule or in the hook, yields `GATE_ERROR` (5.11).

The gate holds no mutable state. It reads only the action, the snapshot, its constructor
settings (Vertical_Conflict_Band, optional tool registry), and the injected Clock (5.9).

`__init_subclass__` raises `TypeError` if a subclass defines `validate_action`, `_result`,
`_decide_halt`, any `@core_rule` method, or its own `__init_subclass__` (which could switch the
check off for further subclasses). The AST Boundary_Check (`GATE_OVERRIDE`) enforces the same
names statically: it reads the methods decorated `@core_rule` or `@final` in this file.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Final, Iterable, TypeVar, final

from core_engine.actions.models import (
    AuxCommand,
    HaltCommand,
    ProposedAction,
    ReasonCode,
    RecoverCommand,
    RouteCommand,
    ValidationResult,
    is_unit_command,
)
from core_engine.actions.tools import ToolRegistry
from core_engine.clock import Clock, SystemClock
from core_engine.grid import BASE_NODES, edge_id, is_adjacent, is_edge, is_node
from core_engine.world_state.models import UnitStatus, WorldSnapshot
from core_engine.world_state.predicates import (
    available,
    edge_conflict,
    occupied,
    vertical_conflict,
)

__all__ = [
    "APPROVE",
    "BATTERY_LOW_MIN_PCT",
    "BasePolicyGate",
    "EDGE_ARGS",
    "FAILED_PARTY_ARGS",
    "HALT_TOOL",
    "NODE_ARGS",
    "Reject",
    "RuleOutcome",
    "UNIT_ARGS",
    "core_rule",
]

HALT_TOOL: Final = "__halt__"
"""The E-Stop system action (25.4)."""

BATTERY_LOW_MIN_PCT: Final = 15
"""Outbound Routes need at least this battery level; exactly 15 passes (5.5, D9)."""

UNIT_ARGS: Final = frozenset({"unit_id", "from_unit", "to_unit", "relief_unit", "outgoing_unit"})
"""Tool argument names that hold a Unit ID (checked against the snapshot, 5.6)."""

FAILED_PARTY_ARGS: Final = frozenset({"from_unit", "outgoing_unit"})
"""Unit arguments naming only the failed party: exempt from `HALT_LATCHED` (5.15) and, having
no derived command, from `UNIT_UNAVAILABLE` (5.4)."""

NODE_ARGS: Final = frozenset({"destination", "node", "vertiport_id", "zone_id", "sector_id"})
"""Tool argument names that hold a Node (or Sector Node) name."""

EDGE_ARGS: Final = frozenset({"edge_id"})
"""Tool argument names that hold an Edge_ID."""

ROUTE_ARGS: Final = frozenset({"route"})
"""Tool argument names that hold a list of Nodes."""


# --- rule outcomes -------------------------------------------------------------


@dataclass(frozen=True)
class RuleOutcome:
    """The result of one rule or of the domain hook: approve, or reject with one code."""

    reason_code: ReasonCode = ReasonCode.APPROVED
    message: str = "Approved"

    def __post_init__(self) -> None:
        if not isinstance(self.reason_code, ReasonCode):
            object.__setattr__(self, "reason_code", ReasonCode(self.reason_code))
        if not self.message:
            raise ValueError("a rule outcome needs a non-empty message")

    @property
    def rejected(self) -> bool:
        return self.reason_code is not ReasonCode.APPROVED


APPROVE: Final = RuleOutcome()


def Reject(code: ReasonCode | str, message: str) -> RuleOutcome:  # noqa: N802 - reads as a value
    """A rejection with `code` (never `APPROVED`) and a non-empty message."""
    outcome = RuleOutcome(ReasonCode(code), message)
    if not outcome.rejected:
        raise ValueError("Reject() needs a reason code other than APPROVED")
    return outcome


_F = TypeVar("_F", bound=Callable[..., Any])


def core_rule(fn: _F) -> _F:
    """Mark a `BasePolicyGate` method as a core rule. Subclasses may not define the name
    (runtime `__init_subclass__` guard and the Boundary_Check `GATE_OVERRIDE` rule)."""
    fn.__core_rule__ = True  # type: ignore[attr-defined]
    return fn


# --- helpers -------------------------------------------------------------------


def _route_commands(action: ProposedAction) -> list[RouteCommand]:
    return [c for c in action.commands if isinstance(c, RouteCommand)]


def _route_edges(waypoints: Iterable[str]) -> list[str]:
    w = tuple(waypoints)
    return [edge_id(a, b) for a, b in zip(w, w[1:]) if is_adjacent(a, b)]  # type: ignore[arg-type]


def _targeted_units(action: ProposedAction) -> list[str]:
    """Units an action targets under 5.15: receivers of `ROUTE`, `RECOVER`, or `AUX_ACTION`, and
    every Unit argument except the failed party. Order is first appearance, for stable messages."""
    out: list[str] = []
    for c in action.commands:
        if isinstance(c, (RouteCommand, RecoverCommand, AuxCommand)) and c.unit_id not in out:
            out.append(c.unit_id)
    for key in sorted(UNIT_ARGS - FAILED_PARTY_ARGS):
        v = action.args.get(key)
        if isinstance(v, str) and v not in out:
            out.append(v)
    return out


# --- the gate ------------------------------------------------------------------


class BasePolicyGate:
    """Core-rule Policy_Gate. Subclass it and override only `check_domain_rules`."""

    # Filled in after the class body: every name a subclass may not define.
    _CORE_RULE_NAMES: ClassVar[frozenset[str]] = frozenset()
    _CORE_RULES: ClassVar[tuple[Callable[..., RuleOutcome], ...]] = ()

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        vertical_conflict_band_ft: int = 0,
        registry: ToolRegistry | None = None,
    ) -> None:
        if isinstance(vertical_conflict_band_ft, bool) or not isinstance(
            vertical_conflict_band_ft, int
        ):
            raise TypeError("vertical_conflict_band_ft must be an integer")
        if not 0 <= vertical_conflict_band_ft <= 1_000:
            raise ValueError("vertical_conflict_band_ft must be 0..1000")
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._band = vertical_conflict_band_ft
        self._registry = registry

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        forbidden = sorted(n for n in cls.__dict__ if n in BasePolicyGate._CORE_RULE_NAMES)
        if forbidden:
            raise TypeError(
                f"{cls.__qualname__} may not define {', '.join(forbidden)}: Policy_Gate "
                "subclasses override only check_domain_rules (steering Rule 4)"
            )

    # --- read-only accessors for subclasses ---------------------------------

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def vertical_conflict_band_ft(self) -> int:
        return self._band

    # --- template method -----------------------------------------------------

    @final
    def validate_action(
        self, tool_call: ProposedAction, world_state: WorldSnapshot
    ) -> ValidationResult:
        """Return exactly one Validation_Result for `tool_call` against `world_state` (5.1)."""
        try:
            if tool_call.tool == HALT_TOOL:  # E-Stop: core rules alone, hook never consulted
                return self._decide_halt(tool_call, world_state)
            for rule in self._CORE_RULES:  # fixed order (5.10)
                outcome = rule(self, tool_call, world_state)
                if outcome.rejected:
                    return self._result(tool_call, outcome)
            outcome = self.check_domain_rules(tool_call, world_state)  # only if core passed
            if not isinstance(outcome, RuleOutcome):
                raise TypeError(
                    f"check_domain_rules returned {type(outcome).__name__}, not RuleOutcome"
                )
            return self._result(tool_call, outcome)
        except Exception as exc:  # 5.11: fail closed
            return self._result(
                tool_call, RuleOutcome(ReasonCode.GATE_ERROR, f"{type(exc).__name__}: {exc}")
            )

    def check_domain_rules(
        self, action: ProposedAction, world_state: WorldSnapshot
    ) -> RuleOutcome:
        """The only overridable hook. Called only when every core rule passed; return
        `APPROVE` or a `Reject(...)`."""
        return APPROVE

    @final
    def _result(self, action: ProposedAction, outcome: RuleOutcome) -> ValidationResult:
        try:
            digest = action.digest()
        except Exception:  # an undigestable action can never match at the publisher
            digest = "undigestable"
        return ValidationResult(
            approved=not outcome.rejected,
            reason_code=outcome.reason_code,
            message=outcome.message or outcome.reason_code.value,
            action_id=action.action_id,
            action_digest=digest,
        )

    @final
    def _decide_halt(self, action: ProposedAction, world_state: WorldSnapshot) -> ValidationResult:
        """Approve a well-formed `HALT` for any known Unit, whatever its state (5.13).

        Well-formed: `origin=SYSTEM`, arguments exactly `{"unit_id": <str>}`, and exactly one
        derived `HALT` command for that Unit. Reads nothing but the Unit IDs of the snapshot.
        """
        unit = action.args.get("unit_id")
        if action.origin != "SYSTEM":
            return self._result(
                action, Reject(ReasonCode.INVALID_ACTION, "HALT is accepted only from the system")
            )
        if set(action.args) != {"unit_id"} or not isinstance(unit, str):
            return self._result(
                action, Reject(ReasonCode.INVALID_ACTION, "HALT needs exactly a unit_id argument")
            )
        if unit not in world_state.units:
            return self._result(
                action, Reject(ReasonCode.INVALID_ACTION, f"HALT names unknown Unit {unit!r}")
            )
        if len(action.commands) != 1 or action.commands[0] != HaltCommand(unit_id=unit):
            return self._result(
                action,
                Reject(ReasonCode.INVALID_ACTION, f"HALT must carry one HALT command for {unit}"),
            )
        return self._result(action, RuleOutcome(ReasonCode.APPROVED, f"HALT approved for {unit}"))

    # --- core rules (5.10 order) ----------------------------------------------

    @core_rule
    def _rule_invalid_action(self, action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
        """Rule 1, `INVALID_ACTION` (3.5, 5.6)."""
        bad = ReasonCode.INVALID_ACTION
        tool = action.tool
        system_tool = tool.startswith("__") and tool.endswith("__")
        if self._registry is not None:
            spec = self._registry.get(tool)
            if spec is None:
                return Reject(bad, f"Tool {tool!r} is not registered")
            system_tool = spec.system
        if system_tool and action.origin != "SYSTEM":
            return Reject(bad, f"System action {tool!r} is accepted only from the system")
        if action.parsed_args is None:
            return Reject(bad, f"Arguments of {tool!r} fail its schema or the tool is unknown")

        for key, value in action.args.items():
            if key in UNIT_ARGS and not (isinstance(value, str) and value in s.units):
                return Reject(bad, f"{key} {value!r} is not a Unit in the World_State_Graph")
            if key in NODE_ARGS and not is_node(value):
                return Reject(bad, f"{key} {value!r} is not a Grid Node")
            if key in EDGE_ARGS and not is_edge(value):
                return Reject(bad, f"{key} {value!r} is not a Grid Edge_ID")
            if key in ROUTE_ARGS:
                if not isinstance(value, list | tuple) or not all(is_node(n) for n in value):
                    return Reject(bad, f"{key} {value!r} contains entries that are not Grid Nodes")

        for c in action.commands:
            if isinstance(c, HaltCommand):
                return Reject(bad, "Only the E-Stop system action may send HALT")
            if not is_unit_command(c):
                continue  # sector commands: the model already restricts sector and command
            if c.unit_id not in s.units:  # type: ignore[union-attr]
                return Reject(bad, f"Command targets unknown Unit {c.unit_id!r}")  # type: ignore[union-attr]
            if isinstance(c, RouteCommand):
                wp = c.waypoints
                off = [n for n in wp if not is_node(n)]
                if off:
                    return Reject(bad, f"Route waypoints {off} are not Grid Nodes")
                here = s.units[c.unit_id].node  # type: ignore[index]
                if wp[0] != here:
                    return Reject(
                        bad, f"Route for {c.unit_id} starts at {wp[0]}, but the Unit is at {here}"
                    )
                for a, b in zip(wp, wp[1:]):
                    if not is_adjacent(a, b):
                        return Reject(bad, f"Route waypoints {a} and {b} are not adjacent")
        return APPROVE

    @core_rule
    def _rule_halt_latched(self, action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
        """Rule 2, `HALT_LATCHED`: once per action over every targeted Unit (5.15)."""
        for u in _targeted_units(action):
            unit = s.units.get(u)  # type: ignore[call-overload]
            if unit is not None and unit.halt_latch:
                return Reject(
                    ReasonCode.HALT_LATCHED, f"{u} is halt-latched; an Operator must release it"
                )
        return APPROVE

    @core_rule
    def _rule_unit_unavailable(self, action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
        """Rule 3, `UNIT_UNAVAILABLE` (5.4). Failed parties get no command, so are exempt."""
        for c in action.commands:
            if isinstance(c, (RouteCommand, AuxCommand)):
                u = s.units[c.unit_id]  # type: ignore[index]
                if not available(u):
                    why = "Stale" if u.stale else ("halt-latched" if u.halt_latch else u.status)
                    return Reject(
                        ReasonCode.UNIT_UNAVAILABLE, f"{c.unit_id} is not available ({why})"
                    )
            elif isinstance(c, RecoverCommand):
                u = s.units[c.unit_id]  # type: ignore[index]
                if u.status is not UnitStatus.FAULTED or u.stale:
                    why = "Stale" if u.stale else f"{u.status}, not FAULTED"
                    return Reject(
                        ReasonCode.UNIT_UNAVAILABLE, f"RECOVER needs a FAULTED Unit: {c.unit_id} is {why}"
                    )
        return APPROVE

    @core_rule
    def _rule_battery_low(self, action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
        """Rule 4, `BATTERY_LOW`: outbound Routes need ≥ 15%; Return_To_Base_Routes exempt (5.5)."""
        for c in _route_commands(action):
            u = s.units[c.unit_id]  # type: ignore[index]
            if c.waypoints[-1] not in BASE_NODES and u.battery_pct < BATTERY_LOW_MIN_PCT:
                return Reject(
                    ReasonCode.BATTERY_LOW,
                    f"{c.unit_id} battery {u.battery_pct}% is below {BATTERY_LOW_MIN_PCT}% "
                    "for an outbound Route",
                )
        return APPROVE

    @core_rule
    def _rule_edge_locked(self, action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
        """Rule 5, `EDGE_LOCKED` (5.2)."""
        for c in action.commands:
            if isinstance(c, RouteCommand):
                locked = [e for e in _route_edges(c.waypoints) if e in s.locked_edges]
                if locked:
                    return Reject(
                        ReasonCode.EDGE_LOCKED, f"Route for {c.unit_id} crosses Locked_Edge {locked[0]}"
                    )
            elif isinstance(c, RecoverCommand):
                u = s.units[c.unit_id]  # type: ignore[index]
                if u.halted_edge is not None and u.halted_edge in s.locked_edges:
                    return Reject(
                        ReasonCode.EDGE_LOCKED,
                        f"{c.unit_id} is halted on {u.halted_edge}, which is still locked",
                    )
        return APPROVE

    @core_rule
    def _rule_edge_conflict(self, action: ProposedAction, s: WorldSnapshot) -> RuleOutcome:
        """Rule 6, `EDGE_CONFLICT`, altitude-aware (5.3, D8)."""
        band = self._band
        for c in action.commands:
            if isinstance(c, RouteCommand):
                if edge_conflict(c.unit_id, c.waypoints, c.flight_level_ft, s, band):  # type: ignore[arg-type]
                    return Reject(
                        ReasonCode.EDGE_CONFLICT,
                        f"Route for {c.unit_id} shares a Node or Edge with another Unit "
                        "in Vertical_Conflict",
                    )
            elif isinstance(c, RecoverCommand):
                u = s.units[c.unit_id]  # type: ignore[index]
                if u.far_node is None:
                    continue
                for o in s.units.values():
                    if (
                        o.unit_id != u.unit_id
                        and u.far_node in occupied(o)
                        and vertical_conflict(u.flight_level_ft, o.flight_level_ft, band)
                    ):
                        return Reject(
                            ReasonCode.EDGE_CONFLICT,
                            f"Far Node {u.far_node} of {c.unit_id} is Occupied by {o.unit_id}",
                        )
        return APPROVE


BasePolicyGate._CORE_RULES = (
    BasePolicyGate._rule_invalid_action,
    BasePolicyGate._rule_halt_latched,
    BasePolicyGate._rule_unit_unavailable,
    BasePolicyGate._rule_battery_low,
    BasePolicyGate._rule_edge_locked,
    BasePolicyGate._rule_edge_conflict,
)
BasePolicyGate._CORE_RULE_NAMES = frozenset(
    {"validate_action", "_result", "_decide_halt", "_CORE_RULES", "_CORE_RULE_NAMES",
     "__init_subclass__"}
    | {n for n, v in vars(BasePolicyGate).items() if getattr(v, "__core_rule__", False)}
)
