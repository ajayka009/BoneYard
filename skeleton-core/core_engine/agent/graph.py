"""Foreman reasoning-cycle graph pieces (design "Foreman_Agent state machine", "LangGraph
realization"; Requirements 4.2-4.6, 4.8, 4.12).

The graph is a custom LangGraph `StateGraph`, not the prebuilt ReAct agent, so that every Tool_Call
passes through a mandatory `gate_and_execute` node (resolve -> `ApplyApprovedAction` -> publish)
before anything reaches a `.../cmd` topic:

    prepare -> propose -> route_after_propose -+-> gate_and_execute -> route_after_tools -+-> propose
                                               |                                          +-> escalate -> finish
                                               +-> finish                                 +-> finish

This module holds the data types shared by the graph and its callers:

- `CycleState`: the LangGraph state of one cycle.
- `ToolResult`: the tool result returned to the model for one Tool_Call.
- `TraceItem` / `TraceSink`: Dashboard trace items (model text, Tool_Call, Validation_Result).
- `CycleContext` / `current_cycle()`: the trigger, cycle-start snapshot, Concerned_Incident, and
  tool results of the running `propose` step. Deterministic stand-ins for the LLM (the testkit's
  `ScriptedChatModel`) read it; it never affects gating.
- `StreakRecorder`: where the graph records approvals and rejections for an Incident and asks
  whether the Rejection_Streak has reached 3 (4.5). `LedgerStreak` keeps it in the Incident's
  snapshot ledger (`core_engine.agent.streak`), so it spans cycles and `CMD_REJECTED` events.
- `CancelToken`: lets the CycleRunner end a cycle (reset, Incident_Cancel) without publishing.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypedDict

from langchain_core.messages import BaseMessage

from core_engine.actions.models import ReasonCode
from core_engine.agent.streak import ESCALATION_STREAK, RejectionSource, rejection_streak
from core_engine.world_state.graph import RecordStreak
from core_engine.world_state.models import AgentTimeoutCause, WorldSnapshot
from core_engine.world_state.reducer import Trigger

__all__ = [
    "CancelToken",
    "CycleContext",
    "CycleEnd",
    "CycleOutcome",
    "CycleState",
    "ESCALATION_STREAK",
    "LedgerStreak",
    "StreakRecorder",
    "ToolResult",
    "TraceItem",
    "TraceSink",
    "current_cycle",
]


@dataclass(frozen=True)
class ToolResult:
    """The answer to one Tool_Call, returned to the model as a `ToolMessage`.

    `reason_code` is `APPROVED`, a gate rejection code, `NO_ROUTE`, `PUBLISH_FAILED`,
    `HALT_LATCHED`, or `GATE_ERROR`. `content` is the read result of an approved read-only tool
    (for example the snapshot JSON of `get_world_state`), else None.
    """

    call_id: str
    tool: str
    args: Mapping[str, Any]
    reason_code: ReasonCode
    message: str
    action_id: str | None = None
    command_ids: tuple[str, ...] = ()
    content: str | None = None

    @property
    def approved(self) -> bool:
        return self.reason_code is ReasonCode.APPROVED

    @property
    def rejected(self) -> bool:
        """True for outcomes that count toward the Rejection_Streak: Policy_Gate rejections
        (including `GATE_ERROR`). `NO_ROUTE` is answered without the gate (3.4), and
        `PUBLISH_FAILED` / `HALT_LATCHED` follow an approval, so they do not count."""
        return self.reason_code not in (
            ReasonCode.APPROVED,
            ReasonCode.NO_ROUTE,
            ReasonCode.PUBLISH_FAILED,
            ReasonCode.HALT_LATCHED,
        )


TraceKind = Literal["model_text", "tool_call", "validation_result", "tool_result", "cycle_end"]


@dataclass(frozen=True)
class TraceItem:
    """One Dashboard trace entry (13.3), emitted in order."""

    kind: TraceKind
    at: float
    incident_id: str | None
    data: Mapping[str, Any]


TraceSink = Callable[[TraceItem], None]


@dataclass(frozen=True)
class CycleContext:
    """What the running `propose` step is reasoning about."""

    trigger: Trigger
    snapshot: WorldSnapshot  # the cycle-start snapshot (4.1)
    incident_id: str | None
    results: tuple[ToolResult, ...] = ()
    round: int = 0  # 0 for the first model request of the cycle


_CYCLE: contextvars.ContextVar[CycleContext | None] = contextvars.ContextVar(
    "boneyard_foreman_cycle", default=None
)


def current_cycle() -> CycleContext | None:
    """The `CycleContext` of the model request being made in this task, or None."""
    return _CYCLE.get()


def _set_cycle(ctx: CycleContext | None) -> contextvars.Token[CycleContext | None]:
    return _CYCLE.set(ctx)


def _reset_cycle(token: contextvars.Token[CycleContext | None]) -> None:
    _CYCLE.reset(token)


class StreakRecorder(Protocol):
    """Rejection_Streak bookkeeping used by `gate_and_execute` (4.5)."""

    async def record_approval(self, incident_id: str, action_id: str, has_commands: bool) -> None: ...

    async def record_rejection(self, incident_id: str, source: RejectionSource) -> None: ...

    def streak(self, incident_id: str) -> int: ...


class _LedgerWorld(Protocol):
    def current(self) -> WorldSnapshot: ...

    async def submit(self, m: Any) -> Any: ...


_MAX_TRACKED_APPROVALS = 4096


class LedgerStreak:
    """The snapshot-backed Rejection_Streak (4.5): every entry is a `RecordStreak` mutation on
    the Incident's `streak_log`, so the streak survives cycle boundaries and also counts
    `CMD_REJECTED` events that arrive between cycles. The World_State_Graph sets
    `NEEDS_OPERATOR` in the same update that brings the streak to 3.

    It also remembers which approved Tool_Calls it recorded (action id -> Incident), so the
    CycleRunner can tell a `CMD_REJECTED` for a Tool_Call's command (counted) from one for a
    system action such as `RECOVER` (not counted).
    """

    def __init__(self, world: _LedgerWorld) -> None:
        self._world = world
        self._approved: OrderedDict[str, str] = OrderedDict()

    async def record_approval(self, incident_id: str, action_id: str, has_commands: bool) -> None:
        self._approved[action_id] = incident_id
        while len(self._approved) > _MAX_TRACKED_APPROVALS:
            self._approved.popitem(last=False)
        await self._world.submit(
            RecordStreak(incident_id, "APPROVAL", action_id=action_id, has_commands=has_commands)
        )

    async def record_rejection(
        self, incident_id: str, source: RejectionSource, *, action_id: str | None = None
    ) -> None:
        await self._world.submit(RecordStreak(incident_id, "REJECTION", action_id=action_id, source=source))

    def streak(self, incident_id: str) -> int:
        incident = self._world.current().incidents.get(incident_id)
        return rejection_streak(incident.streak_log) if incident is not None else 0

    def approved_incident(self, action_id: str) -> str | None:
        """The Incident an approved Tool_Call `action_id` was recorded for, or None."""
        return self._approved.get(action_id)

    def clear(self) -> None:
        self._approved.clear()


class CancelToken:
    """Set by the CycleRunner to end a cycle without publishing its pending commands (12.7,
    24.6). The graph checks it before each Tool_Call, before each publish, and between rounds,
    and an in-flight model request is abandoned when it is set."""

    def __init__(self) -> None:
        self._cancelled = False
        self._event = asyncio.Event()
        self.reason: str | None = None

    def cancel(self, reason: str = "cancelled") -> None:
        if not self._cancelled:
            self.reason = reason
        self._cancelled = True
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    async def wait(self) -> None:
        await self._event.wait()


CycleEnd = Literal[
    "DONE", "ESCALATED", "AGENT_TIMEOUT", "CANCELLED", "ROUND_LIMIT", "FALLBACK_SWITCH", "POLICY_ERROR"
]


@dataclass(frozen=True)
class CycleOutcome:
    """How a reasoning cycle ended.

    - `DONE`: the model replied with no Tool_Call (4.8).
    - `ESCALATED`: the Rejection_Streak reached 3; the Incident is `NEEDS_OPERATOR` (4.5).
    - `AGENT_TIMEOUT`: LLM error, 15 s timeout, or no LLM configured; `cause` names it (4.6).
    - `CANCELLED`: the CancelToken was set; remaining Tool_Calls were not published.
    - `ROUND_LIMIT`: the per-cycle model-request bound was reached (defensive stop).
    - `FALLBACK_SWITCH`: the Run_Token_Budget was exhausted in a run that may fall back (SIM);
      no request was sent and no Incident status changed. The CycleRunner switches to the
      Scripted_Fallback_Policy and re-runs the Concerned_Incident (26.6). `cause` is
      `BUDGET_EXHAUSTED`.
    - `POLICY_ERROR`: the Scripted_Fallback_Policy raised or returned an invalid proposal; the
      cycle ends with no further Tool_Call and no Incident status change.
    """

    end: CycleEnd
    trigger: Trigger
    incident_id: str | None
    cause: AgentTimeoutCause | None = None
    results: tuple[ToolResult, ...] = ()
    llm_requests: int = 0
    detail: str = ""


class CycleState(TypedDict, total=False):
    """LangGraph state of one reasoning cycle."""

    trigger: Trigger
    snapshot: WorldSnapshot
    incident_id: str | None
    messages: list[BaseMessage]
    pending: list[dict[str, Any]]  # tool calls of the latest model reply, in order
    results: list[ToolResult]
    rounds: int
    llm_requests: int
    end: CycleEnd | None
    cause: AgentTimeoutCause | None
    detail: str
    cancel: CancelToken
    streak: StreakRecorder
    budget: Any  # core_engine.agent.budget.TokenBudget | None (26.3-26.5)
    mode: str  # core_engine.agent.fallback.AgentMode value (26.6)
    fallback_on_exhaustion: bool  # SIM: BUDGET_EXHAUSTED ends FALLBACK_SWITCH (26.6)


def _new_state(
    trigger: Trigger,
    snapshot: WorldSnapshot,
    incident_id: str | None,
    cancel: CancelToken,
    streak: StreakRecorder,
    budget: Any = None,
    mode: str = "LLM",
    fallback_on_exhaustion: bool = False,
) -> CycleState:
    return CycleState(
        cancel=cancel,
        streak=streak,
        budget=budget,
        mode=mode,
        fallback_on_exhaustion=fallback_on_exhaustion,
        trigger=trigger,
        snapshot=snapshot,
        incident_id=incident_id,
        messages=[],
        pending=[],
        results=[],
        rounds=0,
        llm_requests=0,
        end=None,
        cause=None,
        detail="",
    )
