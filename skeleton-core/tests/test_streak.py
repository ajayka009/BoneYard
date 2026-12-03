"""Unit tests for the pure Rejection_Streak ledger (task 7.4, Requirement 4.5)."""
from __future__ import annotations

from core_engine.agent.streak import (
    ESCALATION_STREAK,
    add_approval,
    add_rejection,
    add_retry,
    anchor_index,
    escalates,
    rejection_streak,
)


def test_empty_ledger_has_no_streak() -> None:
    assert rejection_streak(()) == 0 and anchor_index(()) == -1 and not escalates(())


def test_rejections_without_anchor_all_count() -> None:
    log = add_rejection(add_rejection((), "GATE", 1.0), "GATE", 2.0)
    assert rejection_streak(log) == 2
    log = add_rejection(log, "GATE", 3.0)
    assert rejection_streak(log) == ESCALATION_STREAK and escalates(log)


def test_approval_resets_the_streak() -> None:
    log = add_rejection(add_rejection((), "GATE", 1.0), "GATE", 2.0)
    log = add_approval(log, "a1", True, 3.0)
    assert rejection_streak(log) == 0
    assert rejection_streak(add_rejection(log, "GATE", 4.0)) == 1


def test_cmd_rejected_answers_the_approval_and_moves_the_anchor_back() -> None:
    log = add_rejection((), "GATE", 1.0)
    log = add_approval(log, "a1", True, 2.0)
    log = add_rejection(log, "GATE", 3.0)
    assert rejection_streak(log) == 1
    log = add_rejection(log, "CMD_REJECTED", 4.0, answers="a1")
    approval = next(e for e in log if e.kind == "APPROVAL")
    assert approval.answered is True
    # anchor is gone, so every rejection in the ledger counts: GATE, GATE, CMD_REJECTED
    assert rejection_streak(log) == 3 and escalates(log)
    assert log[-1].source == "CMD_REJECTED" and log[-1].action_id == "a1"


def test_older_unanswered_approval_becomes_the_anchor() -> None:
    log = add_approval((), "a1", False, 1.0)  # no commands, can never be answered
    log = add_rejection(log, "GATE", 2.0)
    log = add_approval(log, "a2", True, 3.0)
    log = add_rejection(log, "CMD_REJECTED", 4.0, answers="a2")
    assert anchor_index(log) == 0 and rejection_streak(log) == 2


def test_retry_prunes_and_resets() -> None:
    log = add_rejection(add_rejection(add_rejection((), "GATE", 1.0), "GATE", 2.0), "GATE", 3.0)
    log = add_retry(log, 4.0)
    assert len(log) == 1 and log[0].kind == "RETRY" and rejection_streak(log) == 0
    assert rejection_streak(add_rejection(log, "GATE", 5.0)) == 1
