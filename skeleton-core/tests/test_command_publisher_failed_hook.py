"""CommandPublisher `on_publish_failed` hook (task 29.1, Requirement 32.1).

The hook is called once with the action after a `PUBLISH_FAILED` discard. It is not called for
`UNGATED_ACTION` or `HALT_LATCHED`, and an exception raised by the hook never changes the result.
"""

from __future__ import annotations

from typing import Any

import pytest
from boneyard_testkit.broker import InMemoryBroker
from boneyard_testkit.fake_clock import FakeClock
from core_engine.actions.builtins import builtin_registry
from core_engine.actions.models import ProposedAction, ReasonCode, ToolCall, ValidationResult
from core_engine.actions.resolver import ActionResolver
from core_engine.gate.base_policy_gate import BasePolicyGate
from core_engine.publishing.command_publisher import CommandPublisher
from core_engine.world_state.graph import ApplyApprovedAction, Mutation, MutationResult, WorldStateGraph
from core_engine.world_state.models import WorldSnapshot
from structlog.testing import capture_logs

DISPATCH = {"unit_id": "unit1", "destination": "D2"}


class _World:
    """Graph wrapper that records every compensation and can report a Unit as latched."""

    def __init__(self, graph: WorldStateGraph) -> None:
        self.graph = graph
        self.latched: set[str] = set()
        self.submitted: list[Mutation] = []

    def current(self) -> WorldSnapshot:
        s = self.graph.current()
        if not self.latched:
            return s
        units = {
            u: (st.model_copy(update={"halt_latch": True}) if u in self.latched else st)
            for u, st in s.units.items()
        }
        return s.model_copy(update={"units": units})

    async def submit(self, m: Mutation) -> MutationResult:
        self.submitted.append(m)
        return await self.graph.submit(m)


class _Harness:
    def __init__(self) -> None:
        self.registry = builtin_registry()
        self.clock = FakeClock()
        self.graph = WorldStateGraph(self.clock, tools=self.registry, run_id="r1")
        self.resolver = ActionResolver(self.registry, run_id="r1")
        self.gate = BasePolicyGate(clock=self.clock, registry=self.registry)
        self.broker = InMemoryBroker()
        self.world = _World(self.graph)
        self.transport = self.broker.client()
        self.calls: list[ProposedAction] = []
        self.compensations_seen_at_call: list[int] = []
        self.hook_error: Exception | None = None

    def hook(self, action: ProposedAction) -> None:
        # Record how many compensations had been submitted when the hook ran.
        self.calls.append(action)
        self.compensations_seen_at_call.append(len(self.world.submitted))
        if self.hook_error is not None:
            raise self.hook_error

    def publisher(self, *, with_hook: bool = True) -> CommandPublisher:
        return CommandPublisher(
            self.transport,
            self.world,
            on_publish_failed=self.hook if with_hook else None,
        )

    def resolve(self, tool: str, args: dict[str, Any]) -> ProposedAction:
        a = self.resolver.resolve(
            ToolCall(call_id="c", tool=tool, args=args, origin="AGENT"),  # type: ignore[arg-type]
            self.graph.current(),
            incident_id="INC-r1-1",
        )
        assert isinstance(a, ProposedAction)
        return a

    async def approve(self, action: ProposedAction) -> ValidationResult:
        r = await self.graph.submit(ApplyApprovedAction(action, self.gate))
        assert r.validation is not None and r.validation.approved, r.validation
        return r.validation


@pytest.fixture
async def h() -> Any:
    harness = _Harness()
    await harness.transport.connect("boneyard-core")
    yield harness
    await harness.graph.aclose()


async def test_hook_called_once_with_action_when_broker_is_down(h: _Harness) -> None:
    pub = h.publisher()
    action = h.resolve("dispatch_unit", DISPATCH)
    result = await h.approve(action)

    h.broker.go_down()
    out = await pub.publish(action, result)

    assert out.reason_code is ReasonCode.PUBLISH_FAILED
    assert h.calls == [action]
    assert h.calls[0].action_id == action.action_id
    assert h.broker.published == []


async def test_hook_runs_after_the_compensation_is_submitted(h: _Harness) -> None:
    pub = h.publisher()
    action = h.resolve("dispatch_unit", DISPATCH)
    result = await h.approve(action)

    h.broker.go_down()
    await pub.publish(action, result)

    assert h.compensations_seen_at_call == [1]
    assert [type(m).__name__ for m in h.world.submitted] == ["CompensatePublishFailure"]


async def test_hook_not_called_on_successful_publish(h: _Harness) -> None:
    pub = h.publisher()
    action = h.resolve("dispatch_unit", DISPATCH)
    result = await h.approve(action)

    out = await pub.publish(action, result)

    assert out.published
    assert h.calls == []


async def test_hook_not_called_for_ungated_action(h: _Harness) -> None:
    pub = h.publisher()
    action = h.resolve("dispatch_unit", DISPATCH)
    rejected = ValidationResult(
        approved=False,
        reason_code=ReasonCode.EDGE_LOCKED,
        message="locked",
        action_id=action.action_id,
        action_digest=action.digest(),
    )

    h.broker.go_down()  # even with the Broker down, a refused action is not a publish failure
    out = await pub.publish(action, rejected)

    assert out.reason_code is ReasonCode.UNGATED_ACTION
    assert h.calls == []


async def test_hook_not_called_for_replayed_approval(h: _Harness) -> None:
    pub = h.publisher()
    action = h.resolve("dispatch_unit", DISPATCH)
    result = await h.approve(action)
    assert (await pub.publish(action, result)).published

    again = await pub.publish(action, result)

    assert again.reason_code is ReasonCode.UNGATED_ACTION
    assert h.calls == []


async def test_hook_not_called_for_halt_latched(h: _Harness) -> None:
    pub = h.publisher()
    action = h.resolve("dispatch_unit", DISPATCH)
    result = await h.approve(action)
    h.world.latched.add("unit1")  # E-Stop committed between approval and publish

    out = await pub.publish(action, result)

    assert out.reason_code is ReasonCode.HALT_LATCHED
    assert h.calls == []
    assert [type(m).__name__ for m in h.world.submitted] == ["CompensateHaltLatched"]


async def test_raising_hook_still_returns_publish_failed(h: _Harness) -> None:
    h.hook_error = RuntimeError("scheduler unavailable")
    pub = h.publisher()
    action = h.resolve("dispatch_unit", DISPATCH)
    result = await h.approve(action)

    h.broker.go_down()
    with capture_logs() as logs:
        out = await pub.publish(action, result)

    assert out.reason_code is ReasonCode.PUBLISH_FAILED
    assert out.published is False
    assert len(h.calls) == 1
    assert [type(m).__name__ for m in h.world.submitted] == ["CompensatePublishFailure"]
    assert any(e.get("event") == "publish_failed_callback_error" for e in logs)


async def test_publish_without_hook_is_unchanged(h: _Harness) -> None:
    pub = h.publisher(with_hook=False)
    action = h.resolve("dispatch_unit", DISPATCH)
    result = await h.approve(action)

    h.broker.go_down()
    out = await pub.publish(action, result)

    assert out.reason_code is ReasonCode.PUBLISH_FAILED
    assert h.calls == []
