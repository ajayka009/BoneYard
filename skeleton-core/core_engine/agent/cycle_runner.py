"""CycleRunner: serializes Foreman reasoning cycles (design "Foreman_Agent state machine",
"Core_Engine concurrency model"; Requirements 1.13, 4.1, 4.5, 4.6, 4.7, 4.9, 4.11, 12.7, 24.6).

The runner owns the FIFO `TriggerQueue` and runs at most one reasoning cycle at a time. For each
dequeued trigger it:

1. takes the cycle-start snapshot and resolves the Concerned_Incident (`concerned_for`);
2. skips a trigger whose own Incident (`NEW_INCIDENT`, `RETRY`, `UNIT_AVAILABLE`) is no longer
   open, and never passes a `COMPLETE` or `CANCELLED` Incident to a cycle (1.13);
3. logs, with its type and Clock time, a trigger whose Concerned_Incident is `NEEDS_OPERATOR` or
   `AGENT_TIMEOUT`, and starts no cycle for it (4.11); after Incident_Retry the status is
   `OPEN`/`IN_PROGRESS` and the `RETRY` trigger starts a cycle;
4. sets `WAITING_FOR_UNIT` and starts no cycle when no Unit is an Available_Unit (the Holding_Unit
   and the other Unit both unavailable; a halt-latched Unit is not available, 4.7). A watcher
   enqueues `UNIT_AVAILABLE` for that Incident on the first commit in which a Unit is available;
5. otherwise runs `BaseForemanAgent.run_cycle` with the snapshot-backed `LedgerStreak`.

Feeders read World_State_Graph triggers and changes:

- Foreman triggers (4.1) are enqueued in arrival order; `RECOVERY_BLOCKED`, `UNIT_RELEASED`, and
  other producers call `enqueue` directly.
- A `CMD_REJECTED` for a command of an approved Tool_Call is handled on arrival, inside or between
  cycles: the runner submits `CompensateCmdRejected` (so apps release Reserved_Edges or roll back,
  15.10, 16.14, before the next cycle starts) and records `REJECTION(CMD_REJECTED)` in the
  Incident's ledger, which marks the approval answered. When that brings the streak to 3, the
  World_State_Graph sets `NEEDS_OPERATOR` in the same update and the runner ends any cycle running
  for that Incident (4.5).
- Battery readings crossing an app threshold downward become `BATTERY_THRESHOLD` triggers.

`cancel_all()` (reset, 12.7) and `cancel_for_incident(id)` (Incident_Cancel, 24.6) end the running
cycle without publishing its pending Tool_Calls.

LLM limits (26.3-26.5, 26.10): the runner owns the run's `TokenBudget` and passes it to every
cycle, so the totals live outside the snapshot and survive a reset (12.7). With a
`CycleRateLimiter`, a head trigger that would start an LLM_Driven_Cycle stays queued while the
limit is reached; the runner sleeps on the Clock until the earliest allowed start and then starts
the cycle. Triggers are never dropped or reordered.

Agent mode (26.6, 26.7, 26.11): the runner holds the `AgentMode`, outside the snapshot, so a
reset leaves it unchanged (12.7). With `run_mode=SIM` and a Scripted_Fallback_Policy in the
Foreman's deps, a run with no LLM configured starts in `SCRIPTED_FALLBACK`, and a cycle that
ends `FALLBACK_SWITCH` (Run_Token_Budget exhausted) switches the mode for the rest of the run and
re-queues its trigger at the head when it had a Concerned_Incident, so the Incident's new cycle
starts next. In `HARDWARE` (or with no `run_mode`) there is no fallback: the Foreman ends such
cycles `AGENT_TIMEOUT` with `NO_LLM_CONFIGURED` or `BUDGET_EXHAUSTED`. Scripted cycles do not
count toward the Cycle_Rate_Limit. Every mode switch is reported through `on_engine_status`
(the Dashboard's `engine_status`); the initial status is reported on `start()`.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

import structlog

from core_engine.agent.budget import CycleRateLimiter, TokenBudget
from core_engine.agent.fallback import AgentMode, EngineStatus, ModeReason, initial_agent_mode
from core_engine.agent.foreman import BaseForemanAgent
from core_engine.agent.graph import CancelToken, CycleOutcome, LedgerStreak
from core_engine.agent.triggers import (
    BatteryThresholdDetector,
    CommandIndexLike,
    TriggerQueue,
    is_foreman_trigger,
    unit_available_trigger,
)
from core_engine.clock import Clock
from core_engine.world_state.graph import (
    Change,
    CompensateCmdRejected,
    Mutation,
    MutationResult,
    SetIncidentStatus,
    Subscription,
)
from core_engine.world_state.models import IncidentStatus, WorldSnapshot
from core_engine.world_state.predicates import available, is_open
from core_engine.world_state.reducer import Trigger

__all__ = ["CycleRunner", "LoggedTrigger", "RunnerWorld", "STUCK_STATUSES"]

_log = structlog.get_logger(__name__)

STUCK_STATUSES: Final = frozenset({IncidentStatus.NEEDS_OPERATOR, IncidentStatus.AGENT_TIMEOUT})
_OWN_INCIDENT_KINDS: Final = frozenset({"NEW_INCIDENT", "RETRY", "UNIT_AVAILABLE"})
_HISTORY: Final = 500


class RunnerWorld(Protocol):
    """What the CycleRunner needs from the World_State_Graph."""

    def current(self) -> WorldSnapshot: ...

    async def submit(self, m: Mutation) -> MutationResult: ...

    def subscribe_triggers(self) -> Subscription[Trigger]: ...

    def subscribe_changes(self) -> Subscription[Change]: ...


class _CommandIndexSource(Protocol):
    @property
    def command_index(self) -> CommandIndexLike: ...


@dataclass(frozen=True)
class LoggedTrigger:
    """A trigger the runner logged instead of reasoning about (4.11) or skipped."""

    kind: str
    incident_id: str | None
    status: str | None
    at: float
    reason: str


@dataclass
class _Running:
    task: asyncio.Task[CycleOutcome]
    cancel: CancelToken
    incident_id: str | None


class CycleRunner:
    def __init__(
        self,
        foreman: BaseForemanAgent,
        world: RunnerWorld,
        publisher: _CommandIndexSource,
        clock: Clock,
        *,
        battery_thresholds: Sequence[int] | None = None,
        on_outcome: Callable[[CycleOutcome], None] | None = None,
        budget: TokenBudget | None = None,
        rate_limiter: CycleRateLimiter | None = None,
        run_mode: str | None = None,
        on_engine_status: Callable[[EngineStatus], None] | None = None,
        llm_provider: str | None = None,
        llm_model: str | None = None,
    ) -> None:
        # Fallback only in SIM, and only with a registered policy (26.6, 26.7). `run_mode` is a
        # `RunMode` (a StrEnum) or its string value; None means no fallback.
        sim = run_mode is not None and str(run_mode) == "SIM"
        self._fallback_enabled = sim and foreman.has_fallback_policy
        if sim and not foreman.has_fallback_policy:
            _log.warning("scripted_fallback_unavailable", reason="no Scripted_Fallback_Policy in ForemanDeps")
        mode, reason = initial_agent_mode(
            fallback_enabled=self._fallback_enabled, llm_configured=foreman.llm_configured
        )
        # The LLM's name is reported only when a chat model was built (30.4); the values are
        # the provider and model names from settings, never the API key.
        self._llm_provider = llm_provider if foreman.llm_configured else None
        self._llm_model = llm_model if foreman.llm_configured else None
        self._mode = mode
        self._engine_status = self._make_status(mode, reason, clock.now())
        self._on_engine_status = on_engine_status
        self.engine_status_history: deque[EngineStatus] = deque([self._engine_status], maxlen=_HISTORY)
        self._budget = budget
        self._rate = rate_limiter
        self.rate_waits = 0  # times the head trigger waited for the Cycle_Rate_Limit
        self._foreman = foreman
        self._world = world
        self._publisher = publisher
        self._clock = clock
        self._queue = TriggerQueue()
        self._streak = LedgerStreak(world)
        thresholds = foreman.battery_thresholds() if battery_thresholds is None else battery_thresholds
        self._battery = BatteryThresholdDetector(list(thresholds))
        self._on_outcome = on_outcome
        self._running: _Running | None = None
        self._waiting: set[str] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self._subs: list[Subscription[Any]] = []
        self._idle = asyncio.Event()
        self._idle.set()
        self._busy = 0  # feeder items being handled
        self.outcomes: deque[CycleOutcome] = deque(maxlen=_HISTORY)
        self.logged: deque[LoggedTrigger] = deque(maxlen=_HISTORY)

    # --- lifecycle -----------------------------------------------------------------

    def start(self) -> None:
        if self._tasks:
            return
        triggers = self._world.subscribe_triggers()
        changes = self._world.subscribe_changes()
        self._subs = [triggers, changes]
        self._battery.observe(self._world.current(), self._clock.now())  # baseline
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._feed_triggers(triggers), name="cycle-runner-triggers"),
            loop.create_task(self._feed_changes(changes), name="cycle-runner-changes"),
            loop.create_task(self._loop(), name="cycle-runner"),
        ]
        self._notify_engine_status()

    async def aclose(self) -> None:
        if self._running is not None:
            self._running.cancel.cancel("shutdown")
        for sub in self._subs:
            sub.close()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []

    # --- public API ------------------------------------------------------------------

    @property
    def queue(self) -> TriggerQueue:
        return self._queue

    @property
    def running_incident(self) -> str | None:
        return self._running.incident_id if self._running is not None else None

    @property
    def cycle_running(self) -> bool:
        return self._running is not None

    @property
    def waiting(self) -> frozenset[str]:
        """Incidents in `WAITING_FOR_UNIT` whose `UNIT_AVAILABLE` watcher is armed."""
        return frozenset(self._waiting)

    @property
    def streak(self) -> LedgerStreak:
        return self._streak

    @property
    def budget(self) -> TokenBudget | None:
        """The run's token totals; held here, outside the snapshot, so a reset keeps them."""
        return self._budget

    @property
    def rate_limiter(self) -> CycleRateLimiter | None:
        return self._rate

    @property
    def agent_mode(self) -> AgentMode:
        return self._mode

    @property
    def engine_status(self) -> EngineStatus:
        """The current `engine_status` (`agent_mode`, reason), for Dashboard hello/snapshot."""
        return self._engine_status

    @property
    def fallback_enabled(self) -> bool:
        return self._fallback_enabled

    def _make_status(self, mode: AgentMode, reason: ModeReason, at: float) -> EngineStatus:
        """An `engine_status` for `mode`. Only `LLM` mode names the provider and model (30.4);
        fallback mode carries None for both."""
        if mode is AgentMode.LLM and self._llm_provider is not None:
            return EngineStatus(
                mode, reason, at, llm_provider=self._llm_provider, llm_model=self._llm_model
            )
        return EngineStatus(mode, reason, at)

    def _switch_to_fallback(self, reason: ModeReason) -> None:
        if self._mode is AgentMode.SCRIPTED_FALLBACK:
            return
        self._mode = AgentMode.SCRIPTED_FALLBACK
        self._engine_status = self._make_status(self._mode, reason, self._clock.now())
        self.engine_status_history.append(self._engine_status)
        _log.warning("agent_mode_switched", agent_mode=str(self._mode), reason=str(reason))
        self._notify_engine_status()

    def _notify_engine_status(self) -> None:
        if self._on_engine_status is None:
            return
        try:
            self._on_engine_status(self._engine_status)
        except Exception:
            _log.exception("on_engine_status_failed")

    def enqueue(self, trigger: Trigger) -> None:
        """Queue a Foreman trigger in arrival order (4.9). Non-Foreman triggers are ignored."""
        if not is_foreman_trigger(trigger, self._publisher.command_index):
            return
        self._idle.clear()
        self._queue.put(trigger)

    async def cancel_all(self, reason: str = "reset") -> None:
        """End the running cycle without publishing its pending Tool_Calls and drop queued
        triggers and armed watchers (simulation reset, 12.7). Returns once the cycle ended."""
        while self._queue:
            self._queue.pop_nowait()
        self._waiting.clear()
        self._streak.clear()
        await self._cancel_running(reason, None)

    async def cancel_for_incident(self, incident_id: str, reason: str = "incident_cancel") -> None:
        """End the running cycle if its Concerned_Incident is `incident_id` (24.6). Queued
        triggers stay; they are skipped once the Incident is no longer open."""
        self._waiting.discard(incident_id)
        await self._cancel_running(reason, incident_id)

    async def wait_idle(self, *, rounds: int = 1000) -> None:
        """Test helper: wait until every received trigger and change has been handled and no
        cycle is running."""
        for _ in range(rounds):
            await asyncio.sleep(0)
            if (
                self._idle.is_set()
                and not self._queue
                and self._running is None
                and self._busy == 0
                and all(s.pending() == 0 for s in self._subs)
            ):
                await asyncio.sleep(0)
                if self._idle.is_set() and not self._queue and self._busy == 0:
                    return
        raise TimeoutError("CycleRunner did not become idle")

    # --- feeders -----------------------------------------------------------------------

    async def _feed_triggers(self, sub: Subscription[Trigger]) -> None:
        async for trigger in sub:
            self._busy += 1
            try:
                if trigger.kind == "CMD_REJECTED":
                    await self._on_cmd_rejected(trigger)
                self.enqueue(trigger)
            except Exception:
                _log.exception("cycle_runner_trigger_failed", kind=trigger.kind)
            finally:
                self._busy -= 1

    async def _feed_changes(self, sub: Subscription[Change]) -> None:
        async for change in sub:
            self._busy += 1
            try:
                snap = change.snapshot
                for t in self._battery.observe(snap, self._clock.now()):
                    self.enqueue(t)
                self._check_waiting(snap)
            except Exception:
                _log.exception("cycle_runner_change_failed")
            finally:
                self._busy -= 1

    async def _on_cmd_rejected(self, trigger: Trigger) -> None:
        cid = trigger.command_id
        if cid is None:
            return
        record = self._publisher.command_index.get(cid)
        if record is None:
            return
        if trigger.unit_id is not None:
            r = await self._world.submit(CompensateCmdRejected(trigger.unit_id, cid))  # type: ignore[arg-type]
            if not r.ok:
                _log.info("cmd_rejected_not_compensated", command_id=cid, error=r.error)
        incident_id = self._streak.approved_incident(record.action_id)
        if incident_id is None:
            # Not an approved Tool_Call for an Incident (for example a system RECOVER, 10.13).
            return
        await self._streak.record_rejection(incident_id, "CMD_REJECTED", action_id=record.action_id)
        incident = self._world.current().incidents.get(incident_id)
        if incident is not None and incident.status is IncidentStatus.NEEDS_OPERATOR:
            await self._cancel_running("rejection_streak", incident_id)

    def _check_waiting(self, snap: WorldSnapshot) -> None:
        if not self._waiting:
            return
        units = [u for u in snap.units.values() if available(u)]
        for incident_id in sorted(self._waiting):
            incident = snap.incidents.get(incident_id)
            if incident is None or not is_open(incident):
                self._waiting.discard(incident_id)
                continue
            if units:
                self._waiting.discard(incident_id)
                self.enqueue(unit_available_trigger(incident_id, self._clock.now(), unit_id=units[0].unit_id))

    # --- the cycle loop -------------------------------------------------------------------

    async def _loop(self) -> None:
        while True:
            if not self._queue:
                self._idle.set()
            await self._queue.wait_nonempty()
            self._idle.clear()
            head = self._queue.peek()
            if head is None:
                continue
            try:
                delay = self._rate_delay(head)
            except Exception:
                _log.exception("rate_check_failed", kind=head.kind)
                delay = 0.0
            if delay > 0:
                # 26.10: the head stays queued (nothing dropped or reordered) until the
                # earliest start that keeps the count within the Cycle_Rate_Limit.
                self.rate_waits += 1
                _log.info("cycle_rate_limited", kind=head.kind, wait_s=delay)
                await self._clock.sleep(delay)
                continue
            trigger = self._queue.pop_nowait()
            try:
                await self._handle(trigger)
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.exception("cycle_failed", kind=trigger.kind)

    def _llm_driven(self) -> bool:
        """True when the next cycle is an LLM_Driven_Cycle (scripted cycles are not, 26.10)."""
        return self._mode is AgentMode.LLM and self._foreman.llm_configured

    def _rate_delay(self, trigger: Trigger) -> float:
        """Seconds the head trigger must wait before its LLM_Driven_Cycle may start; 0 when it
        would start no cycle or the limit allows it now."""
        if self._rate is None or not self._llm_driven():
            return 0.0
        decision, _, _ = self._classify(trigger, self._world.current())
        if decision != "CYCLE":
            return 0.0
        now = self._clock.now()
        return max(0.0, self._rate.earliest_start(now) - now)

    def _classify(
        self, trigger: Trigger, snapshot: WorldSnapshot
    ) -> tuple[str, str | None, Any]:
        """What `_handle` does with `trigger` on `snapshot` (no side effects): one of
        `NOT_OPEN`, `STUCK`, `WAITING`, `CYCLE`, with the Concerned_Incident and its status."""
        incident_id = self._foreman.concerned_for(trigger, snapshot)
        incident = snapshot.incidents.get(incident_id) if incident_id is not None else None
        if trigger.kind in _OWN_INCIDENT_KINDS and (incident is None or not is_open(incident)):
            return "NOT_OPEN", trigger.incident_id, incident.status if incident else None
        if incident is not None and not is_open(incident):
            incident_id, incident = None, None  # never reason about a terminal Incident (1.13)
        if incident is not None and incident.status in STUCK_STATUSES:
            return "STUCK", incident_id, incident.status
        if incident is not None and not any(available(u) for u in snapshot.units.values()):
            return "WAITING", incident_id, incident.status
        return "CYCLE", incident_id, None

    def _log_trigger(self, trigger: Trigger, incident_id: str | None, status: Any, reason: str) -> None:
        entry = LoggedTrigger(trigger.kind, incident_id, None if status is None else str(status), self._clock.now(), reason)
        self.logged.append(entry)
        _log.info(
            "trigger_not_reasoned",
            kind=trigger.kind,
            incident_id=incident_id,
            status=entry.status,
            at=entry.at,
            reason=reason,
        )

    async def _handle(self, trigger: Trigger) -> None:
        snapshot = self._world.current()  # the cycle-start snapshot (4.1)
        decision, incident_id, status = self._classify(trigger, snapshot)
        if decision == "NOT_OPEN":
            self._log_trigger(trigger, incident_id, status, "INCIDENT_NOT_OPEN")
            return
        if decision == "STUCK":
            self._log_trigger(trigger, incident_id, status, "AWAITING_OPERATOR")  # 4.11
            return
        if decision == "WAITING":
            await self._set_waiting(incident_id)  # type: ignore[arg-type]
            return

        if self._rate is not None and self._llm_driven():
            self._rate.record_start(self._clock.now())  # an LLM_Driven_Cycle starts (26.10)
        cancel = CancelToken()
        task = asyncio.ensure_future(
            self._foreman.run_cycle(
                trigger,
                snapshot=snapshot,
                incident_id=incident_id,
                resolve_incident=False,
                cancel=cancel,
                streak=self._streak,
                budget=self._budget,
                mode=self._mode,
                fallback_on_exhaustion=self._fallback_enabled,
            )
        )
        self._running = _Running(task, cancel, incident_id)
        try:
            outcome = await asyncio.shield(task)
        finally:
            self._running = None
        self.outcomes.append(outcome)
        if outcome.end == "FALLBACK_SWITCH":
            # 26.6: fall back for the rest of the run; the ended cycle's Concerned_Incident gets
            # a new cycle next (its trigger arrived before every queued one).
            self._switch_to_fallback(ModeReason.BUDGET_EXHAUSTED)
            if outcome.incident_id is not None:
                self._idle.clear()
                self._queue.put_front(trigger)
        if self._on_outcome is not None:
            try:
                self._on_outcome(outcome)
            except Exception:
                _log.exception("on_outcome_failed")

    async def _set_waiting(self, incident_id: str) -> None:
        r = await self._world.submit(SetIncidentStatus(incident_id, IncidentStatus.WAITING_FOR_UNIT))
        if not r.ok:
            _log.warning("waiting_for_unit_refused", incident_id=incident_id, error=r.error)
            return
        self._waiting.add(incident_id)
        _log.info("incident_waiting_for_unit", incident_id=incident_id)
        self._check_waiting(self._world.current())  # a Unit may have become available meanwhile

    async def _cancel_running(self, reason: str, incident_id: str | None) -> None:
        running = self._running
        if running is None:
            return
        if incident_id is not None and running.incident_id != incident_id:
            return
        running.cancel.cancel(reason)
        try:
            await asyncio.shield(running.task)
        except Exception:
            pass

