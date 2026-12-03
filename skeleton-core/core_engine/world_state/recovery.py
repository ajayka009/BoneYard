"""Pure recovery-blocking predicate shared by the World_State_Graph and the RecoveryCoordinator
(Requirements 10.3, 10.9, 10.15; design "RecoveryCoordinator").

`recovery_block(units, unit_id, band)` answers: what currently stops an automatic `RECOVER` for
the `FAULTED` Unit `unit_id`? The causes are:

- `BLOCKED_FAR_NODE`: another Unit Occupies the far Node of the halted Edge and is in
  Vertical_Conflict with the faulted Unit's current Flight_Level (the same test as core rule
  `EDGE_CONFLICT` for `RECOVER`, 5.3);
- `HALT_LATCHED`: the faulted Unit's Halt_Latch is set (10.15).

The `ClearObstacle` mutation uses it to decide, against the snapshot that removed the lock,
between recording a Recovery_Pending and leaving the Unit for the coordinator to recover; the
coordinator uses it to keep the record current and to know when to submit the `RECOVER`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from core_engine.world_state.models import RecoveryCause, UnitState, UnitStatus
from core_engine.world_state.predicates import occupied, vertical_conflict

__all__ = ["RecoveryBlock", "recovery_block"]


@dataclass(frozen=True)
class RecoveryBlock:
    """What blocks a recovery now. `causes` is empty when nothing does."""

    far_node: str
    causes: frozenset[RecoveryCause]
    blocking_unit: str | None = None
    blocking_status: UnitStatus | None = None

    @property
    def blocked(self) -> bool:
        return bool(self.causes)


def recovery_block(units: Mapping[str, UnitState], unit_id: str, band: int) -> RecoveryBlock | None:
    """The current block for `unit_id`, or None when the Unit is not a `FAULTED` Unit with a
    halted Edge and a far Node (nothing to recover)."""
    u = units.get(unit_id)
    if u is None or u.status is not UnitStatus.FAULTED or u.halted_edge is None or u.far_node is None:
        return None
    causes: set[RecoveryCause] = set()
    blocker: UnitState | None = None
    for other in sorted(units.values(), key=lambda o: o.unit_id):
        if other.unit_id == unit_id:
            continue
        if u.far_node in occupied(other) and vertical_conflict(
            u.flight_level_ft, other.flight_level_ft, band
        ):
            blocker = other
            causes.add(RecoveryCause.BLOCKED_FAR_NODE)
            break
    if u.halt_latch:
        causes.add(RecoveryCause.HALT_LATCHED)
    return RecoveryBlock(
        far_node=u.far_node,
        causes=frozenset(causes),
        blocking_unit=blocker.unit_id if blocker is not None else None,
        blocking_status=blocker.status if blocker is not None else None,
    )
