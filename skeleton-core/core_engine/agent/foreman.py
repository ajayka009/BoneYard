"""BaseForemanAgent: the LangGraph reasoning cycle (design "Foreman_Agent state machine",
"LangGraph realization"; Requirements 4.2-4.6, 4.8, 4.12).

The graph topology is fixed by `build_graph()`, which is `@final` and guarded at runtime by
`__init_subclass__`: an app subclass cannot remove the `gate_and_execute` node that sits between
the LLM and every tool. Subclasses extend behavior only through the hooks `system_prompt()`,
`domain_tools()`, `domain_context(snapshot)`, `battery_thresholds()`, and
`focus_incident(trigger, snapshot, concerned)`.

Every Tool_Call of a model reply is handled in order by `gate_and_execute`:

1. `ActionResolver.resolve` against the current snapshot (Path_Planner routing, `NO_ROUTE`).
   A resolver exception becomes a `GATE_ERROR` tool result and nothing is published.
2. `ApplyApprovedAction(proposed, gate)`: the gate validates against the current snapshot and the
   approval's effects commit in the same transaction.
3. `CommandPublisher.publish(proposed, validation)` for approved actions. The tool result is
   `APPROVED` (with the published command ids), `PUBLISH_FAILED`, or `HALT_LATCHED`; the
   publisher submits the compensation itself.

Rejections return their reason code and message to the model and the cycle continues (4.4). When
the Concerned_Incident's Rejection_Streak reaches 3 the cycle ends and the Incident becomes
`NEEDS_OPERATOR` (4.5). An LLM error or no reply within 15 s ends the cycle with no further
publish and sets `AGENT_TIMEOUT` with cause `LLM_ERROR` or `LLM_TIMEOUT` in one update (4.6,
4.12). A reply with no Tool_Call ends the cycle (4.8).

The Rejection_Streak is the Incident's snapshot ledger (`LedgerStreak`, `core_engine.agent.streak`).
The trigger queue, stuck-Incident rule, `CMD_REJECTED` ledger entries, and `WAITING_FOR_UNIT`
check live in the CycleRunner (`core_engine.agent.cycle_runner`).

Token limits (26.3-26.5): every request is bound with `max_tokens = max_output_tokens`. When the
CycleRunner passes a `TokenBudget`, `propose` reserves the prompt upper bound plus
`max_output_tokens` before each request. A `TOKEN_CAP` refusal sends nothing and ends the cycle
with the Concerned_Incident `AGENT_TIMEOUT` / `TOKEN_CAP`; a `BUDGET_EXHAUSTED` refusal ends it
with `AGENT_TIMEOUT` / `BUDGET_EXHAUSTED`, or, when the CycleRunner allows a fallback (SIM),
with `FALLBACK_SWITCH` and no status change. Provider-reported counts are added after each reply.
The cycle rate limit is applied by the CycleRunner.

Scripted fallback (26.6-26.9): in `SCRIPTED_FALLBACK` mode `propose` calls the Active_App's
`ScriptedFallbackPolicy` (`ForemanDeps.fallback_policy`) instead of the LLM, sends no request,
and counts no tokens; its Tool_Calls take the same `gate_and_execute` path.
"""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Final, Protocol, final

import structlog
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph

from core_engine.actions.models import ProposedAction, ReasonCode, ToolCall, ValidationResult
from core_engine.actions.resolver import ActionResolver, NoRoute
from core_engine.actions.tools import ToolSpec
from core_engine.agent.budget import TokenBudget, prompt_upper_bound, usage_counts
from core_engine.agent.fallback import AgentMode, ScriptedFallbackPolicy, as_tool_call_spec
from core_engine.agent.graph import (
    ESCALATION_STREAK,
    CancelToken,
    CycleContext,
    CycleOutcome,
    CycleState,
    LedgerStreak,
    StreakRecorder,
    ToolResult,
    TraceItem,
    TraceKind,
    TraceSink,
    _new_state,
    _reset_cycle,
    _set_cycle,
)
from core_engine.agent.triggers import CommandIndexLike, HoldingUnitResolver, concerned_incident
from core_engine.clock import Clock
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.world_state.graph import (
    ApplyApprovedAction,
    CompensatePublishFailure,
    Mutation,
    MutationResult,
    SetIncidentStatus,
)
from core_engine.world_state.models import AgentTimeoutCause, IncidentStatus, WorldSnapshot
from core_engine.world_state.predicates import is_open
from core_engine.world_state.reducer import Trigger

__all__ = [
    "BaseForemanAgent",
    "ForemanDeps",
    "ForemanPublisher",
    "ForemanWorld",
    "LLM_TIMEOUT_S",
    "tool_schemas",
]

_log = structlog.get_logger(__name__)

LLM_TIMEOUT_S: Final = 15.0  # Requirement 4.6 (BoneyardSettings.LLM_TIMEOUT_S)
DEFAULT_MAX_OUTPUT_TOKENS: Final = 1_024  # BoneyardSettings.LLM_MAX_OUTPUT_TOKENS default

_SEALED: Final = frozenset(
    {
        "build_graph",
        "run_cycle",
        "concerned_for",
        "_prepare",
        "_propose",
        "_route_after_propose",
        "_gate_and_execute",
        "_route_after_tools",
        "_escalate",
        "_finish",
        "_execute_one",
        "_await_model",
        "_propose_fallback",
    }
)


class ForemanWorld(Protocol):
    """What the Foreman needs from the World_State_Graph."""

    def current(self) -> WorldSnapshot: ...

    async def submit(self, m: Mutation) -> MutationResult: ...


class _PublishOutcomeLike(Protocol):
    @property
    def reason_code(self) -> ReasonCode: ...

    @property
    def message(self) -> str: ...

    @property
    def command_ids(self) -> tuple[str, ...]: ...


class ForemanPublisher(Protocol):
    """What the Foreman needs from the Command_Publisher."""

    async def publish(self, action: ProposedAction, result: ValidationResult) -> _PublishOutcomeLike: ...

    @property
    def command_index(self) -> CommandIndexLike: ...


@dataclass(frozen=True)
class ForemanDeps:
    """Collaborators passed to `AppPlugin.create_foreman(deps)`.

    `chat_model` is any LangChain `BaseChatModel` supporting `bind_tools` (a real provider in
    production, `ScriptedChatModel` in tests), or None when no LLM is configured. `resolver`
    carries the tool registry the gate and the World_State_Graph share.
    """

    world: ForemanWorld
    gate: BasePolicyGate
    resolver: ActionResolver
    publisher: ForemanPublisher
    clock: Clock
    chat_model: Any | None = None
    llm_timeout_s: float = LLM_TIMEOUT_S
    trace: TraceSink | None = None
    holding_unit: HoldingUnitResolver | None = None
    max_rounds: int = 16  # model requests per cycle; a defensive bound, not a requirement
    # `max_tokens` bound on every request; the output part of the 26.4/26.5 pre-send check
    # (BoneyardSettings.LLM_MAX_OUTPUT_TOKENS).
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    # The Active_App's Scripted_Fallback_Policy (26.6); used only in SCRIPTED_FALLBACK mode.
    fallback_policy: ScriptedFallbackPolicy | None = None


def tool_schemas(specs: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    """OpenAI-style function schemas for `bind_tools`, one per agent-visible tool."""
    out: list[dict[str, Any]] = []
    for spec in specs:
        out.append(
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description or spec.name,
                    "parameters": spec.args_model.model_json_schema(),
                },
            }
        )
    return out


def _message_text(msg: BaseMessage) -> str:
    content = msg.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, Mapping) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "".join(parts)


class _ModelTimeout(Exception):
    pass


class _ModelCancelled(Exception):
    pass


class BaseForemanAgent(ABC):
    """The extensible Foreman_Agent. One instance runs at most one cycle at a time (the
    CycleRunner, task 7.4, serializes cycles)."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        overridden = sorted(n for n in _SEALED if n in cls.__dict__)
        if overridden:
            raise TypeError(
                f"{cls.__name__} may not override {', '.join(overridden)}; extend the Foreman "
                "only through system_prompt, domain_tools, domain_context, battery_thresholds, "
                "and focus_incident"
            )

    def __init__(self, deps: ForemanDeps) -> None:
        if deps.llm_timeout_s <= 0:
            raise ValueError("llm_timeout_s must be positive")
        if deps.max_rounds < 1:
            raise ValueError("max_rounds must be at least 1")
        if deps.max_output_tokens < 1:
            raise ValueError("max_output_tokens must be at least 1")
        self._deps = deps
        self._tools = deps.resolver.registry.agent_tools()
        self._tool_schemas = tool_schemas(self._tools)
        self._model = (
            deps.chat_model.bind_tools(self._tool_schemas).bind(max_tokens=deps.max_output_tokens)
            if deps.chat_model is not None
            else None
        )
        self._graph = self.build_graph()

    # --- hooks -------------------------------------------------------------------

    @abstractmethod
    def system_prompt(self) -> str:
        """The app's system prompt."""

    def domain_tools(self) -> Sequence[ToolSpec]:
        """The app's domain tools (registered in the tool registry by the plugin, 4.2)."""
        return ()

    def domain_context(self, snapshot: WorldSnapshot) -> str:
        """App context rendered into the prompt from the cycle-start snapshot."""
        return ""

    def battery_thresholds(self) -> Sequence[int]:
        """Battery levels whose downward crossing wakes the Foreman (4.1)."""
        return ()

    def focus_incident(
        self, trigger: Trigger, snapshot: WorldSnapshot, concerned: str | None
    ) -> str | None:
        """Refine the Concerned_Incident. The core accepts None or an Open_Incident, and only
        when the core found one (a hook may refine, never widen)."""
        return concerned

    # --- public API ----------------------------------------------------------------

    @property
    def llm_configured(self) -> bool:
        """True when a chat model is configured, so cycles are LLM_Driven_Cycles (26.10)."""
        return self._model is not None

    @property
    def has_fallback_policy(self) -> bool:
        """True when the Active_App's Scripted_Fallback_Policy was passed in `ForemanDeps`."""
        return self._deps.fallback_policy is not None

    @property
    def tools(self) -> tuple[ToolSpec, ...]:
        """Tools exposed to the model (built-ins plus domain tools, no system actions)."""
        return self._tools

    @final
    def build_graph(self) -> Any:
        """Compile the fixed cycle graph. Subclasses cannot override it."""
        g: StateGraph = StateGraph(CycleState)
        g.add_node("prepare", self._prepare)
        g.add_node("propose", self._propose)
        g.add_node("gate_and_execute", self._gate_and_execute)
        g.add_node("escalate", self._escalate)
        g.add_node("finish", self._finish)
        g.add_edge(START, "prepare")
        g.add_edge("prepare", "propose")
        g.add_conditional_edges(
            "propose",
            self._route_after_propose,
            {"gate_and_execute": "gate_and_execute", "finish": "finish"},
        )
        g.add_conditional_edges(
            "gate_and_execute",
            self._route_after_tools,
            {"propose": "propose", "escalate": "escalate", "finish": "finish"},
        )
        g.add_edge("escalate", "finish")
        g.add_edge("finish", END)
        return g.compile()

    @final
    async def run_cycle(
        self,
        trigger: Trigger,
        *,
        snapshot: WorldSnapshot | None = None,
        incident_id: str | None = None,
        resolve_incident: bool = True,
        cancel: CancelToken | None = None,
        streak: StreakRecorder | None = None,
        budget: TokenBudget | None = None,
        mode: AgentMode = AgentMode.LLM,
        fallback_on_exhaustion: bool = False,
    ) -> CycleOutcome:
        """Run one reasoning cycle for `trigger` on the cycle-start `snapshot` (default: the
        current snapshot). The Concerned_Incident is `incident_id` when given, otherwise it is
        resolved from the trigger (unless `resolve_incident` is false).

        With a `budget`, every model request is reserved against the Cycle_Token_Cap and the
        Run_Token_Budget before it is sent, and the provider-reported counts are added after the
        reply (26.3-26.5). The budget's cycle total restarts at 0 for this cycle.

        With `mode=SCRIPTED_FALLBACK`, the Scripted_Fallback_Policy proposes the Tool_Calls: no
        LLM request is sent and no tokens are counted (26.9). With `fallback_on_exhaustion`
        (SIM), a `BUDGET_EXHAUSTED` refusal ends the cycle `FALLBACK_SWITCH` and leaves the
        Incident status unchanged, so the CycleRunner can switch modes (26.6)."""
        snap = snapshot if snapshot is not None else self._deps.world.current()
        if incident_id is None and resolve_incident:
            incident_id = self._concerned(trigger, snap)
        if budget is not None:
            budget.begin_cycle()
        state = _new_state(
            trigger,
            snap,
            incident_id,
            cancel or CancelToken(),
            streak or LedgerStreak(self._deps.world),
            budget,
            str(mode),
            fallback_on_exhaustion,
        )
        final_state = await self._graph.ainvoke(
            state, config={"recursion_limit": 4 * self._deps.max_rounds + 10}
        )
        return CycleOutcome(
            end=final_state.get("end") or "DONE",
            trigger=trigger,
            incident_id=incident_id,
            cause=final_state.get("cause"),
            results=tuple(final_state.get("results", ())),
            llm_requests=final_state.get("llm_requests", 0),
            detail=final_state.get("detail", ""),
        )

    @final
    def concerned_for(self, trigger: Trigger, snapshot: WorldSnapshot) -> str | None:
        """The Concerned_Incident of `trigger` in `snapshot`, refined by `focus_incident`.
        May return a `COMPLETE` or `CANCELLED` Incident for `NEW_INCIDENT`; callers check."""
        return self._concerned(trigger, snapshot)

    # --- helpers -------------------------------------------------------------------

    def _concerned(self, trigger: Trigger, snapshot: WorldSnapshot) -> str | None:
        base = concerned_incident(
            trigger,
            snapshot,
            self._deps.publisher.command_index,
            holding_unit=self._deps.holding_unit,
        )
        if base is None:
            return None
        try:
            refined = self.focus_incident(trigger, snapshot, base)
        except Exception:
            _log.exception("focus_incident_failed", trigger=trigger.kind)
            return base
        if refined is None:
            return None
        incident = snapshot.incidents.get(refined)
        return refined if incident is not None and is_open(incident) else base

    def _emit(self, kind: TraceKind, incident_id: str | None, **data: Any) -> None:
        sink = self._deps.trace
        if sink is None:
            return
        try:
            sink(TraceItem(kind, self._deps.clock.now(), incident_id, data))
        except Exception:
            _log.exception("trace_sink_failed", kind=kind)

    def _render_prompt(self, state: CycleState) -> str:
        snapshot = state["snapshot"]
        trigger = {k: v for k, v in asdict(state["trigger"]).items() if v is not None}
        sections = []
        context = self.domain_context(snapshot)
        if context:
            sections.append(context)
        sections.append("Trigger: " + json.dumps(trigger, sort_keys=True, default=str))
        sections.append(f"Concerned incident: {state['incident_id'] or 'none'}")
        sections.append("World state snapshot (JSON): " + snapshot.to_json())
        return "\n\n".join(sections)

    @staticmethod
    def _render_result(result: ToolResult) -> str:
        body: dict[str, Any] = {"reason_code": str(result.reason_code), "message": result.message}
        if result.command_ids:
            body["command_ids"] = list(result.command_ids)
        if result.content is not None:
            body["result"] = result.content
        return json.dumps(body, sort_keys=True)

    # --- graph nodes -----------------------------------------------------------------

    async def _prepare(self, state: CycleState) -> dict[str, Any]:
        return {
            "messages": [
                SystemMessage(content=self.system_prompt()),
                HumanMessage(content=self._render_prompt(state)),
            ]
        }

    async def _propose(self, state: CycleState) -> dict[str, Any]:
        if state["cancel"].cancelled:
            return {"end": "CANCELLED", "detail": state["cancel"].reason or "cancelled"}
        if state["rounds"] >= self._deps.max_rounds:
            _log.warning("foreman_round_limit", rounds=state["rounds"], incident_id=state["incident_id"])
            return {"end": "ROUND_LIMIT", "detail": f"{state['rounds']} model requests"}
        if state.get("mode") == AgentMode.SCRIPTED_FALLBACK:
            return self._propose_fallback(state)
        if self._model is None:
            return {
                "end": "AGENT_TIMEOUT",
                "cause": AgentTimeoutCause.NO_LLM_CONFIGURED,
                "detail": "no LLM configured",
            }
        ctx = CycleContext(
            trigger=state["trigger"],
            snapshot=state["snapshot"],
            incident_id=state["incident_id"],
            results=tuple(state["results"]),
            round=state["rounds"],
        )
        messages = list(state["messages"])
        budget = state.get("budget")
        if budget is not None:
            bound = prompt_upper_bound(messages, self._tool_schemas)
            verdict = budget.reserve(bound, self._deps.max_output_tokens)
            if verdict != "OK":
                # The request is not sent; already published commands stay in effect (26.4, 26.5).
                cause = (
                    AgentTimeoutCause.TOKEN_CAP
                    if verdict == "TOKEN_CAP"
                    else AgentTimeoutCause.BUDGET_EXHAUSTED
                )
                _log.warning(
                    "llm_request_refused",
                    reason=verdict,
                    incident_id=state["incident_id"],
                    prompt_upper_bound=bound,
                    max_output=self._deps.max_output_tokens,
                    cycle_used=budget.cycle_used,
                    run_used=budget.run_used,
                )
                limit = budget.cycle_cap if verdict == "TOKEN_CAP" else budget.run_budget
                used = budget.cycle_used if verdict == "TOKEN_CAP" else budget.run_used
                end = (
                    "FALLBACK_SWITCH"
                    if verdict == "BUDGET_EXHAUSTED" and state.get("fallback_on_exhaustion")
                    else "AGENT_TIMEOUT"
                )
                return {
                    "end": end,
                    "cause": cause,
                    "detail": (
                        f"{verdict}: request needs up to {bound + self._deps.max_output_tokens} "
                        f"tokens, {used} of {limit} used"
                    ),
                }
        requests = state["llm_requests"] + 1
        try:
            try:
                reply = await self._await_model(messages, ctx, state["cancel"])
            except BaseException:
                if budget is not None:
                    budget.release()  # unanswered: no provider counts to add
                raise
        except _ModelCancelled:
            return {
                "end": "CANCELLED",
                "llm_requests": requests,
                "detail": state["cancel"].reason or "cancelled",
            }
        except _ModelTimeout:
            _log.warning("llm_timeout", incident_id=state["incident_id"])
            return {
                "end": "AGENT_TIMEOUT",
                "cause": AgentTimeoutCause.LLM_TIMEOUT,
                "llm_requests": requests,
                "detail": f"no LLM reply within {self._deps.llm_timeout_s:g} s",
            }
        except Exception as exc:
            _log.warning("llm_error", incident_id=state["incident_id"], error=type(exc).__name__)
            return {
                "end": "AGENT_TIMEOUT",
                "cause": AgentTimeoutCause.LLM_ERROR,
                "llm_requests": requests,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        if budget is not None:  # 26.3: add what the provider reported for this request
            counts = usage_counts(reply)
            if counts is None:
                budget.settle_unreported()
            else:
                budget.settle(*counts)
        if not isinstance(reply, AIMessage):
            return {
                "end": "AGENT_TIMEOUT",
                "cause": AgentTimeoutCause.LLM_ERROR,
                "llm_requests": requests,
                "detail": f"LLM returned {type(reply).__name__}, not AIMessage",
            }
        text = _message_text(reply)
        if text:
            self._emit("model_text", state["incident_id"], text=text)
        pending = [dict(tc) for tc in reply.tool_calls]
        update: dict[str, Any] = {
            "messages": [*state["messages"], reply],
            "pending": pending,
            "rounds": state["rounds"] + 1,
            "llm_requests": requests,
        }
        if not pending:
            update["end"] = "DONE"  # 4.8
        return update

    def _propose_fallback(self, state: CycleState) -> dict[str, Any]:
        """SCRIPTED_FALLBACK `propose`: ask the policy, send no LLM request, count no tokens
        (26.9). Its Tool_Calls continue to `gate_and_execute` like LLM Tool_Calls."""
        policy = self._deps.fallback_policy
        if policy is None:
            return {"end": "POLICY_ERROR", "detail": "no Scripted_Fallback_Policy registered"}
        try:
            proposals = [
                as_tool_call_spec(p)
                for p in policy.propose(state["trigger"], state["snapshot"], tuple(state["results"]))
            ]
        except Exception as exc:
            _log.exception("fallback_policy_failed", incident_id=state["incident_id"])
            return {"end": "POLICY_ERROR", "detail": f"{type(exc).__name__}: {exc}"}
        rounds = state["rounds"]
        pending = [
            {"name": p.tool, "args": dict(p.args), "id": f"fallback-{rounds}-{i}", "type": "tool_call"}
            for i, p in enumerate(proposals)
        ]
        update: dict[str, Any] = {"pending": pending, "rounds": rounds + 1}
        if not pending:
            update["end"] = "DONE"
            return update
        # Keep the message history well-formed for the ToolMessages gate_and_execute appends.
        update["messages"] = [*state["messages"], AIMessage(content="", tool_calls=pending)]
        return update

    async def _await_model(
        self, messages: list[BaseMessage], ctx: CycleContext, cancel: CancelToken
    ) -> Any:
        """Call the model with the 15 s reply timeout measured on the Clock (4.6)."""
        assert self._model is not None
        token = _set_cycle(ctx)
        try:
            call = asyncio.ensure_future(self._model.ainvoke(messages))  # copies the context
        finally:
            _reset_cycle(token)
        timer = asyncio.ensure_future(self._deps.clock.sleep(self._deps.llm_timeout_s))
        stop = asyncio.ensure_future(cancel.wait())
        try:
            await asyncio.wait({call, timer, stop}, return_when=asyncio.FIRST_COMPLETED)
            if cancel.cancelled:
                raise _ModelCancelled()
            if call.done():
                return call.result()
            raise _ModelTimeout()
        finally:
            for t in (call, timer, stop):
                if not t.done():
                    t.cancel()  # an abandoned request's reply is never used

    def _route_after_propose(self, state: CycleState) -> str:
        if state.get("end") is not None or not state.get("pending"):
            return "finish"
        return "gate_and_execute"

    async def _gate_and_execute(self, state: CycleState) -> dict[str, Any]:
        incident_id = state["incident_id"]
        streak = state["streak"]
        cancel = state["cancel"]
        messages = list(state["messages"])
        results = list(state["results"])
        end: str | None = None
        for i, tc in enumerate(state["pending"]):
            if cancel.cancelled:
                end = "CANCELLED"
                break
            call_id = str(tc.get("id") or f"call-{state['rounds']}-{i}")
            result = await self._execute_one(call_id, tc, state)
            results.append(result)
            messages.append(
                ToolMessage(
                    content=self._render_result(result), tool_call_id=call_id, name=result.tool
                )
            )
            if incident_id is None:
                continue
            if result.rejected:
                await streak.record_rejection(incident_id, "GATE")
            elif result.action_id is not None and result.reason_code is not ReasonCode.NO_ROUTE:
                await streak.record_approval(incident_id, result.action_id, bool(result.command_ids))
            # Also catches a CMD_REJECTED recorded between Tool_Calls by the CycleRunner.
            if streak.streak(incident_id) >= ESCALATION_STREAK:
                end = "ESCALATED"
                break
        update: dict[str, Any] = {"messages": messages, "results": results, "pending": []}
        if end is not None:
            update["end"] = end
            if end == "CANCELLED":
                update["detail"] = cancel.reason or "cancelled"
        return update

    async def _execute_one(self, call_id: str, tc: Mapping[str, Any], state: CycleState) -> ToolResult:
        incident_id = state["incident_id"]
        tool = str(tc.get("name") or "")
        raw_args = tc.get("args")
        args: Mapping[str, Any] = raw_args if isinstance(raw_args, Mapping) else {}
        self._emit("tool_call", incident_id, call_id=call_id, tool=tool, args=dict(args))

        def done(code: ReasonCode, message: str, **kw: Any) -> ToolResult:
            r = ToolResult(call_id, tool, dict(args), code, message, **kw)
            self._emit(
                "tool_result",
                incident_id,
                call_id=call_id,
                tool=tool,
                reason_code=str(code),
                message=message,
                command_ids=list(r.command_ids),
            )
            return r

        # Malformed calls are answered INVALID_ACTION, as the gate would (5.6); nothing is published.
        if raw_args is not None and not isinstance(raw_args, Mapping):
            return done(ReasonCode.INVALID_ACTION, "Tool_Call arguments are not a JSON object")
        try:
            call = ToolCall(call_id=call_id, tool=tool, args=args, origin="AGENT")
        except Exception:
            return done(ReasonCode.INVALID_ACTION, "Tool_Call arguments are not valid JSON values")

        try:
            resolved = self._deps.resolver.resolve(call, self._deps.world.current(), incident_id=incident_id)
        except Exception as exc:
            _log.exception("tool_resolve_failed", tool=tool, call_id=call_id)
            return done(ReasonCode.GATE_ERROR, f"resolve failed: {type(exc).__name__}: {exc}")
        if isinstance(resolved, NoRoute):
            return done(ReasonCode.NO_ROUTE, resolved.message)

        mr = await self._deps.world.submit(ApplyApprovedAction(resolved, self._deps.gate))
        validation = mr.validation
        if validation is None:
            return done(
                ReasonCode.GATE_ERROR,
                mr.error or "no Validation_Result",
                action_id=resolved.action_id,
            )
        self._emit(
            "validation_result",
            incident_id,
            call_id=call_id,
            tool=tool,
            action_id=resolved.action_id,
            approved=validation.approved,
            reason_code=str(validation.reason_code),
            message=validation.message,
        )
        if not validation.approved:
            return done(validation.reason_code, validation.message, action_id=resolved.action_id)

        if state["cancel"].cancelled:  # approved, but the cycle ended before publish (12.7, 24.6)
            await self._deps.world.submit(CompensatePublishFailure(resolved.action_id))
            return done(
                ReasonCode.PUBLISH_FAILED,
                "cycle cancelled before publish; nothing published",
                action_id=resolved.action_id,
            )

        content: str | None = None
        spec = self._deps.resolver.registry.get(resolved.tool)
        if spec is not None and spec.read_result is not None and resolved.parsed_args is not None:
            try:
                content = spec.read_result(resolved.parsed_args, mr.snapshot)
            except Exception as exc:
                _log.exception("tool_read_result_failed", tool=tool)
                return done(
                    ReasonCode.GATE_ERROR,
                    f"read failed: {type(exc).__name__}: {exc}",
                    action_id=resolved.action_id,
                )

        out = await self._deps.publisher.publish(resolved, validation)
        if out.reason_code is ReasonCode.APPROVED:
            return done(
                ReasonCode.APPROVED,
                validation.message,
                action_id=resolved.action_id,
                command_ids=tuple(out.command_ids),
                content=content,
            )
        return done(
            out.reason_code,
            out.message,
            action_id=resolved.action_id,
            command_ids=tuple(out.command_ids),
        )

    def _route_after_tools(self, state: CycleState) -> str:
        end = state.get("end")
        if end == "ESCALATED":
            return "escalate"
        if end is not None:
            return "finish"
        return "propose"

    async def _escalate(self, state: CycleState) -> dict[str, Any]:
        incident_id = state["incident_id"]
        if incident_id is not None:
            r = await self._deps.world.submit(
                SetIncidentStatus(incident_id, IncidentStatus.NEEDS_OPERATOR)
            )
            if not r.ok:
                _log.warning("escalation_refused", incident_id=incident_id, error=r.error)
        return {"detail": f"Rejection_Streak reached {ESCALATION_STREAK}"}

    async def _finish(self, state: CycleState) -> dict[str, Any]:
        end = state.get("end") or "DONE"
        incident_id = state["incident_id"]
        cause = state.get("cause")
        if end == "AGENT_TIMEOUT" and incident_id is not None and cause is not None:
            r = await self._deps.world.submit(
                SetIncidentStatus(incident_id, IncidentStatus.AGENT_TIMEOUT, cause)
            )
            if not r.ok:
                _log.warning("agent_timeout_refused", incident_id=incident_id, error=r.error)
        self._emit(
            "cycle_end",
            incident_id,
            end=end,
            cause=None if cause is None else str(cause),
            detail=state.get("detail", ""),
        )
        return {"end": end}
