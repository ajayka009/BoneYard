"""Rejection_Streak ledger (Requirement 4.5, glossary Rejection_Streak, design "Rejection_Streak").

Each Incident carries `streak_log`, a tuple of `StreakEntry` items in arrival order:

- `APPROVAL(action_id, has_commands)`: an approved Tool_Call for the Incident.
- `REJECTION(source)`: a Policy_Gate rejection (`GATE`) of a Tool_Call for the Incident, or a
  `CMD_REJECTED` (`CMD_REJECTED`) for a command of an approved Tool_Call for the Incident. A
  `CMD_REJECTED` also marks the APPROVAL of the action it answers as `answered`.
- `RETRY`: a successful Incident_Retry (24.1). Entries before the latest RETRY are pruned.

The anchor is the latest RETRY or APPROVAL that is not marked answered. The Rejection_Streak is
the number of REJECTION entries after the anchor (all of them when there is no anchor).

Every function here is pure: it takes a ledger and returns a new one. The World_State_Graph
applies them inside one transaction (`RecordStreak` mutation, Incident_Retry in task 11.5).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, Literal

from core_engine.world_state.models import StreakEntry

__all__ = [
    "ESCALATION_STREAK",
    "Ledger",
    "RejectionSource",
    "add_approval",
    "add_rejection",
    "add_retry",
    "anchor_index",
    "escalates",
    "has_approval",
    "rejection_streak",
]

ESCALATION_STREAK: Final = 3  # Requirement 4.5

Ledger = tuple[StreakEntry, ...]
RejectionSource = Literal["GATE", "CMD_REJECTED"]


def add_approval(log: Sequence[StreakEntry], action_id: str, has_commands: bool, at: float) -> Ledger:
    """Append `APPROVAL(action_id, has_commands)`."""
    return (*log, StreakEntry(kind="APPROVAL", action_id=action_id, has_commands=has_commands, at=at))


def add_rejection(
    log: Sequence[StreakEntry],
    source: RejectionSource,
    at: float,
    *,
    answers: str | None = None,
) -> Ledger:
    """Append `REJECTION(source)`. With `answers`, every APPROVAL of that action id is marked
    answered first, so it no longer anchors the streak (a `CMD_REJECTED`)."""
    entries = list(log)
    if answers is not None:
        entries = [
            e.model_copy(update={"answered": True})
            if e.kind == "APPROVAL" and e.action_id == answers and not e.answered
            else e
            for e in entries
        ]
    entries.append(StreakEntry(kind="REJECTION", source=source, action_id=answers, at=at))
    return tuple(entries)


def add_retry(log: Sequence[StreakEntry], at: float) -> Ledger:
    """Record a successful Incident_Retry: the streak restarts at 0 and older entries are pruned."""
    return (StreakEntry(kind="RETRY", at=at),)


def has_approval(log: Sequence[StreakEntry], action_id: str) -> bool:
    return any(e.kind == "APPROVAL" and e.action_id == action_id for e in log)


def anchor_index(log: Sequence[StreakEntry]) -> int:
    """Index of the latest RETRY or unanswered APPROVAL, or -1 when there is none."""
    for k in range(len(log) - 1, -1, -1):
        e = log[k]
        if e.kind == "RETRY" or (e.kind == "APPROVAL" and not e.answered):
            return k
    return -1


def rejection_streak(log: Sequence[StreakEntry]) -> int:
    """Number of REJECTION entries after the anchor."""
    start = anchor_index(log) + 1
    return sum(1 for e in log[start:] if e.kind == "REJECTION")


def escalates(log: Sequence[StreakEntry]) -> bool:
    """True when the Rejection_Streak has reached `ESCALATION_STREAK`."""
    return rejection_streak(log) >= ESCALATION_STREAK
