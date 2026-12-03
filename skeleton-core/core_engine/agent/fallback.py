"""Scripted_Fallback_Policy protocol and the Foreman agent mode (design "CycleRunner limits and
agent mode", "Scripted_Fallback_Policy versus ScriptedChatModel"; Requirements 26.6-26.9, 26.11).

An Active_App registers a deterministic, LLM-free `ScriptedFallbackPolicy` through
`AppPlugin.scripted_fallback_policy()`. When the CycleRunner's `AgentMode` is
`SCRIPTED_FALLBACK`, the Foreman's `propose` node calls `policy.propose(trigger, snapshot,
results)` instead of the LLM: no LLM request is sent and no tokens are counted. The proposed
Tool_Calls go through the same `gate_and_execute` node as LLM Tool_Calls, so every one passes the
Policy_Gate and the Command_Publisher (26.9). System actions (`__halt__`, `__recover__`, ...) are
rejected by the gate for agent-origin calls, so the policy cannot use them.

Mode rules, applied by the CycleRunner:

- `SIM` with no LLM configured: start in `SCRIPTED_FALLBACK` (26.6).
- `SIM`, Run_Token_Budget exhausted: switch to `SCRIPTED_FALLBACK` for the rest of the run and
  re-run the ended cycle's Concerned_Incident (26.6).
- `HARDWARE`: never fall back. No LLM configured ends each cycle `AGENT_TIMEOUT` /
  `NO_LLM_CONFIGURED`; an exhausted budget ends it `AGENT_TIMEOUT` / `BUDGET_EXHAUSTED` (26.7).

Every switch is reported as an `EngineStatus` (`agent_mode`, reason) for the Dashboard's
`engine_status` message and "Scripted fallback active" banner (26.11).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from core_engine.actions.models import ToolCall
from core_engine.world_state.models import WorldSnapshot
from core_engine.world_state.reducer import Trigger

if TYPE_CHECKING:
    from core_engine.agent.graph import ToolResult

__all__ = [
    "AgentMode",
    "EngineStatus",
    "ModeReason",
    "ScriptedFallbackPolicy",
    "ToolCallSpec",
    "as_tool_call_spec",
    "initial_agent_mode",
]


class AgentMode(StrEnum):
    LLM = "LLM"
    SCRIPTED_FALLBACK = "SCRIPTED_FALLBACK"


class ModeReason(StrEnum):
    """Why the agent is in its current mode."""

    LLM_CONFIGURED = "LLM_CONFIGURED"
    NO_LLM_CONFIGURED = "NO_LLM_CONFIGURED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"


@dataclass(frozen=True)
class EngineStatus:
    """The `engine_status` payload broadcast to every Dashboard session (26.11).

    `llm_provider` and `llm_model` name the configured LLM (Requirement 30.4). They are set only
    in `LLM` mode with a chat model, and are None in fallback mode. They never hold a credential.
    """

    agent_mode: AgentMode
    reason: ModeReason
    at: float
    llm_provider: str | None = None
    llm_model: str | None = None

    def to_message(self) -> dict[str, str]:
        return {"agent_mode": str(self.agent_mode), "reason": str(self.reason)}


@dataclass(frozen=True)
class ToolCallSpec:
    """One Tool_Call proposed by a Scripted_Fallback_Policy: a tool name and its arguments."""

    tool: str
    args: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class ScriptedFallbackPolicy(Protocol):
    """Deterministic, LLM-free Foreman policy registered by an Active_App.

    `propose` is called on each round of a cycle with the trigger, the cycle-start snapshot,
    and the tool results of this cycle so far (empty on the first round). It must be a pure
    function of its inputs: identical inputs give identical Tool_Call sequences (26.9). An
    empty list ends the cycle.
    """

    def propose(
        self, trigger: Trigger, snapshot: WorldSnapshot, results: tuple[ToolResult, ...]
    ) -> Sequence[ToolCallSpec]: ...


def as_tool_call_spec(item: Any) -> ToolCallSpec:
    """Normalize a policy proposal: a `ToolCallSpec`, a core `ToolCall`, or a `(tool, args)`
    pair. Raises `TypeError` for anything else."""
    if isinstance(item, ToolCallSpec):
        return item
    if isinstance(item, ToolCall):
        return ToolCallSpec(item.tool, dict(item.args))
    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str) and isinstance(item[1], Mapping):
        return ToolCallSpec(item[0], dict(item[1]))
    raise TypeError(f"unsupported fallback proposal {item!r}")


def initial_agent_mode(*, fallback_enabled: bool, llm_configured: bool) -> tuple[AgentMode, ModeReason]:
    """The mode a run starts in. `fallback_enabled` is true only in `SIM` with a registered
    policy; `HARDWARE` stays in `LLM` mode even with no model (26.7)."""
    if llm_configured:
        return AgentMode.LLM, ModeReason.LLM_CONFIGURED
    if fallback_enabled:
        return AgentMode.SCRIPTED_FALLBACK, ModeReason.NO_LLM_CONFIGURED
    return AgentMode.LLM, ModeReason.NO_LLM_CONFIGURED
