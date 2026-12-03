"""DemoScenarioRunner (design "Demo_Scenario_Runner", Requirement 22).

The runner plays one Demo_Scenario_Spec at a time in the Core_Engine event loop. It reads
World_State_Graph changes and calls exactly one outbound interface, `ScenarioActionPort.execute`
with `origin="RUNNER"` (22.15). It holds no MQTT client, no Command_Publisher, no Foreman, and no
tool registry; the `RUNNER_ISOLATION` Boundary_Check rule keeps it that way (20.10). It imports
only `core_engine.scenarios.*`, `core_engine.world_state`, and `core_engine.clock`.

Run lifecycle:

- Status is `IDLE` from construction until the first run (22.19). A terminal status
  (`COMPLETED`, `CANCELLED`, `FAILED`) is kept until the next `start()`.
- `start()` cancels a `RUNNING` run first (status `CANCELLED`), bumps the generation, sets
  `RUNNING` at step 1 "Resetting simulation", and creates one task for the run (22.3, 22.11,
  22.16). Steps 2..`total_steps` are the spec's steps in order.
- Each step publishes its status (22.14), waits for its `wait_for` on the current snapshot and
  then on every committed change in order, with a deadline on the Clock (22.5, 22.7), and then
  executes its action once (22.18). The subscription is taken before the first evaluation, so no
  commit can fall between the check and the subscription.
- After step 1 a watcher fails the run on the same commit on which the Scenario_Incident enters
  `NEEDS_OPERATOR`, `AGENT_TIMEOUT`, or `CANCELLED` (22.10). `WAITING_FOR_UNIT` is not a failure.
- Every terminal transition bumps the generation before anything else. The port evaluates the
  run's `guard` inside the control lock right before the handler, so a cancelled run makes no
  further Scenario_Action call (22.11). Status updates from a stale generation are ignored.

The runner does not take the control lock itself. In task 13.3 `ControlService` calls `start()`
and `cancel()` under that lock, and a Judge reset calls `cancel()` before resetting.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from typing import Any, Protocol

import structlog

from core_engine.clock import Clock
from core_engine.scenarios.actions import Reset
from core_engine.scenarios.port import ControlResult, ScenarioActionPort
from core_engine.scenarios.predicates import scenario_incident
from core_engine.scenarios.spec import (
    RESET_STEP_LABEL,
    DemoScenarioSpec,
    RunStatus,
    ScenarioStatus,
    ScenarioStep,
)
from core_engine.world_state.models import IncidentStatus, WorldSnapshot

__all__ = [
    "FAIL_FAST_INCIDENT_STATUSES",
    "DemoScenarioRunner",
    "StatusSubscription",
    "WorldChangeSource",
]

_log = structlog.get_logger(__name__)

# Scenario_Incident statuses that fail a run at once (22.10, D17 (b), D18 A).
FAIL_FAST_INCIDENT_STATUSES = frozenset(
    {IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT, IncidentStatus.CANCELLED}
)


class _ChangeLike(Protocol):
    @property
    def snapshot(self) -> WorldSnapshot: ...


class _ChangeSubscription(Protocol):
    def __aiter__(self) -> AsyncIterator[_ChangeLike]: ...
    def __anext__(self) -> Any: ...
    def close(self) -> None: ...


class WorldChangeSource(Protocol):
    """The read-only part of `WorldStateGraph` the runner uses."""

    def current(self) -> WorldSnapshot: ...
    def subscribe_changes(self) -> _ChangeSubscription: ...


_CLOSED = object()


class StatusSubscription:
    """Async iterator over every `ScenarioStatus` published after subscribing, in order."""

    def __init__(self, registry: list[StatusSubscription]) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._registry = registry
        self._closed = False
        registry.append(self)

    def _put(self, status: ScenarioStatus) -> None:
        if not self._closed:
            self._queue.put_nowait(status)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self in self._registry:
            self._registry.remove(self)
        self._queue.put_nowait(_CLOSED)

    def pending(self) -> int:
        return self._queue.qsize()

    def __aiter__(self) -> StatusSubscription:
        return self

    async def __anext__(self) -> ScenarioStatus:
        item = await self._queue.get()
        if item is _CLOSED:
            self._queue.put_nowait(_CLOSED)
            raise StopAsyncIteration
        return item  # type: ignore[no-any-return]

    def __enter__(self) -> StatusSubscription:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class DemoScenarioRunner:
    def __init__(
        self,
        catalogue: Iterable[DemoScenarioSpec],
        world: WorldChangeSource,
        clock: Clock,
        port: ScenarioActionPort | None,
    ) -> None:
        specs = list(catalogue)
        self._catalogue: dict[str, DemoScenarioSpec] = {}
        for spec in specs:
            if spec.id in self._catalogue:
                raise ValueError(f"duplicate scenario id {spec.id!r}")
            self._catalogue[spec.id] = spec
        self._order = tuple(specs)
        self._world = world
        self._clock = clock
        self._port = port  # None in HARDWARE: the runner is unreachable (11.5)
        self._generation = 0
        self._status = ScenarioStatus.idle()
        self._spec: DemoScenarioSpec | None = None
        self._task: asyncio.Task[None] | None = None
        self._subs: list[StatusSubscription] = []

    # --- reads ---------------------------------------------------------------

    def catalogue(self) -> list[DemoScenarioSpec]:
        """Registered specs in registration order (22.13)."""
        return list(self._order)

    def status(self) -> ScenarioStatus:
        return self._status

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def enabled(self) -> bool:
        return self._port is not None

    def subscribe_status(self) -> StatusSubscription:
        return StatusSubscription(self._subs)

    # --- controls ------------------------------------------------------------

    def start(self, scenario_id: object) -> ControlResult:
        """Start `scenario_id`, cancelling any running run first (22.3, 22.4, 22.11)."""
        if self._port is None:
            return ControlResult.rejected(
                "SIM_DISABLED", "Simulator controls are disabled in HARDWARE mode"
            )
        if scenario_id is None:
            return ControlResult.rejected("BAD_ARGUMENT", "scenario_id is required")
        if not isinstance(scenario_id, str):
            return ControlResult.rejected("BAD_ARGUMENT", "scenario_id must be a string")
        spec = self._catalogue.get(scenario_id)
        if spec is None:
            return ControlResult.rejected(
                "BAD_ARGUMENT",
                f"scenario_id {scenario_id!r} is not a registered Demo_Scenario_Spec",
            )
        if self._status.status is RunStatus.RUNNING:
            self.cancel("replaced by a new run")
        self._generation += 1
        gen = self._generation
        self._spec = spec
        self._set_status(
            ScenarioStatus(spec.id, spec.title, RunStatus.RUNNING, 1, spec.total_steps, RESET_STEP_LABEL)
        )
        task = asyncio.get_running_loop().create_task(
            self._run(spec, gen), name=f"scenario:{spec.id}:{gen}"
        )
        task.add_done_callback(lambda t, g=gen: self._on_task_done(t, g))
        self._task = task
        _log.info("scenario_started", scenario_id=spec.id, generation=gen)
        return ControlResult.ok(f"Scenario {spec.id} started")

    def reset_status(self) -> None:
        """Show IDLE after a Judge reset cancelled the running scenario.

        The caller has already cancelled the run. This only clears the displayed status so a
        fresh session does not show the terminal CANCELLED status of the cleared run.
        """
        self._spec = None
        self._set_status(ScenarioStatus.idle())

    def cancel(self, reason: str = "cancelled") -> ScenarioStatus:
        """Cancel a `RUNNING` run; otherwise return the current status unchanged (22.11, 22.12)."""
        cur = self._status
        if cur.status is not RunStatus.RUNNING:
            return cur
        self._generation += 1  # first: no pending action from the old run can pass its guard
        self._set_status(
            ScenarioStatus(
                cur.scenario_id, cur.title, RunStatus.CANCELLED,
                cur.step_index, cur.total_steps, cur.step_label,
            )
        )
        self._cancel_task()
        _log.info("scenario_cancelled", scenario_id=cur.scenario_id, reason=reason)
        return self._status

    async def aclose(self) -> None:
        """Stop any run (shutdown) and close status subscriptions."""
        self.cancel("shutdown")
        task = self._task
        if task is not None and not task.done():
            try:
                await task
            except BaseException:  # noqa: BLE001 - shutdown swallows the run's outcome
                pass
        for sub in list(self._subs):
            sub.close()

    # --- run task ------------------------------------------------------------

    def _guard(self, gen: int) -> bool:
        return self._generation == gen

    async def _run(self, spec: DemoScenarioSpec, gen: int) -> None:
        steps: tuple[ScenarioStep, ...] = (
            ScenarioStep(RESET_STEP_LABEL, action=Reset()),
            *spec.steps,
        )
        assert self._port is not None
        port = self._port
        watcher: asyncio.Task[None] | None = None
        try:
            for i, step in enumerate(steps, start=1):
                if not self._guard(gen):
                    return
                self._publish_step(gen, spec, i, step.label)
                deadline = self._clock.now() + step.timeout_s
                if step.wait_for is not None:
                    if not await self._wait(step, i, gen, deadline):
                        return
                if step.action is not None:
                    r = await port.execute(
                        step.action, origin="RUNNER", guard=lambda g=gen: self._guard(g)
                    )
                    if r.skipped:
                        return  # cancelled or finished meanwhile; nothing executed
                    if not r.accepted:
                        self._finish(
                            gen, RunStatus.FAILED,
                            f"Step {i} '{step.label}': {r.reason_code} {r.message}".rstrip(),
                        )
                        return
                if i == 1:
                    watcher = asyncio.get_running_loop().create_task(
                        self._watch_incident(gen), name=f"scenario-watch:{spec.id}:{gen}"
                    )
            self._finish(gen, RunStatus.COMPLETED)
        finally:
            if watcher is not None and watcher is not asyncio.current_task():
                watcher.cancel()

    async def _wait(self, step: ScenarioStep, i: int, gen: int, deadline: float) -> bool:
        """Return True once `wait_for` holds on a committed snapshot. On timeout or predicate
        error, end the run FAILED and return False (22.5, 22.7, 22.9)."""
        pred = step.wait_for
        assert pred is not None
        sub = self._world.subscribe_changes()  # before the first evaluation
        sleeper: asyncio.Task[None] | None = None
        getter: asyncio.Future[Any] | None = None
        try:
            held = self._eval(pred, self._world.current(), step, i, gen)
            if held is not False:
                return held is True
            sleeper = asyncio.ensure_future(
                self._clock.sleep(max(0.0, deadline - self._clock.now()))
            )
            changes_open = True
            while True:
                waiting: set[asyncio.Future[Any]] = {sleeper}
                if changes_open:
                    if getter is None:
                        getter = asyncio.ensure_future(sub.__anext__())
                    waiting.add(getter)
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if getter is not None and getter in done:
                    g, getter = getter, None
                    try:
                        change = g.result()
                    except StopAsyncIteration:
                        changes_open = False  # graph closed; only the deadline remains
                        continue
                    held = self._eval(pred, change.snapshot, step, i, gen)
                    if held is not False:
                        return held is True
                    continue
                # Deadline reached with no holding snapshot.
                self._finish(
                    gen, RunStatus.FAILED,
                    f"Step {i} '{step.label}': timed out after {_fmt_s(step.timeout_s)} s",
                )
                return False
        finally:
            for fut in (sleeper, getter):
                if fut is not None and not fut.done():
                    fut.cancel()
            sub.close()

    def _eval(
        self, pred: Any, snapshot: WorldSnapshot, step: ScenarioStep, i: int, gen: int
    ) -> bool | None:
        """True if the predicate holds, False if not, None if it raised (run already FAILED)."""
        try:
            return bool(pred(snapshot))
        except Exception as exc:  # noqa: BLE001 - any predicate error fails the run (22.9)
            _log.warning(
                "scenario_predicate_error", step=i, label=step.label,
                error=f"{type(exc).__name__}: {exc}",
            )
            self._finish(
                gen, RunStatus.FAILED,
                f"Step {i} '{step.label}': wait_for raised {type(exc).__name__}: {exc}",
            )
            return None

    async def _watch_incident(self, gen: int) -> None:
        """Fail the run on the commit where the Scenario_Incident enters a fail-fast status."""
        sub = self._world.subscribe_changes()
        try:
            if self._check_incident(gen, self._world.current()):
                return
            async for change in sub:
                if not self._guard(gen):
                    return
                if self._check_incident(gen, change.snapshot):
                    return
        finally:
            sub.close()

    def _check_incident(self, gen: int, snapshot: WorldSnapshot) -> bool:
        inc = scenario_incident(snapshot)
        if inc is None or inc.status not in FAIL_FAST_INCIDENT_STATUSES:
            return False
        cur = self._status
        self._finish(
            gen, RunStatus.FAILED,
            f"Step {cur.step_index} '{cur.step_label}': Scenario_Incident entered {inc.status.value}",
        )
        return True

    def _on_task_done(self, task: asyncio.Task[None], gen: int) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        cur = self._status
        _log.error(
            "scenario_runner_error", scenario_id=cur.scenario_id, generation=gen,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        self._finish(
            gen, RunStatus.FAILED,
            f"Step {cur.step_index} '{cur.step_label}': runner error {type(exc).__name__}: {exc}",
        )

    # --- status ----------------------------------------------------------------

    def _publish_step(self, gen: int, spec: DemoScenarioSpec, i: int, label: str) -> None:
        if not self._guard(gen):
            return
        status = ScenarioStatus(spec.id, spec.title, RunStatus.RUNNING, i, spec.total_steps, label)
        if status != self._status:
            self._set_status(status)

    def _finish(self, gen: int, status: RunStatus, error: str | None = None) -> None:
        """Terminal transition for run `gen`; ignored if that run is no longer current."""
        if not self._guard(gen) or self._status.status is not RunStatus.RUNNING:
            return
        self._generation += 1  # first, before anything else (22.11)
        cur = self._status
        self._set_status(
            ScenarioStatus(
                cur.scenario_id, cur.title, status, cur.step_index, cur.total_steps,
                cur.step_label, error if status is RunStatus.FAILED else None,
            )
        )
        _log.info(
            "scenario_finished", scenario_id=cur.scenario_id, status=status.value, error=error
        )
        self._cancel_task()

    def _cancel_task(self) -> None:
        task = self._task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _set_status(self, status: ScenarioStatus) -> None:
        self._status = status
        for sub in list(self._subs):
            sub._put(status)


def _fmt_s(seconds: float) -> str:
    return str(int(seconds)) if float(seconds).is_integer() else str(seconds)
