"""ScriptedChatModel: a deterministic LangChain chat model for tests (design "Scripted_Fallback_Policy
versus ScriptedChatModel"; Requirements 21.4-21.8, 21.15).

It sits in the LLM slot of the real Foreman graph, so tests exercise LangGraph, the Policy_Gate,
and the Command_Publisher with no LLM, no network, and no credentials (steering: app suites run
without an LLM).

The script is a function `f(trigger, snapshot) -> list[ToolCall]` evaluated on the first model
request of each reasoning cycle, with the cycle's trigger and cycle-start snapshot taken from
`core_engine.agent.graph.current_cycle()`. Later requests in the same cycle (after the tool results
come back) get a plain text reply with no Tool_Call, which ends the cycle (4.8). A script may
instead accept a third argument, the `CycleContext`, to branch on tool results or the round.

Script items may be core `ToolCall`s, `(tool, args)` tuples, or `{"name": ..., "args": ...}` dicts.
Each reply carries `usage_metadata` with scripted token counts. Errors and delays can be injected
to exercise the 15 s timeout and the error path (4.6).
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from core_engine.actions.models import ToolCall
from core_engine.agent.graph import CycleContext, current_cycle
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ConfigDict, PrivateAttr

__all__ = ["ScriptedChatModel", "ScriptItem", "scripted_call"]

ScriptItem = ToolCall | tuple[str, Mapping[str, Any]] | Mapping[str, Any]
Script = Callable[..., Sequence[ScriptItem]]
Sleep = Callable[[float], Awaitable[None]]


def scripted_call(tool: str, **args: Any) -> tuple[str, dict[str, Any]]:
    """Shorthand for a script item: `scripted_call("dispatch_unit", unit_id="unit1", destination="D2")`."""
    return (tool, args)


class ScriptedChatModel(BaseChatModel):
    """Deterministic `BaseChatModel` driven by a script.

    - `script`: `f(trigger, snapshot)` or `f(trigger, snapshot, ctx)`; default: no Tool_Calls.
    - `follow_up`: when true, the script is also called on later requests of a cycle (it must
      then use `ctx.round` or `ctx.results` to stop); default false.
    - `input_tokens` / `output_tokens`: reported in `usage_metadata` for every reply.
    - `error`: an exception (or factory) raised on every request instead of replying.
    - `delay_s` with `sleep`: wait before replying (pass `FakeClock.sleep` to control time).
    - `hang`: never reply (until cancelled), for the timeout path.

    `requests` records the messages of every request; `bound_tools` the schemas from
    `bind_tools`. Both are shared by the instances `bind_tools` returns.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    script: Script | None = None
    follow_up: bool = False
    input_tokens: int = 100
    output_tokens: int = 20
    error: BaseException | Callable[[], BaseException] | None = None
    delay_s: float = 0.0
    sleep: Sleep | None = None
    hang: bool = False
    final_text: str = "Done."

    _requests: list[list[BaseMessage]] = PrivateAttr(default_factory=list)
    _request_kwargs: list[dict[str, Any]] = PrivateAttr(default_factory=list)
    _bound: list[Any] = PrivateAttr(default_factory=list)
    _ids: Any = PrivateAttr(default_factory=lambda: itertools.count(1))

    @property
    def _llm_type(self) -> str:
        return "boneyard-scripted"

    @property
    def requests(self) -> list[list[BaseMessage]]:
        return self._requests

    @property
    def request_kwargs(self) -> list[dict[str, Any]]:
        """Keyword arguments of every request (for example the bound `max_tokens`)."""
        return self._request_kwargs

    @property
    def request_count(self) -> int:
        return len(self._requests)

    @property
    def bound_tools(self) -> list[Any]:
        return list(self._bound)

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> ScriptedChatModel:
        """Record the tool schemas and return this model (the script already names the tools)."""
        self._bound[:] = list(tools)
        return self

    # --- generation ------------------------------------------------------------------

    def _reply(self, messages: list[BaseMessage]) -> ChatResult:
        ctx = current_cycle()
        calls = []
        if self.script is not None and ctx is not None and (ctx.round == 0 or self.follow_up):
            calls = [self._as_tool_call(item) for item in self._call_script(ctx)]
        content = "" if calls else self.final_text
        msg = AIMessage(
            content=content,
            tool_calls=calls,
            usage_metadata={
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "total_tokens": self.input_tokens + self.output_tokens,
            },
        )
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def _call_script(self, ctx: CycleContext) -> Sequence[ScriptItem]:
        assert self.script is not None
        try:
            n = len(inspect.signature(self.script).parameters)
        except (TypeError, ValueError):
            n = 2
        if n >= 3:
            return self.script(ctx.trigger, ctx.snapshot, ctx)
        return self.script(ctx.trigger, ctx.snapshot)

    def _as_tool_call(self, item: ScriptItem) -> dict[str, Any]:
        if isinstance(item, ToolCall):
            name, args, call_id = item.tool, dict(item.args), item.call_id or None
        elif isinstance(item, tuple):
            name, args, call_id = item[0], dict(item[1]), None
        elif isinstance(item, Mapping):
            name, args, call_id = str(item["name"]), dict(item.get("args", {})), item.get("id")
        else:
            raise TypeError(f"unsupported script item {item!r}")
        return {
            "name": name,
            "args": args,
            "id": call_id or f"scripted-{next(self._ids)}",
            "type": "tool_call",
        }

    def _raise_if_error(self) -> None:
        if self.error is None:
            return
        err = self.error() if callable(self.error) and not isinstance(self.error, BaseException) else self.error
        raise err  # type: ignore[misc]

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self._requests.append(list(messages))
        self._request_kwargs.append(dict(kwargs))
        self._raise_if_error()
        return self._reply(messages)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self._requests.append(list(messages))
        self._request_kwargs.append(dict(kwargs))
        if self.hang:
            await asyncio.Event().wait()
        if self.delay_s > 0:
            await (self.sleep or asyncio.sleep)(self.delay_s)
        self._raise_if_error()
        return self._reply(messages)
