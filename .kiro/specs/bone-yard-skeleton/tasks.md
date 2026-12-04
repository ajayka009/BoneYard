# Implementation Plan: BONE-YARD Skeleton

## Overview

The workspace has no implementation yet, so this plan builds everything from scratch in Python 3.12 (asyncio, LangGraph, aiomqtt 2.x, FastAPI, Pydantic v2, hypothesis), TypeScript + Lit for the Dashboard, and C++17/PlatformIO for the ESP32 firmware, as fixed in the design's technology table.

The plan has three phases:

- **Phase A, `/skeleton-core`** (tasks 1–17). Order follows dependencies: scaffolding, steering files, and Boundary_Check first so every later task is checked against them; then contracts, world state, planner, gate and publisher (including the `HALT` path, the `HALT_LATCHED` rule, and the publisher's latch check), Foreman and AppPlugin (including the Rejection_Streak ledger, LLM limits, and the Scripted_Fallback_Policy switch), simulator and testkit, Dashboard (including the control rate limiter and the Operator-control components), Operator controls and run-mode safety (including Incident_Retry/Incident_Cancel, E-Stop and Halt_Latch controls, and the RecoveryCoordinator), the **One-Click Demo Scenarios core** (task 13), edge firmware and conformance, the optional MAVLink_Bridge, and the Test_Hook.
- **Phase B, `/app1-yard-dispatcher`** (tasks 18–20), including the Manifest_Route_Command lifecycle, `CMD_REJECTED`/`HALTED` reservation releases, Incident_Cancel effects, and `YardScriptedFallbackPolicy`, ending with the **One-Click Demo Scenarios: App 1 presets** (task 19).
- **Phase C, `/app2-drone-dfr-utm`** (tasks 21–23), including the `CMD_REJECTED` rollback, latch-aware handoff, Incident_Cancel effects, and `DfrScriptedFallbackPolicy`, ending with the **One-Click Demo Scenarios: App 2 presets** (task 22).
- **Phase D, demo readiness** (tasks 24–35). Task 24 records the design changes made while Phases A–C were built (already implemented). Tasks 25–35 add a real editable install, the SIM-only Embedded_Broker, reset isolation, the Judge reconnect control, the wayside `COMPLETE` retry, the optional Anthropic LLM path, the one-command Demo_Launcher, live smoke tests, and the README runbook (Requirements 27–34).

Lean scope (requirements D19): firmware tasks 14.3–14.12 and all MAVLink_Bridge tasks 15.x are **DEFERRED**. Their text is kept unchanged and labelled. They keep their original waves (26–31) in the dependency graph, because the graph follows document order; a scheduler must skip every task labelled DEFERRED. Do not start them as part of the lean release.

Phase D conventions, for the implementer:

- Run every command from the repository root `/Users/vijayaallam/Desktop/BoneYard/BoneYard`. Use `.venv/bin/python -m pytest ...`, never `uv run` (it hangs on this machine; design Open Item 21).
- Do one sub-task at a time, in numeric order. Each sub-task names every file it may touch. Do not change other files except to fix a test that the sub-task's change breaks, and say so in the task report.
- Keep the steering rules: only the CommandPublisher publishes to `.../cmd`; `/skeleton-core` never imports `yard_dispatcher` or `drone_dfr_utm`; apps never import each other; gate subclasses only override `check_domain_rules`; `core_engine/scenarios/` imports only `core_engine.scenarios.*`, `core_engine.world_state`, `core_engine.clock`.
- Finish each sub-task by running its verification commands and `.venv/bin/python -m pytest skeleton-core/tests/test_boundary_live.py -q`.

Conventions used by every task:

- Each property test implements exactly one design Correctness Property and carries the tag comment `# Feature: bone-yard-skeleton, Property N: <title>`, with at least 100 examples (hypothesis profiles `dev`/`hook` = 100, `ci` = 300).
- Property tests that need a concrete gate or app state are written once as importable modules under `boneyard_testkit/core_props/` (one module per property) and run against `BasePolicyGate` in core tests; the app suites import and run them against `PTCBlockSignalingGate` (task 18.12) and `UTMAirspacePolicyGate` (task 21.15).
- Demo_Scenario_Runner property tests live in the `boneyard_testkit/runner_props/` package (one module per property, a small refinement of the design's single `runner_props.py` so the modules can be written in parallel). Both app suites import them (tasks 19.3, 22.3).
- The D18 property tests (Properties 60, 61, 67, 68, 69, 70, 71, 72) live in the `boneyard_testkit/d18_props/` package, one module per property, the same refinement of the design's single `d18_props.py`. Core tests run them against `BasePolicyGate` and the test plugin; both app suites run them against their own gate and plugin (tasks 18.12, 21.15).
- For the same reason, the design's single `strategies.py` is split into the `boneyard_testkit/strategies/` package (`messages.py`, `core.py`, `controls.py`, `scenarios.py`). The `boneyard_testkit/core_props/` package is a refinement too. The package `boneyard_testkit` lives in the folder `skeleton-core/testkit/`, as in the design.
- Boundary_Check self-test fixtures are string literals or `.pyfixture` files, never `.py` files.
- `InMemoryBroker` is created with the MQTT transport (task 4.3) and `ScriptedChatModel` with the Foreman graph (task 7.3), because the earliest tests need them; task 9.3 completes the testkit with the full-stack `ScenarioHarness`.

## Tasks

### Phase A: skeleton-core

- [x] 1. Repository scaffolding, steering files, and Boundary_Check
  - [x] 1.1 Create the uv workspace and package layout
    - Root `pyproject.toml` declaring a uv workspace with members `skeleton-core`, `app1-yard-dispatcher`, `app2-drone-dfr-utm`; shared ruff/mypy/pytest config; `.gitignore` covering `.venv`, `.env`, `deploy/hardware/secrets/`, `test-reports/`, `node_modules`, `build`
    - `skeleton-core/pyproject.toml` (distribution `boneyard-core`) exposing packages `contracts`, `core_engine`, `ui_components`, `virtual_hardware` (folder `edge_nodes/virtual_hardware/`), `mavlink_bridge` (folder `edge_nodes/mavlink_bridge/`, optional extra `mavlink` pulling `pymavlink`), `boneyard_testkit` (folder `testkit/`); dependencies `langgraph`, `langchain-core`, `aiomqtt>=2,<3`, `fastapi`, `uvicorn`, `pydantic>=2`, `pydantic-settings`, `jsonschema`, `structlog`; dev deps `pytest`, `pytest-asyncio`, `hypothesis`
    - Empty package `__init__.py` files for every package and subpackage named in the design's repository structure, including `core_engine/operator/`, `boneyard_testkit/core_props/`, `boneyard_testkit/runner_props/`, `boneyard_testkit/d18_props/`, `boneyard_testkit/strategies/`
    - `skeleton-core/tests/conftest.py` registering hypothesis profiles `dev`, `hook` (100 examples) and `ci` (300), all `deadline=None`, `print_blob=True`; asyncio mode auto
    - _Requirements: 21.1, 21.8_

  - [x] 1.2 Add broker configurations and credential tooling
    - `skeleton-core/broker/mosquitto.sim.conf` and `mosquitto.hosted.conf` (listener 127.0.0.1:1883 only, no `connection` bridge stanza), `mosquitto.hardware.conf` (`allow_anonymous false`, `password_file`, `acl_file`), and the ACL template `acl.hardware` exactly as in the design
    - `deploy/hardware/make_credentials.py` generating per-device passwords and ACL into `deploy/hardware/secrets/` (git-ignored)
    - _Requirements: 11.4, 11.8_

  - [x] 1.3 Write the Kiro steering files
    - `/.kiro/steering/boneyard-architecture.md` (`inclusion: always`) stating the six boundary rules of Requirement 20.1, each with its reason, the allowed pattern, and the Boundary_Check rule ID that enforces it
    - `/.kiro/steering/boneyard-testing.md` (`inclusion: always`) stating the PBT tag format, the 100-example minimum, the no-LLM/no-network rule for app suites, and that boundary fixtures must not be `.py` files
    - _Requirements: 20.1, 21.8_

  - [x] 1.4 Implement the AST Boundary_Check
    - `core_engine/boundary/check.py` with `run_boundary_check(repo_root) -> list[Violation]` using only `ast`; scan every `*.py` under the three folders (excluding `.venv`, `build`, `node_modules`)
    - Rules `APP_MQTT`, `CORE_IMPORTS_APP`, `GATE_OVERRIDE` (transitive subclasses via a class index with import-alias resolution; core-rule names read from `base_policy_gate.py` methods decorated `@core_rule` or `@final`, with an empty set while that file does not exist yet), `APP_CROSS_IMPORT`, `PUBLISHER_PRIVATE`, `BRIDGE_PUBLISH`, `RUNNER_ISOLATION`; `SyntaxError` reported as a violation with the path
    - Resolve relative imports to absolute module names before matching, so `core_engine.scenarios.actions` (allowed for the runner) is never confused with `core_engine.actions` (forbidden by `RUNNER_ISOLATION`)
    - `Violation(rule, path, line, detail)`; `GATE_OVERRIDE` detail names the subclass and method
    - Add `skeleton-core/tests/test_boundary_live.py` that runs the check on the real repository and fails listing every violation
    - _Requirements: 20.2, 20.3, 20.4, 20.5, 20.6, 20.7, 20.8, 20.9, 20.10_

  - [ ]* 1.5 Write property test for Boundary_Check
    - **Property 50: Boundary_Check finds every injected violation**
    - Generate clean module trees in a temp dir, inject violations from every rule (including override through an intermediate class and an unparseable module), assert exactly the injected set is reported
    - **Validates: Requirements 20.2, 20.3, 20.4, 20.5, 20.6, 20.7, 20.8, 20.9, 20.10**

  - [ ]* 1.6 Write smoke test for the steering files
    - `skeleton-core/tests/test_steering.py`: both files exist in `/.kiro/steering/` with `inclusion: always`; `boneyard-architecture.md` states all six rules of 20.1, each naming its Boundary_Check rule ID
    - _Requirements: 20.1_

- [x] 2. Contracts and Message_Codec
  - [x] 2.1 Author the versioned JSON Schemas and golden vectors
    - `contracts/schemas/defs.v1.json` (`NodeName`, `EdgeId`, `UnitId`, `FlightLevel`, `CommandId`) and `telemetry.v1.json`, `event.v1.json` (`oneOf` by `type`), `unit-cmd.v1.json` (`oneOf` by `cmd`, waypoints 1–16, optional `flight_level_ft`, `end_action` default `HOLD`), `sector-alert.v1.json`, `sector-cmd.v1.json` (`COMPLETE` only for D2, `PAD_STATE` only for A1/A4); all draft 2020-12, `additionalProperties: false`, required `schema` field
    - Unit commands include `HALT` (no fields, valid in every Unit_Status); events include `HALTED` (`command_id`, `node`, `edge_id` empty at a Node, `flight_level_ft`, no `cause`), `FAULT_OBSTACLE.cause`, and the full `CMD_REJECTED.reason` enum of the design (including `UNIT_FAULTED`)
    - `contracts/vectors/` with valid and invalid payload files per topic kind (including `HALT` and `HALTED` at a Node and on an Edge), shared with firmware tests
    - _Requirements: 2.1, 2.11, 7.5, 7.14_

  - [x] 2.2 Implement typed messages and the MessageCodec
    - `contracts/messages.py`: Pydantic v2 models for every topic kind, event type, and command
    - `contracts/codec.py`: `parse(topic, payload)` pipeline (size ≤ 4,096 → UTF-8 JSON → topic pattern and `{id}`/`{zone}` segment check → schema-version lookup → jsonschema validation → payload identifier equals topic segment → model) returning `CodecError(topic, field_or_failure_type, detail)`; `serialize(topic, message)` with schema validation and compact sorted JSON
    - _Requirements: 2.2, 2.3, 2.4, 2.6, 2.7, 2.8_

  - [ ]* 2.3 Write property test for message round trip
    - Create `boneyard_testkit/strategies/messages.py` (valid typed messages per topic kind)
    - **Property 1: Message round trip**
    - **Validates: Requirements 2.2, 2.6, 2.8, 2.11**

  - [ ]* 2.4 Write property test for invalid payloads
    - **Property 2: Invalid payloads produce errors, never messages**
    - Also run the golden invalid vectors from `contracts/vectors/` as examples
    - **Validates: Requirements 2.3, 2.4, 2.7**

- [x] 3. Grid model, Clock, and settings
  - [x] 3.1 Implement the Grid and Clock
    - `core_engine/grid.py`: `NodeName`, `edge_id`, the 24 `EDGES`, lexicographically sorted `ADJ`, `BASE_NODES`, `HOME`, `SECTOR_NODES` (D1)
    - `core_engine/clock.py`: `Clock` protocol (`now()`, `async sleep()`), `SystemClock`
    - `boneyard_testkit/fake_clock.py`: `FakeClock` resolving sleepers on `advance()`
    - _Requirements: 1.1_

  - [x] 3.2 Implement BoneyardSettings with startup validation
    - `core_engine/settings.py` (pydantic-settings, prefix `BONEYARD_`): `RUN_MODE`, `APP`, `HOSTED`, `OPERATOR_TOKEN`, `VERTICAL_CONFLICT_BAND_FT`, `SIM_STEP_INTERVAL_S`, `SIM_AIRBORNE_DRAIN`, `OVERWATCH_DURATION_S`, `RECOVERY_WAIT_TIMEOUT_S` (default 60), `CYCLE_TOKEN_CAP` (8,000), `CYCLE_RATE_LIMIT` (12), `RUN_TOKEN_BUDGET` (2,000,000), `CONTROL_RATE_LIMIT` (10), `LLM_MAX_OUTPUT_TOKENS` (1,024), `VERTIPORT_PADS`, broker and LLM settings (absent provider or credentials = "no LLM configured"); operator token, broker password, and LLM credentials held as `SecretStr` and never logged
    - `BoneyardSettings.load()` collects every invalid setting into one error list (missing or bad Run_Mode/App, band outside 0–1,000, HARDWARE without token, token shorter than 32 characters, hosted with HARDWARE, step interval outside 0.5–10, drain not integer 0–10, Recovery_Wait_Timeout not a number or outside 10–600 s, Cycle_Token_Cap / Cycle_Rate_Limit / Run_Token_Budget not positive integers, Run_Token_Budget below Cycle_Token_Cap, Control_Rate_Limit not an integer 1–100, `LLM_MAX_OUTPUT_TOKENS` not below Cycle_Token_Cap); absent token-limit settings take their defaults; settings object is frozen
    - _Requirements: 10.14, 11.1, 11.2, 11.3, 12.9, 26.1, 26.2_

  - [ ]* 3.3 Write unit tests for Grid and settings
    - 16 Nodes, 24 Edges, `edge_id` ordering, adjacency sorting; each invalid setting is named in the error list, including the Recovery_Wait_Timeout and token/rate-limit settings; defaults applied when absent
    - _Requirements: 1.1, 10.14, 11.2, 12.9, 26.1, 26.2_

- [x] 4. World_State_Graph
  - [x] 4.1 Implement snapshot models and shared predicates
    - `core_engine/world_state/models.py`: `UnitStatus`, `UnitState` (including `halted_edge`, `far_node`, `last_route_complete`, `active_route`, `halt_latch`, `recovery_pending`, `last_recover_rejection`), `RecoveryCause`, `RecoveryPending`, `LockReason`, `IncidentStatus` (including `CANCELLED`; `TERMINAL = {COMPLETE, CANCELLED}`), `AgentTimeoutCause`, `StreakEntry`, `Cancellation`, `Incident` (with `timeout_cause`, `streak_log`, `cancellation`), `WorldSnapshot` (frozen, `version`, `ext`), `to_json`/`from_json`, initial snapshot (Units at A1/A4, IDLE, battery 100, null Flight_Levels, no Halt_Latch set)
    - `core_engine/world_state/predicates.py`: `available` (also requires no Halt_Latch), `airborne`, `occupied`, `vertical_conflict`, `route_elements`, `edge_conflict`, `is_open`
    - `WorldStateExtension` abstract base (`key`, `initial`, `on_unit_event`, `on_unit_status`, `on_reset`, `on_incident_cancel`) with Pydantic-model state
    - _Requirements: 1.1, 1.14, 2.9, 4.12, 5.3, 5.12_

  - [x] 4.2 Implement the pure unit-message reducer
    - `core_engine/world_state/reducer.py`: `reduce(snapshot, msg, now) -> (snapshot', triggers, log)` implementing the design's reducer rules table (sequence discard except `STATUS_OFFLINE`, OFFLINE→AWAITING_RESTORE on telemetry, FAULT_OBSTACLE lock with first-reason-wins, `far_node`, POSITION_LOST, NODE_REACHED, ROUTE_COMPLETE, RECOVERED, sector alert create/duplicate against Open_Incidents only, unknown-identifier discard with the FAULT_OBSTACLE exception)
    - `HALTED` rules: log only while `OFFLINE` or `AWAITING_RESTORE`; otherwise apply Node, Edge_ID, Flight_Level, clear `active_route`, set `FAULTED` halted on the Edge (keeping `halted_edge`/`far_node`) when the Edge_ID is non-empty or the Unit was `FAULTED`, else `IDLE`; Locked_Edges unchanged; emit a `HALTED` trigger
    - `CMD_REJECTED` rules: for a command of an approved action, clear a matching `active_route` and emit a `CMD_REJECTED` trigger carrying the command id (Concerned_Incident lookup and streak entry happen in the CycleRunner, task 7.4); unknown command ids are logged only
    - No reducer rule reads or writes `halt_latch`
    - _Requirements: 1.2, 1.3, 1.5, 1.6, 1.7, 1.8, 1.9, 1.10, 1.11, 1.12, 1.14, 10.6_

  - [x] 4.3 Implement MqttTransport, InMemoryBroker, and MqttIngress
    - `core_engine/mqtt/transport.py`: `MqttTransport` protocol (`connect(client_id, will, keepalive)`, `publish`, `messages`, `abort`), `SubscribeOnlyTransport` view, aiomqtt 2.x adapter whose `abort()` closes the socket without DISCONNECT; keepalive ≤ 5 s; on Broker loss the Core_Engine client reconnects with exponential backoff 0.5–5 s and resubscribes
    - `boneyard_testkit/broker.py`: `InMemoryBroker` with QoS semantics, topic wildcards, and Last Will delivered as soon as a connection is aborted
    - `core_engine/world_state/ingress.py`: `MqttIngress` parses with the codec, logs topic and error on `CodecError`, discards, and continues
    - _Requirements: 2.5, 2.10_

  - [x] 4.4 Implement the WorldStateGraph actor and StalenessMonitor
    - `core_engine/world_state/graph.py`: single-writer inbox of `Mutation` items, copy-on-write draft transaction, extension hooks on the same draft, one commit per mutation; mutations `ApplyUnitMessage`, `ApplySectorAlert`, `MarkStale`, `AppTick`, `SetIncidentStatus(incident_id, status, cause)` (refuses to change a `COMPLETE` or `CANCELLED` Incident; records the Agent_Timeout_Cause with `AGENT_TIMEOUT` in the same update), `Reset` (canonical state with no Halt_Latch and no Recovery_Pending, clears all Incidents and extension state via `on_reset`)
    - `subscribe_changes()` with one unbounded queue per subscriber (every commit delivered in order, carrying snapshot and version); `subscribe_triggers()`
    - `core_engine/world_state/staleness.py`: checks every 250 ms on the Clock, marks Stale after 3 s without telemetry, leaves Unit_Status unchanged
    - _Requirements: 1.2, 1.4, 1.9, 1.13, 4.12, 12.7_

  - [ ]* 4.5 Write shared hypothesis strategies
    - `boneyard_testkit/strategies/core.py`: `nodes`, `bad_nodes`, `edge_sets`, `routes` (1–8 waypoints incl. non-adjacent and non-Grid), `unit_states` (every status × Stale, batteries forcing 14, 15, 29, 30, 34, 35), `flight_levels`, `bands`, `snapshots`, `occupancy`, `tool_calls`, `message_streams`
    - Smoke test drawing 2,000 examples and asserting every listed boundary value and status appears
    - _Requirements: 21.1_

  - [ ]* 4.6 Write property test for snapshot round trip
    - **Property 3: Snapshot round trip**
    - **Validates: Requirements 2.9**

  - [ ]* 4.7 Write property test for the reducer against a reference fold
    - **Property 4: World-state reducer matches the reference model**
    - Reference fold written independently in `skeleton-core/tests/reference_reducer.py`
    - Include `HALTED` at a Node, on an Edge, while `FAULTED`, and while `OFFLINE`/`AWAITING_RESTORE`, and assert every Halt_Latch is unchanged
    - **Validates: Requirements 1.2, 1.3, 1.5, 1.6, 1.10, 1.11, 1.12, 1.14, 2.5, 10.6**

  - [ ]* 4.8 Write property test for Incident uniqueness
    - Sequences of alerts plus completions and cancellations applied through `SetIncidentStatus`; an alert creates an Incident only when no Open_Incident (neither `COMPLETE` nor `CANCELLED`) exists
    - **Property 5: One open Incident per Sector**
    - **Validates: Requirements 1.7, 1.8**

  - [ ]* 4.9 Write property test for staleness
    - **Property 6: Staleness follows the 3 s rule**
    - **Validates: Requirements 1.4, 1.9**

- [x] 5. Path_Planner
  - [x] 5.1 Implement occupancy-aware Path_Planner
    - `core_engine/planning/path_planner.py`: `exclusions(snapshot, unit_id, flight_level, band)` using the shared `occupied` and `vertical_conflict` predicates (start Node never excluded); `plan(start, dest, excluded_nodes, excluded_edges)` with BFS from `dest` and lexicographically smallest greedy walk; `None` when unreachable
    - _Requirements: 3.2, 3.3, 3.4, 3.6, 3.10_

  - [ ]* 5.2 Write property test for the Path_Planner
    - **Property 7: Path_Planner returns the lexicographically first shortest Route that avoids the exclusions**
    - Reference enumerates all simple paths of the reduced Grid by DFS
    - **Validates: Requirements 3.2, 3.3, 3.4, 3.6**

  - [ ]* 5.3 Write unit tests for the demo and bypass Routes
    - Every row of the design's PathPlanner examples table, including the D17 (a) bypass Routes and the App 2 RTH example
    - _Requirements: 3.10_

- [x] 6. BasePolicyGate, action pipeline, and Command_Publisher
  - [x] 6.1 Implement action models and the ActionResolver
    - `core_engine/actions/models.py`: `ToolCall`, `RouteCommand`, `RecoverCommand`, `HaltCommand`, `AuxCommand`, `SectorCommand`, `ProposedAction` (with `command_ids` allocated by the resolver as `f"{run_id}-{counter:06d}"`, `origin`, `incident_id`, `session`, and `digest()` over canonical JSON of tool, args, commands, and command ids), `ValidationResult`, `ReasonCode` enum with every code of the design's reason-code table (including `HALT_LATCHED`, `RATE_LIMITED`, and the Agent_Timeout_Causes)
    - `core_engine/actions/tools.py`: `ToolSpec` (`name`, `args_model`, `routing`, `derive_commands`, `apply_effects`, `compensate`, `unlocks_edges` flag) and `ToolRegistry`
    - `core_engine/actions/resolver.py`: argument-schema parse (failure → no commands, gate rejects), Path_Planner routing with the commanded Flight_Level, `NO_ROUTE` result naming start and destination, supplied-route copy
    - _Requirements: 3.2, 3.4, 3.5, 5.6_

  - [x] 6.2 Implement BasePolicyGate
    - `core_engine/gate/base_policy_gate.py`: `@final validate_action` template method running `_rule_invalid_action`, `_rule_halt_latched`, `_rule_unit_unavailable`, `_rule_battery_low`, `_rule_edge_locked`, `_rule_edge_conflict` (decorated `@core_rule`) in the 5.10 order (`HALT_LATCHED` once per action over every targeted Unit, the rest per derived command), then `check_domain_rules` only if all pass; `GATE_ERROR` on any exception; `_result` builds one well-formed `ValidationResult` with `action_digest`
    - `HALT` path: `@final _decide_halt` (also a core-rule name) for `__halt__` with `origin=SYSTEM` approves any well-formed `HALT` naming a Unit in the snapshot whatever its state, rejects others with `INVALID_ACTION`, and never calls `check_domain_rules`
    - `_rule_halt_latched`: rejects any non-`HALT` action that would send `ROUTE`, `RECOVER`, or `AUX_ACTION` to a latched Unit or names it in `unit_id`, `to_unit`, or `relief_unit`; `from_unit` / `outgoing_unit` exempt
    - `__init_subclass__` raises `TypeError` when a subclass defines `validate_action`, `_result`, `_decide_halt`, or a core-rule name; failed-party exemptions for `from_unit` / `outgoing_unit`; Return_To_Base_Route exemption; injected Clock and Vertical_Conflict_Band
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.9, 5.10, 5.11, 5.12, 5.13, 5.14, 5.15, 5.16, 25.4_

  - [x] 6.3 Implement built-in tools and system actions
    - `core_engine/actions/builtins.py`: `get_world_state` (read-only snapshot JSON), `dispatch_unit` (Path_Planner, `ROUTE` with no FL and `HOLD`), `lock_corridor_edge` (lock with reason `lock_corridor_edge` if unlocked, idempotent)
    - System actions with `origin=SYSTEM`, hidden from the LLM and from any Scripted_Fallback_Policy: `__recover__`, `__halt__`, `__sector_complete__`, `__pad_state__`
    - _Requirements: 3.1, 3.5, 3.7, 3.8, 6.7, 25.4_

  - [x] 6.4 Add gated action transactions to the World_State_Graph
    - `ApplyApprovedAction(proposed, gate)` mutation in `world_state/graph.py`: validate against the current snapshot and apply `ToolSpec.apply_effects` in one transaction; an exception in an effect aborts the transaction and converts the result to `GATE_ERROR`
    - `CompensatePublishFailure(action_id)` mutation calling `ToolSpec.compensate` with the pre-approval values in one commit
    - Record the commanded Unit's `active_route` (command id, waypoints, Flight_Level, `end_action`) for an approved `ROUTE`; the reducer clears it on that Unit's `ROUTE_COMPLETE`, and `CompensatePublishFailure` clears it (used by pad state `INBOUND`)
    - `CompensateCmdRejected(unit_id, command_id)` and `CompensateHaltLatched(action_id)` mutations that call the owning `ToolSpec.compensate` hook in one commit, so apps can release Reserved_Edges or roll back Flight_Plan, station, and status
    - _Requirements: 4.3, 5.11, 6.3, 6.8, 8.9, 16.13_

  - [x] 6.5 Implement the CommandPublisher
    - `core_engine/publishing/command_publisher.py`: checks approved flag, `action_id`, digest, and not-yet-published (adding the id before the first attempt); `UNGATED_ACTION` log on failure; reuses the resolver-allocated `command_id`; codec serialization; QoS 1; broker down → discard, log, return `PUBLISH_FAILED`; records `command_id → (action_id, incident_id)` for Concerned_Incident lookup
    - `publish_lock`: for every non-`HALT` unit command, read the Unit's Halt_Latch from `world.current()` and enqueue under the lock with no `await` between check and enqueue; a latched Unit → publish nothing, log the action id with `HALT_LATCHED`, return `HALT_LATCHED`, and submit `CompensateHaltLatched(action_id)`; `HALT` publishes also take the lock
    - It is the only holder of a publishing transport; other components get `SubscribeOnlyTransport`
    - _Requirements: 5.17, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.8_

  - [ ]* 6.6 Write the core reference predicate and model-based gate property
    - `boneyard_testkit/reference_core.py` written from the requirements text, returning the set of violated codes, importing nothing from `core_engine.gate`; test that enforces that import rule
    - `boneyard_testkit/core_props/p14_core_rules.py`
    - Generated snapshots include set and clear Halt_Latches; `reference_core` also gets a separate one-line `HALT` rule used by Property 60
    - **Property 14: Core rules match the reference predicate and order**
    - **Validates: Requirements 3.5, 5.2, 5.3, 5.4, 5.5, 5.6, 5.10, 5.15**

  - [ ]* 6.7 Write property test for well-formed, deterministic gate results
    - `boneyard_testkit/core_props/p13_results.py`
    - **Property 13: Gate results are well formed, deterministic, and pure**
    - **Validates: Requirements 5.1, 5.9**

  - [ ]* 6.8 Write property test for subclass non-weakening
    - `boneyard_testkit/core_props/p15_subclass.py`, parametrized by a gate factory; core tests use a permissive test subclass and a spying domain hook
    - **Property 15: Subclasses cannot weaken the core rules**
    - **Validates: Requirements 5.7, 5.8**

  - [ ]* 6.9 Write property test for fail-closed rule errors
    - `boneyard_testkit/core_props/p16_fail_closed.py`
    - **Property 16: Rule errors fail closed**
    - **Validates: Requirements 5.11**

  - [ ]* 6.10 Write property test for ground-level conflict equivalence
    - `boneyard_testkit/core_props/p17_strict_2d.py`
    - **Property 17: Altitude-aware conflict equals strict 2D on the ground**
    - **Validates: Requirements 5.12**

  - [ ]* 6.11 Write property test for planner and gate agreement
    - `boneyard_testkit/core_props/p51_planner_gate.py`, parametrized by the Path_Planner-routed tools of the active registry
    - **Property 51: Planned Routes pass the spatial core rules**
    - **Validates: Requirements 3.2, 5.2, 5.3**

  - [ ]* 6.12 Write property test for lock idempotence
    - `boneyard_testkit/core_props/p08_locks.py` covering `FAULT_OBSTACLE` and `lock_corridor_edge`, accepting extra lock operations from the app suite (App 2 adds `declare_tfr_airspace`)
    - **Property 8: Locking is idempotent and keeps the first reason**
    - **Validates: Requirements 1.6, 3.7, 3.8, 17.2, 17.3**

  - [ ]* 6.13 Write property test for get_world_state
    - **Property 9: get_world_state is read-only**
    - **Validates: Requirements 3.1**

  - [ ]* 6.14 Write property test for ungated publishing
    - **Property 18: Nothing reaches a cmd topic without a matching approval**
    - Use `InMemoryBroker` as a publish counter
    - **Validates: Requirements 4.3, 6.1, 6.2, 6.3, 6.5**

  - [ ]* 6.15 Write property test for published ROUTE commands
    - `boneyard_testkit/core_props/p19_route_commands.py`, parametrized by the ROUTE-producing tools of the active registry (core: `dispatch_unit`)
    - **Property 19: Published ROUTE commands match the approved action**
    - **Validates: Requirements 6.4, 14.5, 16.4, 16.6**

  - [ ]* 6.16 Write property test for the HALT path
    - `boneyard_testkit/d18_props/p60_halt.py`, parametrized by a gate factory with a recording domain-rule hook; core tests use `BasePolicyGate` and a test subclass
    - Tag: `# Feature: bone-yard-skeleton, Property 60: HALT is always approved and never consults the domain hook`
    - **Property 60: HALT is always approved and never consults the domain hook**
    - **Validates: Requirements 5.7, 5.13, 5.14, 21.17, 25.4**

- [x] 7. AppPlugin interface and BaseForemanAgent
  - [x] 7.1 Implement the AppPlugin protocol, loader, and tool registry build
    - `core_engine/plugin.py`: `AppPlugin` protocol with the hooks of the design's class model (except `scripted_fallback_policy`, added in task 7.6, and `demo_scenarios`, added in task 13.1), `DashboardExtension`, `PanelSpec`, `EventHandler`, `Ticker`; loader resolving `BONEYARD_APP` through the `boneyard.apps` entry-point group (no app imports by name); plugin instantiated with the frozen settings
    - Registry build: built-ins plus `domain_tools()`; duplicate name → startup error naming the tool; assert no tool has `unlocks_edges`
    - _Requirements: 3.9, 4.2, 4.10, 13.5_

  - [x] 7.2 Implement Foreman trigger detection and the TriggerQueue
    - `core_engine/agent/triggers.py`: trigger events for new Incident, `FAULT_OBSTACLE`, `STATUS_OFFLINE`, `POSITION_LOST`, `ROUTE_COMPLETE`, `RECOVERED`, `HALTED`, `CMD_REJECTED` for a command of an approved action, `RECOVERY_BLOCKED`, `UNIT_RELEASED`, Stale, downward battery crossings of app-registered thresholds, and the internal `UNIT_AVAILABLE` and `RETRY`; FIFO `TriggerQueue`
    - `concerned_incident(trigger, snapshot, command_index)`: the Incident an alert created; for a Unit trigger the Open_Incident whose Holding_Unit is that Unit or for which the event's command was issued (via the publisher's `command_id → incident_id` record); otherwise none
    - _Requirements: 4.1, 4.9_

  - [x] 7.3 Implement ScriptedChatModel and the BaseForemanAgent LangGraph graph
    - `boneyard_testkit/scripted_llm.py`: `ScriptedChatModel` (`BaseChatModel` with `bind_tools`, script = `f(trigger, snapshot) -> list[ToolCall]`, scripted `usage_metadata` token counts, optional injected errors and delays)
    - `core_engine/agent/graph.py` and `foreman.py`: `@final build_graph()` with nodes `prepare`, `propose` (LLM call with 15 s `asyncio.wait_for`), `route_after_propose`, `gate_and_execute` (resolve → `ApplyApprovedAction` → publish → `ToolMessage` with `APPROVED`, `PUBLISH_FAILED`, or `HALT_LATCHED`, trace items), `route_after_tools`, `escalate`, `finish`; `finish` sets `AGENT_TIMEOUT` with cause `LLM_ERROR` or `LLM_TIMEOUT` in one update; `__init_subclass__` guard; hooks `system_prompt`, `domain_tools`, `domain_context`, `battery_thresholds`, `focus_incident`
    - _Requirements: 4.2, 4.3, 4.4, 4.5, 4.6, 4.8, 4.12_

  - [x] 7.4 Implement the CycleRunner and the Rejection_Streak ledger
    - `core_engine/agent/streak.py`: pure ledger over `Incident.streak_log` (`APPROVAL(action_id, has_commands)`, `REJECTION(source)`, `RETRY`; `CMD_REJECTED` marks its approval answered); `rejection_streak` counts rejections after the anchor
    - `core_engine/agent/cycle_runner.py`: at most one cycle at a time, FIFO, next cycle within 1 s; cycle-start snapshot; Concerned_Incident per trigger; gate rejections and `CMD_REJECTED` for approved commands (inside or between cycles) recorded in the ledger, streak 3 → end any cycle for that Incident and set `NEEDS_OPERATOR`; triggers whose Concerned_Incident is `NEEDS_OPERATOR` or `AGENT_TIMEOUT` logged with type and Clock time and no cycle started until a `RETRY` trigger; `WAITING_FOR_UNIT` check before `propose` (latched Units are not Available) with a watcher enqueuing `UNIT_AVAILABLE`; never changes a `COMPLETE` or `CANCELLED` Incident; `cancel_all()` (reset) and `cancel_for_incident(id)` (Incident_Cancel) dropping pending tool calls without publishing
    - _Requirements: 1.13, 4.1, 4.5, 4.6, 4.7, 4.9, 4.11, 12.7, 24.6_

  - [x] 7.5 Implement LLM token limits and the cycle rate limit
    - `core_engine/agent/budget.py`: `TokenBudget` (`reserve(prompt_upper_bound, max_output)` → `OK`/`TOKEN_CAP`/`BUDGET_EXHAUSTED`, cap checked first; `settle(input, output)` adding provider counts to cycle and run totals, `TOKEN_ESTIMATE_EXCEEDED` log when over the reservation), `prompt_upper_bound(messages, tools)` (UTF-8 bytes plus 16 per message), `CycleRateLimiter.earliest_start(now)` over LLM_Driven_Cycle starts in the last 60 s
    - Extend the `propose` node: reserve before each request with `max_tokens = LLM_MAX_OUTPUT_TOKENS`; refusal ends the cycle with no further command, `TOKEN_CAP` → Concerned_Incident `AGENT_TIMEOUT` with cause `TOKEN_CAP`
    - Extend the CycleRunner: keep the head trigger queued and sleep on the Clock until the earliest allowed start (no trigger dropped or reordered); token totals held outside the snapshot so a reset leaves them unchanged
    - _Requirements: 4.12, 12.7, 26.3, 26.4, 26.5, 26.10_

  - [x] 7.6 Implement the Scripted_Fallback_Policy protocol and agent mode switch
    - `core_engine/agent/fallback.py`: `ScriptedFallbackPolicy` protocol (`propose(trigger, snapshot, results) -> list[ToolCallSpec]`), `AgentMode` (`LLM`, `SCRIPTED_FALLBACK`) held by the CycleRunner
    - Add `scripted_fallback_policy()` to `AppPlugin`; the loader adds a startup error naming the Active_App when it returns `None` or raises
    - `propose` in `SCRIPTED_FALLBACK` mode calls the policy with no LLM request and no tokens, through the same `gate_and_execute` node
    - `SIM`: start in `SCRIPTED_FALLBACK` when no LLM provider or credentials are configured; on `BUDGET_EXHAUSTED` switch for the rest of the run and re-enqueue the ended cycle's Concerned_Incident within 1 s; `HARDWARE`: no fallback, no request, `AGENT_TIMEOUT` with `BUDGET_EXHAUSTED` or `NO_LLM_CONFIGURED`
    - Emit an `engine_status` change (`agent_mode`, reason) on every switch for the Dashboard
    - `boneyard_testkit/fake_policy.py`: deterministic stub policy for core tests (returned by the test plugin of task 9.3)
    - _Requirements: 26.6, 26.7, 26.8, 26.9, 26.11_

  - [ ]* 7.7 Write property test for battery triggers
    - **Property 10: Battery triggers fire only on downward crossings**
    - **Validates: Requirements 4.1**

  - [ ]* 7.8 Write property test for rejection escalation
    - Independent `boneyard_testkit/reference_streak.py` scanning backwards for the anchor; sequences mix approvals with and without commands, gate rejections, `CMD_REJECTED` inside and between cycles, and `RETRY` ledger entries
    - **Property 11: Rejection_Streak escalates at three**
    - **Validates: Requirements 4.5, 24.1**

  - [ ]* 7.9 Write property test for cycle serialization
    - **Property 12: At most one reasoning cycle, in arrival order**
    - **Validates: Requirements 4.9**

  - [ ]* 7.10 Write unit tests for Foreman edge cases
    - LLM error and 15 s timeout → `AGENT_TIMEOUT` with cause `LLM_ERROR` / `LLM_TIMEOUT` and earlier commands still in effect; reply without Tool_Call ends the cycle; duplicate tool name exits; no unlock tool registered; `WAITING_FOR_UNIT` and re-wake within 1 s; one test per new trigger (`HALTED`, `CMD_REJECTED`, `RECOVERY_BLOCKED`, `UNIT_RELEASED`); trigger for a `NEEDS_OPERATOR` Incident logged, no cycle; missing fallback policy exits naming the Active_App
    - _Requirements: 3.9, 4.1, 4.6, 4.7, 4.8, 4.10, 4.11, 4.12, 26.8_

  - [ ]* 7.11 Write property test for LLM limits
    - `boneyard_testkit/d18_props/p70_llm_limits.py` with a fake LLM reporting generated token counts within the reservation; create `llm_programs()` in `boneyard_testkit/strategies/core.py`
    - Tag: `# Feature: bone-yard-skeleton, Property 70: Token cap, run budget, and cycle rate limit hold`
    - **Property 70: Token cap, run budget, and cycle rate limit hold**
    - **Validates: Requirements 4.12, 26.3, 26.4, 26.5, 26.10, 21.22**

  - [ ]* 7.12 Write property test for the fallback switch
    - `boneyard_testkit/d18_props/p71_fallback.py`, parametrized by the plugin's policy (core: test-plugin policy)
    - Tag: `# Feature: bone-yard-skeleton, Property 71: Scripted fallback switch and determinism`
    - **Property 71: Scripted fallback switch and determinism**
    - **Validates: Requirements 26.6, 26.7, 26.9**

- [x] 8. Checkpoint - Core model, gate, and agent
  - Run `uv run pytest skeleton-core/tests` (includes `test_boundary_live.py`).
  - Ensure all tests pass, ask the user if questions arise.

- [x] 9. Virtual_Hardware_Simulator and testkit harness
  - [x] 9.1 Implement the simulated Unit
    - `virtual_hardware/sim_unit.py`: same command validation and `IDLE`/`MOVING`/`FAULTED` machine as `unit_core` (CMD_REJECTED reasons including `UNIT_FAULTED` for anything but `RECOVER` and `HALT` while `FAULTED`, single-waypoint Route, `RECOVER`), one Edge per step interval, 1 Hz telemetry with shared sequence counter, Flight_Level reporting per 7.12, obstacle halt mid-Edge with `FAULT_OBSTACLE` cause `SIM_OBSTACLE`, kill via `transport.abort()`, Judge battery set, Airborne_Drain floor 0
    - `HALT` in every Unit_Status: stop in the current step, discard waypoints, publish `HALTED` (command id, last Node, current Edge_ID, Flight_Level); `IDLE` at a Node, `FAULTED` halted mid-Edge with no `FAULT_OBSTACLE`, stays `FAULTED` if already faulted; a later `RECOVER` finishes the Edge
    - Own `MqttTransport` client per Unit with Last Will `STATUS_OFFLINE` and 5 s keepalive
    - _Requirements: 2.10, 7.1, 7.2, 7.5, 7.7, 7.12, 7.14, 7.15, 7.16, 7.17, 10.4, 10.5, 12.1, 12.2, 12.3, 12.5, 12.6, 12.10, 12.11_

  - [x] 9.2 Implement the simulated wayside, pads, and simulator facade
    - `virtual_hardware/sim_wayside.py`: Sector Trigger and Vertiport_Pad logic matching `wayside_core` (red-LED rule, no queue while disconnected, PAD_STATE LEDs, invalid payloads discarded)
    - `virtual_hardware/simulator.py`: `VirtualHardwareSimulator` with `start`, `trigger_alert`, `place_obstacle`, `clear_obstacle`, `kill`, `reconnect`, `set_battery`, `reset` (clear obstacles, reconnect killed Units, canonical device state)
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.7, 8.8, 12.1, 12.4, 12.7_

  - [x] 9.3 Implement the composition root and ScenarioHarness
    - `core_engine/container.py`: `build_engine(settings, plugin, transport_factory, clock, chat_model)` wiring WorldStateGraph, ingress, staleness monitor, registry, resolver, gate, publisher, Foreman and CycleRunner, simulator (SIM only), and DashboardHub/server
    - `boneyard_testkit/scenario.py`: `ScenarioHarness` booting the stack in SIM with `InMemoryBroker`, `FakeClock` or real clock, `ScriptedChatModel`, a WebSocket test client, log capture (for `UNGATED_ACTION`), and helpers to wait on predicates with a 60 s limit reporting the last Incident status and Validation_Result; re-exports `InMemoryBroker` and `ScriptedChatModel`
    - `boneyard_testkit/test_plugin.py`: minimal `AppPlugin` used by core tests, returning the stub policy of task 7.6 from `scripted_fallback_policy()`
    - _Requirements: 21.7, 21.8_

  - [ ]* 9.4 Write property test for simulated motion and obstacles
    - **Property 32: Simulated motion and obstacles**
    - **Validates: Requirements 12.3, 12.5**

  - [ ]* 9.5 Write property test for simulated battery
    - **Property 33: Simulated battery**
    - **Validates: Requirements 12.10, 12.11**

- [x] 10. Dashboard server, WebSocket protocol, and ui_components web
  - [x] 10.1 Define the WebSocket protocol models
    - `ui_components/protocol.py`: server messages `hello`, `snapshot`, `delta`, `trace` (including `HALT` entries with Unit, Operator session, and command id, and Recovery_Pending changes), `control_result`, `engine_status` (`agent_mode`, reason), `tick`; client controls `auth`, `op.clear_obstacle`, `op.restore_unit`, `sim.trigger_alert`, `sim.place_obstacle`, `sim.kill_unit`, `sim.set_battery`, `sim.reset`, `incident.retry {incident_id}`, `incident.cancel {incident_id, reason}`, `unit.halt {unit_id}`, `fleet.halt_all`, `unit.recover {unit_id}`, `unit.release {unit_id}`, `fleet.release_all` with Pydantic argument models; per-Run_Mode allow-list table (Operator_Actions in both modes)
    - _Requirements: 11.7, 12.4, 25.8_

  - [x] 10.2 Implement view models, formatting helpers, and DashboardHub
    - `ui_components/viewmodels.py`: map pane (16 Nodes, 24 Edges, Unit alias, status, Stale, battery, Flight_Level when not null, "HALT LATCHED" badge while latched, Recovery_Pending badge with causes, blocker, and `RECOVERY_TIMEOUT` marker, last `RECOVER` rejection, Locked_Edges red, every Open_Incident with status and Agent_Timeout_Cause for `AGENT_TIMEOUT`) and trace items
    - Operator controls list computed server-side: E-Stop and per-Unit halt always; Unit_Recover per `FAULTED` Unit; Release per latched Unit; "Release all" from an accepted `fleet.halt_all` until no latch is set; Incident_Cancel per Open_Incident and Incident_Retry per `NEEDS_OPERATOR`/`AGENT_TIMEOUT` Incident; for a timed-out Recovery_Pending, Restore_Unit for an `OFFLINE`/`AWAITING_RESTORE` blocker (enabled only in `AWAITING_RESTORE`), `unit.halt` for the blocker, Incident_Cancel for the Concerned_Incident, and `unit.release` when `HALT_LATCHED` is a cause
    - `ui_components/formatting.py`: `mmss`, `flight_level_badge`, `is_bingo(level, threshold)`, `block_color(locked, reserved)` used by both apps
    - `ui_components/hub.py`: `DashboardHub` pushing deltas within 100 ms of commit, trace ring buffer of 500 replayed to new sessions, `engine_status` broadcast to every session within 500 ms of a change, 1 Hz `tick` with Core Clock values
    - _Requirements: 4.12, 10.10, 10.11, 10.13, 10.17, 13.1, 13.2, 13.3, 13.7, 15.6, 19.1, 19.3, 19.4, 24.10, 25.6, 25.15, 25.16, 26.11_

  - [x] 10.3 Implement the FastAPI WebSocket server
    - `ui_components/ratelimit.py`: `SessionRateLimiter.admit(session_id, control_type, now)` with a sliding 1 s window of Clock times per session; `unit.halt` and `fleet.halt_all` skip the stage and are not counted; every other message counts, including malformed, unauthorized, rejected, `auth`, `unit.release`, and `fleet.release_all`
    - `ui_components/server.py`: `/ws` endpoint, `hello` and full `snapshot` (with current `engine_status`) on connect and reconnect, staged control handling (stage 0 rate limit → `RATE_LIMITED`; stage 1 `NOT_ALLOWED`, `SIM_DISABLED`, `UNAUTHORIZED` with `hmac.compare_digest`, E_Stop controls still authenticated in HARDWARE; stage 2 argument parsing) dispatching to a `ControlHandler` protocol, `control_result` echoing the control to the sending session only within 500 ms; static mounts for core web build and the app's `ui/dist` under `/app/`; no Broker credentials ever sent
    - _Requirements: 11.6, 11.7, 11.9, 13.4, 13.5, 13.7, 13.9, 24.9, 25.7, 25.13, 25.14, 26.12, 26.13_

  - [x] 10.4 Scaffold the Lit web package and core components
    - `ui_components/web/` Vite library build (TypeScript, Lit, Vitest with happy-dom); connection client with reconnect every 2 s capped at 5 s, disconnected indicator within 5 s, controls disabled and values marked "not live"
    - `by-grid-map.ts`, `by-trace-pane.ts`, `by-banner.ts` ("Simulation" banner in SIM), split-screen shell that loads app theme CSS and panel modules listed in `hello`; components render server-provided strings only
    - _Requirements: 13.1, 13.2, 13.3, 13.4, 13.6, 13.7, 13.8_

  - [x] 10.5 Implement the base Judge_Control_Bar
    - `by-judge-bar.ts` rendered only when `run_mode == "SIM"`: alert SHORT/LONG, place obstacle (label from `hello`, "Inject DAA conflict" for App 2), Clear_Obstacle, kill, Restore_Unit, battery 0–100, reset; rejection reason display; theming via `--by-ok`, `--by-warn`, `--by-fail`, `--by-muted`
    - _Requirements: 12.4, 13.6, 13.9_

  - [ ]* 10.6 Write property test for view-model completeness
    - `boneyard_testkit/core_props/p35_viewmodels.py`: checks the map pane in core tests and accepts app-specific checkers (App 1 SLA rows, App 2 TFR polygons and overwatch rows) from the app suites
    - Core checks also cover HALT LATCHED badges, Recovery_Pending badges, Agent_Timeout_Cause, and the Operator controls list
    - **Property 35: View models show every required item**
    - **Validates: Requirements 4.12, 10.10, 10.11, 10.17, 13.1, 15.7, 19.2, 19.7, 24.10, 25.15**

  - [ ]* 10.7 Write property test for trace ordering
    - **Property 36: Trace items arrive in emission order**
    - **Validates: Requirements 13.3**

  - [ ]* 10.8 Write property test for display formatting
    - **Property 37: Display formatting**
    - **Validates: Requirements 15.6, 19.1, 19.3, 19.4**

  - [ ]* 10.9 Write Vitest tests for core web components
    - Map renders all Nodes and Edges from a fixture snapshot; Simulation banner and Judge_Control_Bar only in SIM; disconnect indicator, disabled controls, and "not live" marking; rejected-control display
    - _Requirements: 13.1, 13.6, 13.8, 13.9_

  - [x] 10.10 Implement the Operator-control web components
    - `by-estop-bar.ts` in the fixed header on every view in both Run_Modes: E-Stop (`fleet.halt_all`), per-Unit halt (`unit.halt`), Unit_Recover per `FAULTED` Unit, "HALT LATCHED" badge and Release (`unit.release`) per latched Unit, "Release all" (`fleet.release_all`) while the server lists it; E-Stop and halt disabled only while disconnected
    - `by-incident-controls.ts`: Incident_Cancel with a required reason entry per Open_Incident, Incident_Retry for `NEEDS_OPERATOR`/`AGENT_TIMEOUT` Incidents, Agent_Timeout_Cause beside the status
    - `by-recovery-pending.ts`: Recovery_Pending badge with causes and blocker, `RECOVER` rejection marker, and the `RECOVERY_TIMEOUT` option controls from the server's list
    - `by-banner.ts`: add "Scripted fallback active" while `engine_status.agent_mode == SCRIPTED_FALLBACK`; `by-judge-bar.ts`: add Incident_Retry, Incident_Cancel, and Unit_Recover controls; `by-trace-pane.ts`: render `HALT` and Recovery_Pending trace entries
    - Every Operator control rendered only from server-provided view models and disabled while disconnected
    - _Requirements: 10.10, 10.11, 10.13, 10.17, 12.4, 13.13, 24.10, 25.6, 25.8, 25.15, 25.16, 26.11_

  - [ ]* 10.11 Write Vitest tests for the Operator-control components
    - `ui_components/web/test/by-operator-controls.test.ts`: E-Stop and per-Unit halt visible on every view in both Run_Modes and disabled only while disconnected; Incident_Retry only for `NEEDS_OPERATOR`/`AGENT_TIMEOUT`, Incident_Cancel for every Open_Incident and requiring a reason; HALT LATCHED badge, Release, and "Release all"; Recovery_Pending badge and `RECOVERY_TIMEOUT` options (Restore_Unit enabled only for `AWAITING_RESTORE`); "Scripted fallback active" banner
    - _Requirements: 13.13, 21.25, 25.6, 25.15, 25.16, 26.11_

- [x] 11. Operator controls and run-mode / hosted safety
  - [x] 11.1 Implement ControlService with Operator and Judge handlers
    - `core_engine/scenarios/actions.py`: frozen `Reset`, `TriggerAlert`, `PlaceObstacle`, `ClearObstacle`, `Kill`, `SetBattery`, `RestoreUnit` dataclasses used as the shared control command objects (also the Scenario_Action union of task 13)
    - `core_engine/operator/controls.py`: `ControlService` implementing the server's `ControlHandler`; one `asyncio.Lock` (control lock) around every control; `BAD_ARGUMENT` validation naming the argument (unknown Edge/Node/Unit, battery not integer 0–100, kill of a killed Unit, Restore_Unit not `AWAITING_RESTORE` or onto an Occupied Node, Clear_Obstacle on an Edge neither locked nor holding a placed obstacle); SIM handlers act only on simulated devices
    - `ClearObstacle(edge_id, session)` and `RestoreUnit(unit_id, node, session)` mutations in the World_State_Graph with Operator session logging
    - _Requirements: 10.1, 10.2, 10.7, 10.8, 11.10, 12.8_

  - [x] 11.2 Implement pad state derivation and the SystemActionScheduler
    - `core_engine/pads.py`: pure `pad_state(snapshot, node)` per 8.9
    - `core_engine/system_actions.py`: `SystemActionScheduler` submitting through gate and publisher `__pad_state__` at startup and on change for configured pads, and `__sector_complete__` on request from app code or from Incident_Cancel (task 11.5); the automatic `__recover__` belongs to the RecoveryCoordinator (task 11.7)
    - _Requirements: 6.7, 8.9_

  - [x] 11.3 Implement run-mode, hosted safety, and the Core_Engine entry point
    - `core_engine/main.py`: startup order (settings + `plugin.validate_settings` errors → exit code 2 before Broker or Dashboard; registry; extensions; wiring through `container.py`); extend `container.py` to construct `ControlService` (simulator handlers only in SIM) and the `SystemActionScheduler`, and pass `ControlService` to the server as its `ControlHandler`; hosted self-check parsing `mosquitto.hosted.conf` for bridge stanzas or non-loopback listeners
    - HARDWARE mode: simulator and Judge_Control_Bar disabled, `sim.*` controls rejected `SIM_DISABLED`, Operator token required per session
    - `deploy/hosted/` Dockerfile, Caddyfile (TLS, WSS :443 only), and entrypoint starting Mosquitto on loopback and the Core_Engine with `BONEYARD_HOSTED=true` and `RUN_MODE=SIM` (files only)
    - _Requirements: 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.8, 11.10_

  - [x] 11.4 Implement the Judge reset path
    - `ControlService` `Reset` handler with an `origin` (`JUDGE` or `RUNNER`): cancel the running reasoning cycle via `CycleRunner.cancel_all()`, reset the simulator, submit the `Reset` mutation (no Halt_Latch, no Recovery_Pending), complete within 2 s, publish no pending command from the cancelled cycle; the run's token totals and `AgentMode` are left unchanged
    - _Requirements: 12.7_

  - [x] 11.5 Implement Incident_Retry and Incident_Cancel
    - `core_engine/operator/incidents.py` handlers under the control lock, logging Operator session, Incident id, previous status, and Clock time
    - `IncidentRetry(incident_id, session)` mutation: only from `NEEDS_OPERATOR`/`AGENT_TIMEOUT`; status `IN_PROGRESS` with a Holding_Unit, else `OPEN`, plus a `RETRY` ledger entry (streak 0) in one update; enqueue a `RETRY` trigger (cycle within 1 s, subject to the rate limit)
    - `IncidentCancel(incident_id, reason, session)` mutation: only for an Open_Incident with a 1–200 character non-blank reason; `CycleRunner.cancel_for_incident` first; status `CANCELLED` with the `Cancellation` record and every extension's `on_incident_cancel` effect in one update; no Unit command and no change to any Unit's status, Node, Edge, or Flight_Level; `__sector_complete__(D2)` through the gate within 1 s
    - Every other attempt → `BAD_ARGUMENT` naming the identifier, status, or reason, with no change and no cycle; no control ever sets `COMPLETE`; operator token required in HARDWARE (stage 1 of the server)
    - _Requirements: 1.13, 24.1, 24.2, 24.3, 24.6, 24.7, 24.8, 24.9_

  - [x] 11.6 Implement the E-Stop, Unit_Recover, and Unit_Release controls
    - `core_engine/operator/estop.py`: `unit.halt` / `fleet.halt_all` fast path that skips the control lock and any running cycle: commit `SetHaltLatch([u])`, then submit `__halt__(u)` per Unit to the gate and publish under `publish_lock` within 200 ms of receipt; trace entry with Unit, session, and command id
    - `unit.recover(u)`: submit `__recover__(u)` within 1 s, validated like the automatic `RECOVER`; return a rejection's reason code and message to the session with nothing published
    - `unit.release(u)` / `fleet.release_all()`: `ReleaseHaltLatch` in one update (also removing the `HALT_LATCHED` cause from a Recovery_Pending), no command, log session, Units, and Clock time, one `UNIT_RELEASED` trigger per released Unit; `fleet.release_all` with nothing latched is accepted and changes nothing; `unit.release` of an unlatched Unit and bad `unit_id`s → `BAD_ARGUMENT`
    - `SetHaltLatch` and `ReleaseHaltLatch` are the only mutations besides `Reset` that touch a Halt_Latch
    - _Requirements: 1.14, 25.1, 25.2, 25.3, 25.4, 25.5, 25.7, 25.8, 25.9, 25.10, 25.11, 25.12, 25.13, 25.17_

  - [x] 11.7 Implement the RecoveryCoordinator
    - `core_engine/recovery.py`: per-Unit `None → Armed → Pending → Submit` state machine fed by `ClearObstacle` commits and every later change; decision taken inside the `ClearObstacle` mutation against the snapshot that removed the lock
    - Far Node free of Vertical_Conflict Units and no Halt_Latch → submit `__recover__` within 1 s; otherwise `UpsertRecoveryPending(unit_id, causes)` naming the blocking Unit, far Node, and blocker status (kept equal to the blocker's current status), plus `HALT_LATCHED` while latched; `RECOVERY_BLOCKED` trigger only for a blocked far Node
    - `MarkRecoveryTimeout` after Recovery_Wait_Timeout on the Clock (log faulted Unit, blocker, far Node; keep waiting); `RemoveRecoveryPending` when a `RECOVER` is approved and handed to the publisher, the Unit becomes `OFFLINE`, or on reset; `CMD_REJECTED` for `RECOVER` ends automatic recovery for the current fault and records `last_recover_rejection`; a `HALT`-faulted Unit has no Locked_Edge and is recovered only by Unit_Recover
    - _Requirements: 10.3, 10.9, 10.10, 10.11, 10.12, 10.13, 10.15, 10.16_

  - [x] 11.8 Wire the new controls into the composition root
    - Extend `core_engine/container.py`: construct `RecoveryCoordinator`, register the `incident.*`, `unit.*`, and `fleet.*` handlers on `ControlService`, give the E-Stop fast path direct access to the gate and publisher, connect `SessionRateLimiter` per session, and route CycleRunner `engine_status` changes to the `DashboardHub`
    - _Requirements: 10.3, 24.1, 25.1, 26.11, 26.12_

  - [ ]* 11.9 Write property test for Operator and Judge actions
    - `boneyard_testkit/core_props/p30_controls.py`, accepting App 2's TFR-close check from the app suite; includes `unit.halt`, `unit.recover`, and `unit.release` with arbitrary arguments
    - **Property 30: Operator and Judge actions apply only when valid**
    - **Validates: Requirements 10.1, 10.2, 10.7, 10.8, 12.8, 17.5, 25.3, 25.12**

  - [ ]* 11.10 Write property test for the Dashboard control allow-list
    - Create `boneyard_testkit/strategies/controls.py` (`ws_messages()` including `incident.*`, `unit.*`, and `fleet.*` controls)
    - **Property 31: Dashboard control allow-list**
    - **Validates: Requirements 11.5, 11.6, 11.7, 24.9, 25.7, 25.13**

  - [ ]* 11.11 Write property test for reset
    - Also asserts no Halt_Latch or Recovery_Pending after reset and unchanged token total and `AgentMode`
    - **Property 34: Reset restores the canonical state**
    - **Validates: Requirements 12.7**

  - [ ]* 11.12 Write property test for pad state derivation
    - **Property 24: Pad state derivation**
    - **Validates: Requirements 8.9**

  - [ ]* 11.13 Write unit tests for run-mode wiring
    - Hosted self-check rejects a bridge stanza and a non-loopback listener; HARDWARE in hosted mode exits before connecting; Restore_Unit logging
    - _Requirements: 11.3, 11.4_

  - [ ]* 11.14 Write property test for the Halt_Latch
    - `boneyard_testkit/d18_props/p61_halt_latch.py`, parametrized by gate and plugin; defines and exports `latch_programs()` (reused by Property 69)
    - Tag: `# Feature: bone-yard-skeleton, Property 61: A latched Unit receives no command other than HALT`
    - **Property 61: A latched Unit receives no command other than HALT**
    - **Validates: Requirements 1.14, 5.16, 5.17, 6.8, 25.9, 25.10, 25.11, 25.12, 25.17, 21.26**

  - [ ]* 11.15 Write property test for Incident resolution
    - `boneyard_testkit/d18_props/p67_incident_resolution.py`, accepting app-specific cancel-effect checkers; defines and exports `incident_programs()` (reused by Property 68)
    - Tag: `# Feature: bone-yard-skeleton, Property 67: Operator Incident resolution`
    - **Property 67: Operator Incident resolution**
    - **Validates: Requirements 1.13, 24.1, 24.2, 24.3, 24.4, 24.5, 24.6, 24.7, 24.8, 21.18**

  - [ ]* 11.16 Write property test for stuck Incidents
    - `boneyard_testkit/d18_props/p68_stuck_incidents.py` using `incident_programs()` from task 11.15; the App 2 suite adds the timer-completion check
    - Tag: `# Feature: bone-yard-skeleton, Property 68: Stuck Incidents are not reasoned about`
    - **Property 68: Stuck Incidents are not reasoned about**
    - **Validates: Requirements 4.1, 4.11, 18.8, 24.1**

  - [ ]* 11.17 Write property test for Recovery_Pending
    - `boneyard_testkit/d18_props/p69_recovery_pending.py` with a fake Clock, using `latch_programs()` from task 11.14
    - Tag: `# Feature: bone-yard-skeleton, Property 69: Recovery_Pending exists exactly while recovery is blocked`
    - **Property 69: Recovery_Pending exists exactly while recovery is blocked**
    - **Validates: Requirements 10.3, 10.9, 10.10, 10.12, 10.13, 10.15, 10.16, 21.21**

  - [ ]* 11.18 Write property test for the control rate limit
    - `boneyard_testkit/d18_props/p72_rate_limit.py`, defining `timed_control_streams()` in the module
    - Tag: `# Feature: bone-yard-skeleton, Property 72: Control rate limit with E-Stop exemption`
    - **Property 72: Control rate limit with E-Stop exemption**
    - **Validates: Requirements 25.14, 26.12, 26.13, 21.23**

  - [ ]* 11.19 Write unit tests for E-Stop, recovery, and Incident control examples
    - `HALT` published within 200 ms on a fake Clock while a reasoning cycle runs and a 2 s Judge reset holds the control lock; Unit_Recover rejection codes (`HALT_LATCHED`, `EDGE_LOCKED`, `EDGE_CONFLICT`, `UNIT_UNAVAILABLE`); `fleet.release_all` with nothing latched; `RECOVER` only after the far Node is free; `RECOVERY_TIMEOUT` at 59.9/60.1 s; `CMD_REJECTED` for `RECOVER`; `RECOVERY_TIMEOUT` options including `unit.release` for `HALT_LATCHED`; Incident_Cancel turns the simulated LED green and allows a new alert
    - _Requirements: 10.3, 10.11, 10.13, 10.17, 24.6, 25.1, 25.2, 25.5, 25.11_

- [x] 12. Checkpoint - Simulator, Dashboard, and controls
  - Run `uv run pytest skeleton-core/tests` and `npm --prefix skeleton-core/ui_components/web test`.
  - Ensure all tests pass, ask the user if questions arise.

- [x] 13. One-Click Demo Scenarios: core runner and protocol
  - [x] 13.1 Define scenario specs, predicates, catalogue validation, and the plugin hook
    - `core_engine/scenarios/spec.py` (`ScenarioStep` with 30 s default timeout, `DemoScenarioSpec`, `RunStatus`, `ScenarioStatus`), `port.py` (`ControlResult`, `ScenarioActionPort`), `predicates.py` (`scenario_incident`, `incident_is`, `unit_last_node_in`, `unit_on_edge`), `validation.py` (`validate_catalogue`)
    - Add `demo_scenarios() -> list[DemoScenarioSpec]` to `AppPlugin`; call `validate_catalogue` in startup (both Run_Modes) and exit non-zero naming scenario and step before Broker or Dashboard
    - _Requirements: 22.1, 22.2_

  - [x] 13.2 Implement the DemoScenarioRunner
    - `core_engine/scenarios/runner.py`: step 1 "Resetting simulation" (`Reset`, origin `RUNNER`), event-driven `_wait` (subscribe before first evaluation, deadline on the Clock), action dispatch right after the holding snapshot with a generation guard, fail-fast watcher armed after step 1 (`NEEDS_OPERATOR`, `AGENT_TIMEOUT`, `CANCELLED`; never `WAITING_FOR_UNIT`), `FAILED` on timeout, rejection, or predicate error, `COMPLETED`, terminal status kept, `IDLE` at startup, status fan-out via `subscribe_status()`, task done-callback for unexpected errors; imports only `core_engine.scenarios`, `core_engine.world_state`, `core_engine.clock`
    - _Requirements: 22.3, 22.5, 22.6, 22.7, 22.8, 22.9, 22.10, 22.16, 22.18, 22.19_

  - [x] 13.3 Wire the runner into ControlService and the composition root
    - `ControlService.execute(action, origin="RUNNER", guard)` evaluating `guard()` inside the control lock and returning `skipped` when false; `sim.run_scenario` (cancel-and-replace, `BAD_ARGUMENT` for missing, non-string, or unregistered id) and `sim.cancel_scenario` (no-op returning current status) handlers under the lock; Judge reset cancels a running scenario first, runner reset does not
    - Construct the runner in `container.py` in SIM only (empty port in HARDWARE); single shared runner for all sessions
    - _Requirements: 22.3, 22.4, 22.11, 22.12, 22.15, 22.17_

  - [x] 13.4 Extend the protocol, hub, and server with scenario messages
    - Add `sim.run_scenario {scenario_id}` and `sim.cancel_scenario` to `protocol.py` and the SIM allow-list (`SIM_DISABLED` in HARDWARE); add `demo_scenarios` catalogue (registration order) and current `scenario_status` to `hello` and `snapshot`; `scenario_status` message to every session within 500 ms of each status change or step start in `hub.py`
    - _Requirements: 11.5, 11.7, 22.13, 22.14, 22.17_

  - [x] 13.5 Add the Demo Scenarios area to by-judge-bar
    - One launch control per catalogue entry (title + description, catalogue order, no hard-coded ids or labels), Stop control and progress pill `Step {step_index}/{total_steps}: {step_label}` while `RUNNING`, terminal chip with title (and `error` for `FAILED`) until the next run, launch and Stop disabled while disconnected, scenario rejection display
    - _Requirements: 13.10, 13.11, 13.12_

  - [ ]* 13.6 Write runner test support
    - `boneyard_testkit/fake_controls.py` (`RecordingControlPort` recording each call with its generation), `boneyard_testkit/reference_runner.py` (independent synchronous model, no import of `core_engine.scenarios.runner`, checked by extending the import-rule test of task 6.6), `boneyard_testkit/strategies/scenarios.py` (`scenario_specs`, `catalogues`, `bad_catalogues`, `runner_programs` with Scenario_Incident transitions to `NEEDS_OPERATOR`, `AGENT_TIMEOUT`, `CANCELLED`, and `WAITING_FOR_UNIT`), and scenario controls added to `strategies/controls.py`
    - _Requirements: 21.13, 21.14_

  - [ ]* 13.7 Write property test for scenario controls in HARDWARE
    - `boneyard_testkit/runner_props/p52_hardware.py`
    - **Property 52: Scenario controls are disabled in HARDWARE**
    - **Validates: Requirements 11.5, 11.7, 21.13**

  - [ ]* 13.8 Write property test for bad scenario ids
    - `boneyard_testkit/runner_props/p53_bad_ids.py`
    - **Property 53: Unknown or malformed scenario IDs are rejected**
    - **Validates: Requirements 22.4, 21.13**

  - [ ]* 13.9 Write property test for the runner state machine
    - `boneyard_testkit/runner_props/p54_state_machine.py` (`RuleBasedStateMachine` against `reference_runner`)
    - **Property 54: The runner follows the scenario state machine**
    - **Validates: Requirements 22.3, 22.5, 22.6, 22.12, 22.18, 22.19**

  - [ ]* 13.10 Write property test for single run and cancellation
    - `boneyard_testkit/runner_props/p55_cancellation.py` (1–3 sessions)
    - **Property 55: At most one run, and no action after cancellation**
    - **Validates: Requirements 22.3, 22.11, 22.16, 22.17, 21.14**

  - [ ]* 13.11 Write property test for failure paths
    - `boneyard_testkit/runner_props/p56_failures.py`, including a `CANCELLED` Scenario_Incident
    - **Property 56: Every failure path ends the run FAILED**
    - **Validates: Requirements 22.7, 22.8, 22.9, 22.10, 21.14**

  - [ ]* 13.12 Write property test for runner isolation
    - `boneyard_testkit/runner_props/p57_isolation.py` with spy transport, spy tool executor, and spy Command_Publisher
    - **Property 57: The runner only acts through the control port**
    - **Validates: Requirements 22.15, 22.18, 21.14**

  - [ ]* 13.13 Write property test for catalogue validation
    - `boneyard_testkit/runner_props/p58_catalogue.py`
    - **Property 58: Scenario catalogue validation at startup**
    - **Validates: Requirements 22.2**

  - [ ]* 13.14 Write property test for catalogue and status fan-out
    - `boneyard_testkit/runner_props/p59_fanout.py`
    - **Property 59: Catalogue and status reach every session**
    - **Validates: Requirements 22.13, 22.14, 22.17**

  - [ ]* 13.15 Write Vitest tests for the by-judge-bar Demo Scenarios area
    - `ui_components/web/test/by-judge-bar.test.ts`: launch controls from a fixture `hello`; `sim.run_scenario` and `sim.cancel_scenario` sent; progress pill; `COMPLETED`/`CANCELLED`/`FAILED` chips persisting; controls disabled after socket close; rejection display
    - Smoke test that core web sources contain no app preset ids or labels
    - _Requirements: 13.10, 13.11, 13.12, 21.16_

- [ ] 14. Edge firmware and the shared conformance suite (14.3–14.12 DEFERRED, lean scope D19)
  - [x] 14.1 Create the PlatformIO project and the contract library
    - `edge_nodes/firmware/platformio.ini` with envs `unit_esp32`, `wayside_esp32`, `native` (Unity); `lib/contract/` C++17 ArduinoJson 7 payload validation for unit commands and sector commands, plus event/telemetry/alert builders, tested against `contracts/vectors/`
    - _Requirements: 2.1, 2.6_

  - [x] 14.2 Implement the hardware-free Unit core
    - `lib/unit_core/`: HAL interfaces (`IMotor`, `ITof`, `ILine`, `ILeds`, `IClock`, `IPublisher`); command validation with `CMD_REJECTED` reasons; route follower with `NODE_REACHED`/`ROUTE_COMPLETE`; reflex (sample ≤ 20 ms, < 100 mm stop, ToF error > 50 ms, line lost > 300 ms) writing the motor directly; `FAULTED` handling; `RECOVER` to far Node with `RECOVERED`; MQTT-loss hold after 2 s; Flight_Level rule 7.12; AUX patterns with `AUX_DONE`; shared sequence counter
    - `HALT` in every Unit_Status via `unit_core.halt(command_id)`: the same thread-safe `IMotor::stop()` as the reflex plus a `halt_requested` flag that drops the Route on the next motion tick; at a Node (including the MQTT-loss hold at a Node) → `IDLE` keeping Flight_Level; on an Edge (including the hold mid-Edge and a `RECOVER` leg) → `FAULTED` halted there with hazard LEDs, far Node remembered, no `FAULT_OBSTACLE`; already `FAULTED` → stays `FAULTED`; `HALTED` enqueued at QoS 1 with command id, last Node, Edge_ID, Flight_Level; anything but `RECOVER`/`HALT` while `FAULTED` → `CMD_REJECTED UNIT_FAULTED`
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 7.9, 7.10, 7.11, 7.12, 7.14, 7.15, 7.16, 7.17, 10.4, 10.5_

  - [ ]* 14.3 DEFERRED (lean scope): Implement the ESP32 Unit_Firmware wiring
    - `src/unit/main.cpp`: FreeRTOS tasks `reflex` (core 1, highest, 10 ms), `motion` (5 ms), `net` (core 0); VL53L0X continuous mode with 20 ms budget; esp-mqtt with Last Will `STATUS_OFFLINE`, keepalive 5 s, 4,096-byte buffer, QoS 1 `FAULT_OBSTACLE` via `esp_mqtt_client_enqueue`, outbox expiry 10 min; NVS provisioning of Unit ID, Home_Node, and credentials; one binary for both apps and roles
    - `net` task parses `HALT` in the MQTT receive callback and calls `unit_core.halt` directly (receive + parse ≤ 10 ms, stop ≤ 1 ms, within the 50 ms budget)
    - _Requirements: 2.10, 7.3, 7.4, 7.6, 7.7, 7.13, 7.14_

  - [ ]* 14.4 DEFERRED (lean scope): Implement the Wayside core and Wayside_Firmware
    - `lib/wayside_core/`: Sector Trigger state machine (green at boot, 50 ms–2 s SHORT on release, LONG at 2 s, presses begun in red ignored, no publish and no queue while disconnected, `COMPLETE` → green within 100 ms) and Vertiport_Pad role (LED off until first valid `PAD_STATE`, green/amber/red); invalid payloads discarded
    - `src/wayside/main.cpp`: NVS provisioning (`role`, `pad_node`), invalid provisioning → no network, button ignored, red blink at 1 Hz; publish only when the `connected` flag is true
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.10, 8.11, 8.12_

  - [ ]* 14.5 DEFERRED (lean scope): Implement the native host drivers
    - `src/host/`: unit and wayside host executables (native env) driving `unit_core` and `wayside_core` with a simulated clock over JSON lines on stdio (inputs: commands, sensor readings, connectivity, clock advances; outputs: published messages, LED and motor state)
    - _Requirements: 12.2_

  - [ ]* 14.6 DEFERRED (lean scope): Write Unity tests for firmware logic
    - Timing edges 49/51 ms (ToF error) and 299/301 ms (line lost), reflex stop budget, `HALT` stop within 50 ms on the simulated clock in each state, wayside 49/50 ms and 2 s boundaries, provisioning failures, contract vectors
    - _Requirements: 7.3, 7.9, 7.10, 7.14, 8.1, 8.2, 8.12_

  - [ ]* 14.7 DEFERRED (lean scope): Build the conformance suite with simulator and firmware adapters
    - `edge_nodes/conformance/`: device-adapter protocol, `SimUnitAdapter`, `FirmwareHostAdapter` (subprocess to the host driver), wayside adapters, pytest parametrization over adapters (bridge adapter added in task 15.4)
    - _Requirements: 12.2_

  - [ ]* 14.8 DEFERRED (lean scope): Write conformance property test for valid Routes
    - **Property 20: Valid Routes execute with a consecutive event stream**
    - **Validates: Requirements 7.1, 7.7**

  - [ ]* 14.9 DEFERRED (lean scope): Write conformance property test for invalid commands
    - **Property 21: Invalid commands leave the device unchanged**
    - **Validates: Requirements 7.2, 7.5, 9.9, 10.5**

  - [ ]* 14.10 DEFERRED (lean scope): Write conformance property test for Flight_Level reporting
    - **Property 22: Device Flight_Level reporting**
    - **Validates: Requirements 7.12**

  - [ ]* 14.11 DEFERRED (lean scope): Write conformance property test for the wayside state machine
    - **Property 23: Wayside state machine matches the reference**
    - **Validates: Requirements 8.1, 8.2, 8.3, 8.4, 8.6, 8.7**

  - [ ]* 14.12 DEFERRED (lean scope): Write conformance property test for HALT
    - Parametrized over the simulator, firmware host, and bridge adapters (bridge adapter from task 15.4); states `IDLE` at a Node, `MOVING` at or between Nodes, MQTT-loss hold, `RECOVER` leg, `FAULTED` from an obstacle or a prior `HALT`
    - Tag: `# Feature: bone-yard-skeleton, Property 62: Devices obey HALT in every state`
    - **Property 62: Devices obey HALT in every state**
    - **Validates: Requirements 7.5, 7.14, 7.15, 7.16, 7.17, 9.7, 9.20, 12.2**

- [ ]* 15. Optional MAVLink_Bridge (all sub-tasks DEFERRED, lean scope D19)
  - [ ]* 15.1 DEFERRED (lean scope): Implement bridge settings, position mapping, and value conversion
    - `mavlink_bridge/settings.py` with startup checks of 9.16 naming each failing condition before Broker connect; `mavlink_bridge/mapping.py` (Grid_Origin NED or lat/lon, equirectangular conversion, Node/Edge match with Node_Tolerance, LOCAL_POSITION_NED preference within 1 s); `mavlink_bridge/convert.py` (Flight_Level quantization and clamp, landed → null, battery with −1 handling)
    - _Requirements: 9.2, 9.3, 9.5, 9.6, 9.16_

  - [ ]* 15.2 DEFERRED (lean scope): Implement the bridge publisher and Unit link lifecycle
    - `mavlink_bridge/publisher.py`: `BridgeTelemetryEventPublisher` (only topics `telemetry` and `event`, codec serialization, drop and log on failure)
    - `mavlink_bridge/unit_link.py`: per-Unit pymavlink connection and MQTT client with Last Will, subscribe only to its `cmd`; telemetry 1 Hz after first Node match with status rules (`FAULTED` from an obstacle hold or from a `HALT` on an Edge until an accepted `RECOVER`); position loss (> 2 s) → hold + one `POSITION_LOST`; heartbeat loss (> 3 s) → one `STATUS_OFFLINE` and no telemetry; MQTT loss (> 2 s while `MOVING`) → hold, no resume
    - _Requirements: 9.1, 9.4, 9.7, 9.13, 9.14, 9.19_

  - [ ]* 15.3 DEFERRED (lean scope): Implement mission and hold command handling
    - `mavlink_bridge/commands.py`: `MavCommandFactory` tagging provenance (`cmd:<command_id>` or `hold:<cause>`); ROUTE checks and mission upload (MISSION_COUNT / MISSION_ITEM_INT waypoints at `flight_level_ft × 0.3048` m, optional `MAV_CMD_NAV_LAND`, arm if landed, `MAV_CMD_MISSION_START`); ACK timeouts 5 s / 2 s → `CMD_REJECTED MAV_NACK`; progress events; COLLISION / DISTANCE_SENSOR / `HALT` hold `MAV_CMD_DO_SET_MODE(1, 4, 3)` within 100 ms resent every 200 ms until accepted; `RECOVER` mission to far Node with `RECOVERED`
    - `HALT` in every Unit_Status (provenance `hold:halt`): mark the current mission abandoned so later MISSION_ITEM_REACHED produces no `NODE_REACHED`/`ROUTE_COMPLETE`, publish `HALTED` with the fields of 7.14; position matched to a Node → `IDLE`, otherwise `FAULTED` halted on the current Edge with no `FAULT_OBSTACLE`, already `FAULTED` stays `FAULTED`
    - _Requirements: 9.8, 9.9, 9.10, 9.11, 9.12, 9.15, 9.18, 9.20_

  - [ ]* 15.4 DEFERRED (lean scope): Add the FakeMavlinkVehicle and bridge conformance adapter
    - `edge_nodes/conformance/fake_vehicle.py` (scriptable PX4-like responder for missions, modes, acks, positions, heartbeats) and `BridgeAdapter`, added to the conformance parametrization
    - _Requirements: 12.2_

  - [ ]* 15.5 DEFERRED (lean scope): Write property test for bridge position mapping
    - **Property 25: Bridge position mapping**
    - **Validates: Requirements 9.2, 9.3**

  - [ ]* 15.6 DEFERRED (lean scope): Write property test for bridge value conversion
    - **Property 26: Bridge telemetry value conversion**
    - **Validates: Requirements 9.5, 9.6**

  - [ ]* 15.7 DEFERRED (lean scope): Write property test for mission construction
    - **Property 27: Bridge mission construction**
    - **Validates: Requirements 9.8**

  - [ ]* 15.8 DEFERRED (lean scope): Write property test for bridge command provenance
    - **Property 28: The bridge never originates commands**
    - **Validates: Requirements 9.14, 9.15**

  - [ ]* 15.9 DEFERRED (lean scope): Write property test for startup validation
    - Covers Core_Engine settings (including Recovery_Wait_Timeout, token limits, Control_Rate_Limit, `LLM_MAX_OUTPUT_TOKENS`, and defaults when absent), a test plugin's `validate_settings` (Overwatch_Duration-style errors), a plugin with no Scripted_Fallback_Policy, and MAVLink_Bridge settings
    - **Property 29: Startup validation names every invalid setting**
    - **Validates: Requirements 9.16, 10.14, 11.2, 11.3, 12.9, 18.9, 26.1, 26.2, 26.8**

  - [ ]* 15.10 DEFERRED (lean scope): Write unit tests for bridge isolation and timeouts
    - `core_engine` and the testkit import nothing from `mavlink_bridge` (suites run without the `mavlink` extra); ACK timeout keeps prior status; hold resend until accepted
    - _Requirements: 9.11, 9.17, 9.18_

- [x] 16. Test_Hook for skeleton-core changes
  - [x] 16.1 Implement the app-suite runner script
    - `scripts/run_app_suites.py`: lock file `.kiro/hooks/.run.lock` with restart on newer trigger; run App 1 then App 2 pytest with `-m "not scenario_slow"` (marker registered in the root pytest config), `--junitxml`, `--hypothesis-profile=hook`, `--hypothesis-show-statistics`, `-p no:cacheprovider` regardless of the first result; parse JUnit counts and failing names; extract hypothesis falsifying example, `@reproduce_failure` blob, and seed; abnormal exit, missing XML, or collection failure → failed with stderr; print report and write `test-reports/core-change-latest.md`; exit 0 only if both pass
    - _Requirements: 21.9, 21.10, 21.11, 21.12_

  - [x] 16.2 Create the Kiro agent hook
    - `/.kiro/hooks/core-change-app-suites.json` with `PostFileSave`, `PostFileCreate`, `PostFileDelete` hooks matching `(^|/)skeleton-core/` and running `uv run python scripts/run_app_suites.py --trigger <kind>`, 900 s timeout
    - _Requirements: 21.9_

  - [ ]* 16.3 Write unit tests for the hook runner
    - `skeleton-core/tests/test_hook_runner.py` with fixture JUnit XML and captured output: both suites run after a first-suite failure, counts and names, hypothesis blob and seed extraction, abnormal exit reported as failed
    - _Requirements: 21.9, 21.10, 21.11, 21.12_

- [x] 17. Checkpoint - skeleton-core complete
  - Run `uv run pytest skeleton-core/tests skeleton-core/edge_nodes/conformance`, `pio test -d skeleton-core/edge_nodes/firmware -e native`, `pio run -d skeleton-core/edge_nodes/firmware -e unit_esp32 -e wayside_esp32`, and `npm --prefix skeleton-core/ui_components/web test`; confirm `test_boundary_live.py` reports no violations.
  - Ensure all tests pass, ask the user if questions arise.

### Phase B: app1-yard-dispatcher

- [x] 18. App 1 Yard_Dispatcher plugin, tools, and PTC_Gate
  - [x] 18.1 Scaffold App 1 and implement its world-state extensions
    - `app1-yard-dispatcher/pyproject.toml` (package `yard_dispatcher`, entry point `boneyard.apps: app1 = yard_dispatcher.plugin:YardDispatcherPlugin`), `tests/conftest.py` with hypothesis profiles
    - `yard_dispatcher/state.py`: `ManifestsExtension` (`app1.manifests`, each Manifest with `manifest_route_command` and `cancelled`), `ReservedEdgesExtension` (`app1.reserved_edges` with `last_route_command` per Unit), `HandoffLog` (cause `FAULT_OBSTACLE`, `STATUS_OFFLINE`, `STALE`, or `HALT_LATCHED`); event handlers for Manifest creation on Incident (HEAVY for LONG, 120 s SLA, no custody, no Manifest_Route_Command), release on `NODE_REACHED` (single Edge), `ROUTE_COMPLETE` (all), and `FAULTED`/`OFFLINE`/Stale (all, before the next cycle)
    - Releases of all of a Unit's Reserved_Edges before the next cycle on `HALTED`, on `CMD_REJECTED` carrying the Unit's last `ROUTE` command id (via `CompensateCmdRejected`), and on a `HALT_LATCHED` publish refusal (via `CompensateHaltLatched`); Locked_Edges never touched
    - `on_incident_cancel`: mark the linked Manifest cancelled and clear its Custody_Unit and Manifest_Route_Command, leaving every Reserved_Edges set unchanged
    - `yard_dispatcher/plugin.py` skeleton with `name` and `aliases` (Loco-01, Loco-02)
    - _Requirements: 6.8, 14.1, 15.3, 15.4, 15.8, 15.10, 15.11, 15.12, 24.4_

  - [x] 18.2 Implement App 1 domain tools
    - `yard_dispatcher/tools.py`: `assign_manifest` (custody + `IN_PROGRESS`), `handoff_manifest` (Path_Planner to D2 for `to_unit`, custody move in one commit, Reserved_Edges replaced, handoff log with cause including `HALT_LATCHED` and Clock time), `complete_dock_delivery` (delivered, elapsed, SLA MET/MISSED, Incident `COMPLETE`, sector `COMPLETE` command), and the `dispatch_unit` effect replacing Reserved_Edges before publish
    - Manifest_Route_Command lifecycle: an approved `ROUTE` with final Node D2 for the Custody_Unit of an undelivered Manifest stores its resolver-allocated command id in the approval transaction (before publish); an approved `handoff_manifest` clears it in the same update that moves custody, then its derived `ROUTE` records the new id; `dispatch_unit(u, D2)` from D2 yields the single-waypoint `ROUTE` [D2]
    - `compensate` hooks releasing the commanded Unit's Reserved_Edges for `CompensateCmdRejected` and `CompensateHaltLatched`
    - _Requirements: 6.8, 14.2, 14.5, 14.6, 14.7, 14.10, 14.11, 14.12, 15.2, 15.10_

  - [x] 18.3 Implement PTCBlockSignalingGate
    - `yard_dispatcher/gate.py`: `check_domain_rules` only, in order `INVALID_ACTION` (unknown, delivered, or cancelled Manifest; no undelivered Manifest for Sector), `ALREADY_ASSIGNED`, `HANDOFF_NOT_PERMITTED` (`from_unit` not the Custody_Unit, or not `FAULTED`, not `OFFLINE`, not Stale, and not latched), `BATTERY_HEAVY_MIN` (30 passes), `BLOCK_RESERVED` (own reservations excluded), `NOT_AT_DOCK` (Custody_Unit at D2 and its `last_route_complete` equal to `(Manifest_Route_Command, D2)`)
    - _Requirements: 14.3, 14.4, 14.8, 14.9, 14.13, 15.1, 15.5, 15.9_

  - [x] 18.4 Implement YardForemanAgent and YardScriptedFallbackPolicy
    - `yard_dispatcher/foreman.py`: `system_prompt`, `domain_context` (Manifests, custody, reservations, Manifest_Route_Command, Halt_Latches), `focus_incident`; no graph override
    - `yard_dispatcher/fallback.py`: `YardScriptedFallbackPolicy`, a pure deterministic function of trigger, snapshot, and tool results, written independently of any test script: `assign_manifest` + `dispatch_unit` on a new Incident; `lock_corridor_edge` + `handoff_manifest` when the Custody_Unit faults, goes offline or Stale, or is latched; `complete_dock_delivery(D2)` on the `ROUTE_COMPLETE` matching the Manifest_Route_Command; it must drive both App 1 presets to `COMPLETED`
    - _Requirements: 4.2, 26.9, 26.14_

  - [x] 18.5 Implement App 1 view models and Yard Control Tower UI
    - `yard_dispatcher/viewmodels.py`: per-Edge block state via `block_color` (locked red over reserved cyan over free emerald), SLA tracker rows (id, class, Custody_Unit or none, elapsed vs 120 s)
    - `app1-yard-dispatcher/ui/`: dark-mode `theme.css` and Lit panels (`by-sla-tracker`, block-state layer) built to `ui/dist`
    - _Requirements: 13.5, 15.6, 15.7_

  - [x] 18.6 Wire YardDispatcherPlugin and the App 1 boundary test
    - Complete `plugin.py`: `create_gate`, `create_foreman`, `domain_tools`, `world_state_extensions`, `event_handlers`, `tickers` (SLA view refresh), `dashboard_extension`, `validate_settings`, `battery_thresholds` (none), `scripted_fallback_policy` (`YardScriptedFallbackPolicy`)
    - `app1-yard-dispatcher/tests/test_boundary.py` calling `run_boundary_check` on the repository and failing with every violation
    - _Requirements: 13.5, 20.5, 26.8_

  - [ ]* 18.7 Write the PTC reference predicate and model-based property
    - `app1-yard-dispatcher/tests/reference_ptc.py` (no import of `yard_dispatcher.gate` or `core_engine.gate`), covering latched `from_unit`, cancelled Manifests, and `NOT_AT_DOCK` keyed on the Manifest_Route_Command
    - **Property 39: PTC_Gate matches its reference predicate**
    - **Validates: Requirements 14.3, 14.4, 14.8, 14.9, 15.1, 15.5, 21.2**

  - [ ]* 18.8 Write stateful property test for custody
    - Rules include Incident_Cancel
    - **Property 40: Custody invariant**
    - **Validates: Requirements 14.2, 14.5, 14.6, 24.4**

  - [ ]* 18.9 Write property test for SLA classification
    - **Property 41: SLA classification**
    - **Validates: Requirements 14.7**

  - [ ]* 18.10 Write property test for the reservation lifecycle
    - Events include `HALTED`, `CMD_REJECTED` for the last `ROUTE`, `HALT_LATCHED` publish refusals, and Incident_Cancel
    - **Property 42: Reservation lifecycle**
    - **Validates: Requirements 6.8, 15.2, 15.3, 15.4, 15.8, 15.10, 15.11, 24.4**

  - [ ]* 18.11 Write stateful property test for block exclusivity
    - **Property 43: Block exclusivity**
    - **Validates: Requirements 15.9**

  - [ ]* 18.12 Run the shared core properties against PTC_Gate
    - `app1-yard-dispatcher/tests/test_core_props.py` importing `boneyard_testkit.core_props` modules for Properties 8, 13, 14, 15, 16, 17, 19, 30, 35 (with the SLA-row checker), and 51 with the App 1 registry and gate
    - `app1-yard-dispatcher/tests/test_d18_props.py` importing `boneyard_testkit.d18_props` modules for Properties 60, 61, 67 (with the Manifest-cancel checker), 68, 69, 70, 71 (with `YardScriptedFallbackPolicy`), and 72 with the App 1 gate and plugin; together with tasks 18.15 and 18.16 this gives the App 1 suite every D18 property that Requirement 21 places in it
    - _Requirements: 5.8, 21.2, 21.3, 21.17, 21.18, 21.19, 21.20, 21.21, 21.22, 21.23, 21.26_

  - [ ]* 18.13 Write unit tests for App 1 examples
    - Manifest class per trigger, handoff log causes (including `HALT_LATCHED`), HEAVY at 29/30%, `NOT_AT_DOCK` before `ROUTE_COMPLETE`, for a stale command id, and for a `ROUTE_COMPLETE` from before custody; Custody_Unit already at D2 gets a single-waypoint `ROUTE`
    - _Requirements: 14.1, 14.5, 14.8, 14.12, 15.5_

  - [ ]* 18.14 Write the App 1 D2 reference scenario test
    - `app1-yard-dispatcher/tests/scenarios/test_d2_reference.py` with its scripted model defined in the test module; asserts the 21.4 list within 60 s, reporting last status and Validation_Result on failure
    - Parametrized over `agent=["scripted_chat_model", "fallback"]`; the fallback variant starts with no LLM provider, so `YardScriptedFallbackPolicy` drives, and also asserts zero LLM requests and a run token total of 0
    - _Requirements: 21.4, 21.7, 21.8, 21.24_

  - [ ]* 18.15 Write property test for the Manifest_Route_Command
    - `app1-yard-dispatcher/tests/test_manifest_route_command.py` with an App 1 `route_command_programs()` strategy local to the suite (approvals, `ROUTE_COMPLETE` with matching, stale, and foreign command ids, before custody and after handoffs)
    - Tag: `# Feature: bone-yard-skeleton, Property 63: Completion is tied to the current Manifest_Route_Command`
    - **Property 63: Completion is tied to the current Manifest_Route_Command**
    - **Validates: Requirements 14.8, 14.10, 14.11, 14.12, 14.13, 21.19**

  - [ ]* 18.16 Write stateful property test for reservations after CMD_REJECTED
    - `app1-yard-dispatcher/tests/test_reservations_cmd_rejected.py`
    - Tag: `# Feature: bone-yard-skeleton, Property 64: No Reserved_Edges between CMD_REJECTED and the next approved ROUTE`
    - **Property 64: No Reserved_Edges between CMD_REJECTED and the next approved ROUTE**
    - **Validates: Requirements 15.10, 15.12, 21.20**

- [x] 19. One-Click Demo Scenarios: App 1 presets
  - [x] 19.1 Implement App 1 demo presets
    - `yard_dispatcher/scenarios.py`: `d2_obstacle_failover` and `lwt_power_loss` with the titles, descriptions, labels, predicates, actions, and 120 s timeouts of the design's preset tables; return them from `YardDispatcherPlugin.demo_scenarios()` in that order
    - _Requirements: 23.1, 23.2, 23.6_

  - [ ]* 19.2 Write unit tests for App 1 preset definitions
    - Registered ids, titles, step labels, actions, and timeouts; catalogue passes `validate_catalogue`
    - _Requirements: 23.1, 23.2, 23.6_

  - [ ]* 19.3 Run the shared runner properties in the App 1 suite
    - `app1-yard-dispatcher/tests/test_scenario_runner.py` importing `boneyard_testkit.runner_props` modules for Properties 52–59 with the real App 1 catalogue plus generated catalogues
    - _Requirements: 21.13, 21.14_

  - [ ]* 19.4 Write App 1 preset end-to-end tests
    - `app1-yard-dispatcher/tests/scenarios/test_presets_e2e.py`: start each preset with `sim.run_scenario` through the harness WebSocket client (0.5 s step interval); assert `COMPLETED`, Scenario_Incident `COMPLETE`, green LED, no `UNGATED_ACTION`, plus the preset extras (handoff to `unit2` and `FAULT_OBSTACLE` lock; `STATUS_OFFLINE` and unit2 Route avoiding unit1's occupied element)
    - Parametrized over `agent=["scripted_chat_model", "fallback"]`; the fallback variant shows `YardScriptedFallbackPolicy` completes both presets with zero LLM requests
    - _Requirements: 21.15, 21.24, 26.14_

- [x] 20. Checkpoint - App 1 complete
  - Run `uv run pytest app1-yard-dispatcher/tests` and `uv run python scripts/run_app_suites.py --trigger save` (App 2 suite may be empty); confirm the App 1 Boundary_Check reports no violations.
  - Ensure all tests pass, ask the user if questions arise.

### Phase C: app2-drone-dfr-utm

- [x] 21. App 2 Drone_DFR_UTM plugin, tools, UTM_Gate, and overwatch
  - [x] 21.1 Scaffold App 2 and implement its world-state extensions
    - `app2-drone-dfr-utm/pyproject.toml` (package `drone_dfr_utm`, entry point `app2 = drone_dfr_utm.plugin:DroneDfrUtmPlugin`), `tests/conftest.py`
    - `drone_dfr_utm/state.py`: `FlightPlansExtension`, `TfrExtension`, `OverwatchExtension`; handlers for Incident classification (`CAD_911`/`THERMAL_ANOMALY`) with station creation in the same update, Flight_Plan release on `NODE_REACHED` and clear on `ROUTE_COMPLETE`/`FAULTED`/`OFFLINE`/`AWAITING_RESTORE`/Stale, TFR close on Clear_Obstacle in the same update with log; assignment kept when the assigned Unit fails or is E-Stopped
    - Flight_Plan also cleared on `HALTED` and on `CMD_REJECTED` carrying the Unit's last `ROUTE` command id; `ApprovalEffectsState` (`by_command`: action id, command id, Unit, Incident, `before`, `after`), entries dropped when superseded by `ROUTE_COMPLETE`, `HALTED`, or a newer approved `ROUTE`
    - `CMD_REJECTED` rollback (via `CompensateCmdRejected`): clear the Flight_Plan and, only while the Incident is open and the assignment and status still equal `after`, restore `before`'s assignment and status in one update; accumulated overwatch time untouched; the same rollback as 16.13 for a `HALT_LATCHED` publish refusal (via `CompensateHaltLatched`)
    - `on_incident_cancel`: remove the station assignment, set `accumulating` false, record `stopped_at` when never established, leave every Flight_Plan unchanged
    - `drone_dfr_utm/plugin.py` skeleton with aliases, `battery_thresholds() == [35]`, and `validate_settings` for Overwatch_Duration 5–3,600 s
    - _Requirements: 6.8, 16.1, 16.11, 16.12, 16.14, 16.15, 17.5, 17.8, 18.9, 18.11, 24.5_

  - [x] 21.2 Implement App 2 domain tools
    - `drone_dfr_utm/tools.py`: `launch_dfr_sortie` (supplied route, FL 150/300, `HOLD`, Flight_Plan replace, first-sortie assignment + `IN_PROGRESS`), `execute_bingo_fuel_rth` (Path_Planner, current FL or 300, `LAND`, station vacated with `STATION_VACATED` log), `declare_tfr_airspace` (reason 1–200 chars, TFR + `TFR` lock if unlocked, idempotent), `handoff_overwatch_station` (assignment + `IN_PROGRESS` in one commit, no command, cause log taken from the `outgoing_unit` at validation in the order `STATUS_OFFLINE`, `HALT_LATCHED`, `FAULT_OBSTACLE`, Stale, `PLANNED_RELIEF`); `compensate` restoring Flight_Plan, assignment, and Incident status on publish failure
    - Sortie and RTH approvals record an `ApprovalEffect` keyed by the derived command id in the approval transaction, used by the rollbacks of task 21.1
    - _Requirements: 16.2, 16.4, 16.5, 16.6, 16.7, 16.8, 16.10, 16.13, 16.14, 17.2, 17.3, 17.4, 18.5, 18.6, 18.10_

  - [x] 21.3 Implement UTMAirspacePolicyGate
    - `drone_dfr_utm/gate.py`: `check_domain_rules` only, in the design's order `FLIGHT_PLAN_REQUIRED`, `INVALID_ACTION`, `ROUTE_INVALID`, `HANDOFF_NOT_PERMITTED` (a latched `outgoing_unit` counts as failover, so only an `AWAITING_RESTORE`, non-Stale, unlatched outgoing Unit is refused), relief `UNIT_UNAVAILABLE` (a latched relief is unavailable), `BINGO_FUEL` (35 passes, RTH and `outgoing_unit` exempt), `TFR_ACTIVE`, `ALTITUDE_CONFLICT` (own Flight_Plan excluded), `RELIEF_NOT_ON_STATION` (planned relief only, never for a latched outgoing Unit)
    - _Requirements: 16.3, 16.9, 17.1, 17.6, 17.7, 17.9, 17.10, 18.1, 18.2, 18.3, 18.4_

  - [x] 21.4 Implement overwatch accumulation and completion
    - `drone_dfr_utm/overwatch.py`: 250 ms ticker submitting `AppTick`; accumulate Clock time while Overwatch_Established (assigned Unit `IDLE`, Airborne, at the Sector Node, FL 150 or 300), never reset; record `first_established_at`; at Overwatch_Duration set `COMPLETE` whatever the Open_Incident's status (including `NEEDS_OPERATOR` and `AGENT_TIMEOUT`), stop accumulation, and clear the assignment in one commit within 1 s, then request `__sector_complete__` through the SystemActionScheduler; no accumulation for a cancelled Incident
    - _Requirements: 18.7, 18.8, 19.5, 24.5_

  - [x] 21.5 Implement DfrForemanAgent and DfrScriptedFallbackPolicy
    - `drone_dfr_utm/foreman.py`: `system_prompt` (testbed disclaimer, FL rules, bingo rules), `domain_context` (Flight_Plans, TFRs, stations, accumulated time, Halt_Latches), `focus_incident`
    - `drone_dfr_utm/fallback.py`: `DfrScriptedFallbackPolicy`, pure and deterministic, written independently of any test script: first sortie at FL150; on a fault or offline/Stale/latched assigned Unit, TFR + failover handoff + relief sortie at FL300 and descent to FL150; planned relief stacked at FL300 on the 35% trigger, handoff (skipped when the Incident is already `COMPLETE`), RTH of the outgoing Unit; it must drive all three App 2 presets to `COMPLETED`
    - _Requirements: 4.2, 26.9, 26.14_

  - [x] 21.6 Implement App 2 view models and the Tactical Aviation console UI
    - `drone_dfr_utm/viewmodels.py`: FL badges, TFR polygons with full reason, Bingo gauges (`BINGO` below 35), response stopwatch from Core Clock frozen at `first_established_at`, or at the cancellation's Clock time when cancelled before any overwatch, and kept after `COMPLETE` or `CANCELLED`; overwatch panel rows (alias or "none", badge, accumulated vs duration in `MM:SS`)
    - `app2-drone-dfr-utm/ui/`: `theme.css` and Lit panels, plus the fixed disclaimer banner visible in both Run_Modes and while disconnected
    - _Requirements: 13.5, 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 19.7, 19.8, 19.9_

  - [x] 21.7 Wire DroneDfrUtmPlugin and the App 2 boundary test
    - Complete `plugin.py`: `create_gate`, `create_foreman`, `domain_tools`, `world_state_extensions`, `event_handlers`, `tickers` (overwatch), `dashboard_extension`, `scripted_fallback_policy` (`DfrScriptedFallbackPolicy`)
    - `app2-drone-dfr-utm/tests/test_boundary.py` calling `run_boundary_check`
    - _Requirements: 13.5, 20.5, 26.8_

  - [ ]* 21.8 Write the UTM reference predicate and model-based property
    - `app2-drone-dfr-utm/tests/reference_utm.py` (no import of `drone_dfr_utm.gate` or `core_engine.gate`), covering a latched `outgoing_unit` as failover and a latched relief as unavailable
    - **Property 44: UTM_Gate matches its reference predicate**
    - **Validates: Requirements 16.2, 16.3, 16.7, 16.9, 17.1, 17.4, 17.6, 17.7, 17.10, 18.1, 18.2, 18.3, 18.4, 21.2**

  - [ ]* 21.9 Write property test for the Flight_Plan lifecycle
    - Events include `HALTED`, `CMD_REJECTED` for the last `ROUTE`, and Incident_Cancel
    - **Property 45: Flight_Plan lifecycle**
    - **Validates: Requirements 16.10, 16.11, 16.12, 24.5**

  - [ ]* 21.10 Write stateful property test for Flight_Plan separation
    - **Property 46: Flight_Plan separation**
    - **Validates: Requirements 17.9**

  - [ ]* 21.11 Write stateful property test for station assignment
    - Rules include E-Stop, `CMD_REJECTED` rollback, and Incident_Cancel
    - **Property 47: Overwatch_Station assignment invariant**
    - **Validates: Requirements 16.5, 16.8, 18.5, 18.6, 18.11, 24.5**

  - [ ]* 21.12 Write property test for overwatch accumulation
    - Timelines include `CMD_REJECTED` rollbacks and Incidents in `NEEDS_OPERATOR` and `AGENT_TIMEOUT`
    - **Property 48: Overwatch accumulation and completion**
    - **Validates: Requirements 18.7, 18.8**

  - [ ]* 21.13 Write property test for publish-failure rollback
    - **Property 49: Publish failure rolls back App 2 state**
    - **Validates: Requirements 16.13**

  - [ ]* 21.14 Write property test for the response stopwatch
    - Timelines include cancellation before and after first overwatch
    - **Property 38: Response stopwatch freezes at first overwatch**
    - **Validates: Requirements 19.5, 19.6, 19.9**

  - [ ]* 21.15 Run the shared core properties against UTM_Gate
    - `app2-drone-dfr-utm/tests/test_core_props.py` importing `boneyard_testkit.core_props` modules for Properties 8 (adding `declare_tfr_airspace`), 13, 14, 15, 16, 17, 19, 30 (adding the TFR-close check), 35 (TFR and overwatch checkers), and 51 with the App 2 registry and gate
    - `app2-drone-dfr-utm/tests/test_d18_props.py` importing `boneyard_testkit.d18_props` modules for Properties 60, 61, 67 (with the station-cancel checker), 68 (with the timer-completion check), 69, 70, 71 (with `DfrScriptedFallbackPolicy`), and 72 with the App 2 gate and plugin; together with tasks 21.19 and 21.20 this gives the App 2 suite every D18 property that Requirement 21 places in it
    - _Requirements: 5.8, 17.3, 17.5, 18.8, 21.2, 21.3, 21.17, 21.18, 21.20, 21.21, 21.22, 21.23, 21.26_

  - [ ]* 21.16 Write unit tests for App 2 examples
    - Handoff cause order (18.10) including `HALT_LATCHED`, 35% trigger registration, `dispatch_unit` rejected `FLIGHT_PLAN_REQUIRED`, RTH Flight_Level 300 when null, Overwatch_Duration setting errors, disclaimer banner text, latched outgoing Unit handed off as failover
    - _Requirements: 16.6, 16.9, 17.8, 18.4, 18.9, 18.10, 19.8_

  - [ ]* 21.17 Write the App 2 D2 reference scenario test
    - `app2-drone-dfr-utm/tests/scenarios/test_d2_reference.py` (0.5 s step interval, 5 s Overwatch_Duration, scripted model in the module); asserts the 21.5 list within 60 s
    - Parametrized over `agent=["scripted_chat_model", "fallback"]`; the fallback variant also asserts zero LLM requests and a run token total of 0
    - _Requirements: 21.5, 21.7, 21.8, 21.24_

  - [ ]* 21.18 Write the App 2 LWT failover scenario test
    - `app2-drone-dfr-utm/tests/scenarios/test_lwt_failover.py`: kill the assigned Unit while the other is available; assert `STATUS_OFFLINE`, handoff to the other Unit, at most one assigned Unit throughout, Incident `COMPLETE`
    - Parametrized over `agent=["scripted_chat_model", "fallback"]`
    - _Requirements: 21.6, 21.7, 21.24_

  - [ ]* 21.19 Write stateful property test for Flight_Plans after CMD_REJECTED
    - `app2-drone-dfr-utm/tests/test_flight_plan_cmd_rejected.py`
    - Tag: `# Feature: bone-yard-skeleton, Property 65: No Flight_Plan between CMD_REJECTED and the next approved ROUTE`
    - **Property 65: No Flight_Plan between CMD_REJECTED and the next approved ROUTE**
    - **Validates: Requirements 16.12, 16.15, 21.20**

  - [ ]* 21.20 Write property test for the CMD_REJECTED rollback
    - `app2-drone-dfr-utm/tests/test_cmd_rejected_rollback.py`, interleaving later handoffs, completions, cancellations, and overwatch ticks before the rejection
    - Tag: `# Feature: bone-yard-skeleton, Property 66: CMD_REJECTED rolls back only what the approval set`
    - **Property 66: CMD_REJECTED rolls back only what the approval set**
    - **Validates: Requirements 16.14, 18.11**

- [x] 22. One-Click Demo Scenarios: App 2 presets
  - [x] 22.1 Implement App 2 demo presets
    - `drone_dfr_utm/scenarios.py`: `overwatch_established_with(s, unit_id, levels)` predicate; `d2_daa_failover`, `lwt_c2_failover`, `bingo_fuel_relief` with the design's titles, descriptions, labels (including "Injecting DAA conflict on B2_C2"), actions, 120 s timeouts, and final-step timeout `OVERWATCH_DURATION_S + 120`; return them from `DroneDfrUtmPlugin.demo_scenarios()` in that order
    - _Requirements: 23.3, 23.4, 23.5, 23.6_

  - [ ]* 22.2 Write unit tests for App 2 preset definitions
    - Registered ids, titles, labels, actions, and timeouts for a non-default Overwatch_Duration; catalogue passes `validate_catalogue`
    - _Requirements: 23.3, 23.4, 23.5, 23.6_

  - [ ]* 22.3 Run the shared runner properties in the App 2 suite
    - `app2-drone-dfr-utm/tests/test_scenario_runner.py` importing `boneyard_testkit.runner_props` modules for Properties 52–59 with the real App 2 catalogue plus generated catalogues
    - _Requirements: 21.13, 21.14_

  - [ ]* 22.4 Write App 2 preset end-to-end tests
    - `app2-drone-dfr-utm/tests/scenarios/test_presets_e2e.py` (0.5 s step interval, 5 s Overwatch_Duration, scripts branching on snapshot state); assert `COMPLETED`, Scenario_Incident `COMPLETE`, green LED, no `UNGATED_ACTION`, plus the preset extras (TFR on B2_C2 and handoff; `STATUS_OFFLINE` and single assignment; RTH approved and no other unit1 Tool_Call approved after the battery drop)
    - Parametrized over `agent=["scripted_chat_model", "fallback"]`; the fallback variant shows `DfrScriptedFallbackPolicy` completes all three presets with zero LLM requests
    - _Requirements: 21.15, 21.24, 26.14_

- [x] 23. Final checkpoint - Full system
  - Run `uv run pytest skeleton-core/tests skeleton-core/edge_nodes/conformance`, `uv run pytest app1-yard-dispatcher/tests`, `uv run pytest app2-drone-dfr-utm/tests`, `uv run python scripts/run_app_suites.py --trigger save`, `pio test -d skeleton-core/edge_nodes/firmware -e native`, and `npm --prefix skeleton-core/ui_components/web test`; confirm both app Boundary_Check tests report no violations.
  - Ensure all tests pass, ask the user if questions arise.

### Phase D: demo readiness

- [x] 24. Implementation-time design changes (recorded; already implemented in Phases A–C)
  - No work. This task records the D20 changes so that every changed design element maps to a task. Each item is implemented and covered by the existing suites (skeleton-core 849 passed / 1 skipped, App 1 126, App 2 196)
  - `AppPlugin.create_gate(settings, clock, registry)` with the shared ToolRegistry (tasks 7.1, 18.6, 21.7)
  - `DashboardExtension.control_labels` → `hello.control_labels`; App 2 "Inject DAA conflict" (tasks 10.1, 10.5, 21.7)
  - Optional plugin `holding_unit` resolver used by Foreman, hub, and ControlService (tasks 7.4, 10.2, 11.5)
  - WorldStateExtension hooks `on_tick`, `on_obstacle_cleared`, `on_route_approved`, `on_route_compensated` with the `Compensation` cause and before/after values (tasks 4.1, 6.4, 18.1, 21.1)
  - `SECTOR_COMPLETE` trigger and SystemActionScheduler send; Incident_Cancel direct path; no double send (tasks 11.2, 11.5, 18.2, 21.4)
  - CycleRunner `CompensateCmdRejected`, `ROUND_LIMIT = 16`, outcomes `POLICY_ERROR` and `FALLBACK_SWITCH` (tasks 7.3, 7.4, 7.6)
  - `FAULT_OBSTACLE.edge_id` accepts any string (task 2.1); sorted set members in snapshot JSON (task 4.1)
  - WebSocket E_Stop task, `GATE_ERROR` on handler exceptions, `scenario_status` on `control_result` (tasks 10.3, 13.4)
  - `BONEYARD_LLM_MODEL` required with provider and key; `BONEYARD_LLM_API_KEY` (task 3.2)
  - Panel modules export `panels = [{tag, slot}]` (tasks 10.4, 18.5, 21.6)
  - App 2 `app2.approval_effects`, Flight_Plan in `on_route_approved`, guarded rollback (task 21.1)
  - One batch per cycle in both fallback policies; App 2 ground-launch failover relief (tasks 18.4, 21.5)
  - App 1 has no ticker; the hub's 1 Hz tick refreshes the SLA view (tasks 10.2, 18.6)
  - Python 3.14 `.venv`; Test_Hook command `.venv/bin/python scripts/run_app_suites.py` (task 16.2)
  - _Requirements: 4.2, 4.7, 5.6, 6.8, 12.4, 13.5, 13.9, 14.7, 15.7, 15.10, 16.14, 18.8, 21.9, 24.6, 26.6, 26.9_

- [x] 25. Install environment
  - [x] 25.1 Replace the hand-written package metadata with real editable installs
    - Edit `skeleton-core/pyproject.toml` only: add `"websockets>=12"` to `[project].dependencies` (uvicorn needs it to serve `/ws`; it is installed today only by accident)
    - Run, in order:
      - `.venv/bin/python -m ensurepip --upgrade`
      - `.venv/bin/python -m pip uninstall -y boneyard-core yard-dispatcher drone-dfr-utm`
      - `.venv/bin/python -m pip install -e ./skeleton-core -e ./app1-yard-dispatcher -e ./app2-drone-dfr-utm`
    - The last command needs network access once (pip fetches `setuptools` for the build). If it fails for lack of network, stop and report; do not hand-write any `dist-info` file
    - Acceptance: `.venv/bin/python -c "from importlib.metadata import entry_points as e; print(sorted(x.name for x in e(group='boneyard.apps')))"` prints `['app1', 'app2']`; `.venv/bin/boneyard-core --help` exits 0; `.venv/bin/python -m pip show yard-dispatcher` shows an `Editable project location`
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests -q`, `.venv/bin/python -m pytest app1-yard-dispatcher/tests -q`, `.venv/bin/python -m pytest app2-drone-dfr-utm/tests -q` (same pass counts as before)
    - _Requirements: 31.6_

  - [x] 25.2 Replace the skipped entry-point test with real assertions
    - File: `skeleton-core/tests/test_plugin.py` only. Replace `test_default_lookup_uses_installed_entry_point_group` (around line 205) with two tests:
      - `test_installed_entry_points_resolve_both_apps`: the `boneyard.apps` group contains `app1` and `app2`; for each, `load_plugin(_settings(name))` returns a plugin with a non-empty `name` whose `scripted_fallback_policy()` is not `None`. Use only the entry-point lookup; do not import `yard_dispatcher` or `drone_dfr_utm`
      - `test_missing_entry_point_is_a_clean_error`: `load_plugin(_settings("app1"), [])` raises `PluginError` matching `no entry point 'app1'`
    - Acceptance: the file has no `pytest.skip`
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_plugin.py -q -rs` reports 0 skipped; `.venv/bin/python -m pytest skeleton-core/tests/test_boundary_live.py -q`
    - _Requirements: 31.7_

- [x] 26. Embedded_Broker for SIM
  - [x] 26.1 Move the in-memory broker into the core and add the command ACL
    - Create `skeleton-core/core_engine/mqtt/embedded.py` with the code now in `skeleton-core/testkit/broker.py`, renamed `InMemoryBroker` → `EmbeddedBroker` and `InMemoryTransport` → `EmbeddedTransport`; move `PublishedRecord`, `topic_matches`, and the filter/topic validators with them
    - `EmbeddedBroker.__init__(self, *, cmd_publisher_client_id: str | None = None, record: bool = False)`. `record=False` leaves `self.published` empty. When `cmd_publisher_client_id` is set, `_route` drops any message whose topic matches `fleet/units/+/cmd` or `fleet/sectors/+/cmd` and whose client id differs, delivers it to nobody, and logs `embedded_broker_cmd_refused` with `client_id` and `topic` (structlog)
    - Add `EmbeddedTransport.pending_count() -> int`: messages delivered to this client and not yet read from `messages()`
    - Rewrite `skeleton-core/testkit/broker.py` as a shim: `class InMemoryBroker(EmbeddedBroker)` whose `__init__` calls `super().__init__(record=True)`; `InMemoryTransport = EmbeddedTransport`; re-export every name the old module exported (keep its `__all__`)
    - Acceptance: no other file changes; every existing test still passes
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests -q`, `.venv/bin/python -m pytest app1-yard-dispatcher/tests app2-drone-dfr-utm/tests -q`, `.venv/bin/python -m pytest skeleton-core/tests/test_boundary_live.py -q`
    - _Requirements: 27.3, 27.4, 27.5_

  - [x] 26.2 Write unit tests for the Embedded_Broker
    - Create `skeleton-core/tests/test_embedded_broker.py`: wildcard delivery (`+`, `#`); delivered QoS is the minimum of publish and subscription QoS; Last Will delivered on `abort()` and not on `disconnect()`; session takeover publishes the old Will; with `cmd_publisher_client_id="boneyard-core"`, a publish to `fleet/units/unit1/cmd` or `fleet/sectors/D2/cmd` from `sim-unit1` reaches no subscriber and is logged (use `structlog.testing.capture_logs`), while the same publish from `boneyard-core` is delivered; telemetry from any client is delivered; `record=False` keeps `published` empty; `boneyard_testkit.broker.InMemoryBroker()` records and has no ACL; `pending_count()` counts unread messages
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_embedded_broker.py -q`
    - _Requirements: 27.4, 27.5_

  - [ ]* 26.3 Write property test for the Embedded_Broker ACL
    - Create `skeleton-core/tests/test_embedded_broker_props.py`, tag `# Feature: bone-yard-skeleton, Property 73: The Embedded_Broker refuses command publishes from other clients`
    - **Property 73: The Embedded_Broker refuses command publishes from other clients**
    - **Validates: Requirements 27.4, 27.5**

  - [x] 26.4 Add the `BONEYARD_BROKER_MODE` setting
    - File: `skeleton-core/core_engine/settings.py`. Add `class BrokerMode(StrEnum)` with `EXTERNAL = "external"`, `EMBEDDED = "embedded"` (export it), and field `BROKER_MODE: BrokerMode = BrokerMode.EXTERNAL`. In `load()` add the error `BONEYARD_BROKER_MODE: embedded is only allowed with BONEYARD_RUN_MODE=SIM` to the collected errors when the mode is `embedded` and the Run_Mode is `HARDWARE`; an unknown value is reported by the existing field validation and must name `BONEYARD_BROKER_MODE`
    - Create `skeleton-core/tests/test_settings_broker_mode.py`: absent → `EXTERNAL`; `embedded` + `SIM` loads; `embedded` + `HARDWARE` (with a valid 32-character operator token) raises `SettingsError` whose errors name `BONEYARD_BROKER_MODE`; value `mosquitto` raises an error naming `BONEYARD_BROKER_MODE`
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_settings_broker_mode.py -q` and `.venv/bin/python -m pytest skeleton-core/tests -q`
    - _Requirements: 27.1, 27.2_

  - [x] 26.5 Wire the Embedded_Broker into the entry point
    - File: `skeleton-core/core_engine/main.py`. In `make_transport_factories`, when `settings.BROKER_MODE is BrokerMode.EMBEDDED`, create one `EmbeddedBroker(cmd_publisher_client_id=CORE_CLIENT_ID)` (import `CORE_CLIENT_ID` from `core_engine.container`) and return `(broker.client, broker.client)`. In `_deployment_errors`, skip `check_hosted_broker_conf` and `check_hosted_broker_url` when embedded. In `run()`, add `broker_mode` to the `dashboard_listening` log, plus `broker_host` and `broker_port` (from `broker_endpoint`) when external; never log credentials
    - Create `skeleton-core/tests/test_main_embedded.py`, reusing the fake plugin and entry-point pattern of `skeleton-core/tests/test_main.py`: (1) embedded factories return `EmbeddedTransport`s on one broker (a message published by one connected client reaches a subscriber on another); (2) `prepare()` with `BONEYARD_HOSTED=true`, `BONEYARD_BROKER_MODE=embedded`, and a non-existent `hosted_broker_conf` path succeeds; (3) `main([...], environ=..., entry_points=..., serve=<stub returning at once>)` in SIM + embedded returns 0 without `transport_factories`; (4) the captured `dashboard_listening` log has `broker_mode="embedded"`
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_main_embedded.py skeleton-core/tests/test_main.py -q`
    - _Requirements: 27.3, 27.6, 27.7, 27.8_

- [x] 27. Checkpoint - Embedded_Broker
  - Run `.venv/bin/python -m pytest skeleton-core/tests -q`, `.venv/bin/python -m pytest app1-yard-dispatcher/tests -q`, `.venv/bin/python -m pytest app2-drone-dfr-utm/tests -q`.
  - Ensure all tests pass, ask the user if questions arise.

- [x] 28. Reset isolation and reconnecting a killed Unit
  - [x] 28.1 Add quiesce, resume, sequence floors, and placement to the simulator
    - Files: `skeleton-core/edge_nodes/virtual_hardware/sim_unit.py`, `sim_wayside.py`, `simulator.py`
    - `SimUnit.last_seq -> int` (last sequence number published, 0 before any); `SimUnit.quiesce()` and `resume()`: while quiesced, nothing is published (telemetry and events produced meanwhile are dropped, not queued); `SimUnit.reset()` must not publish while quiesced and must not restart the sequence counter; after `resume()` the next message uses `last_seq + 1`. `SimWayside` publishes no alert while quiesced
    - `VirtualHardwareSimulator.quiesce() -> dict[str, int]` (quiesces every device, returns `{unit_id: last_seq}`), `resume()`, and `place_unit(unit_id, node)`: puts a connected Unit stopped at `node`, `IDLE`, empty Edge, keeping its Flight_Level and battery (raises `ValueError` for a killed Unit or a non-Grid Node)
    - Create `skeleton-core/tests/test_sim_quiesce.py`: no publish while quiesced (check `InMemoryBroker.published`); sequence numbers continue after `reset()` + `resume()`; `place_unit` makes the next telemetry report the Node; `place_unit` on a killed Unit raises
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_sim_quiesce.py skeleton-core/tests/test_sim_unit.py skeleton-core/tests/test_sim_wayside.py -q`
    - _Requirements: 33.1, 33.4, 34.5_

  - [x] 28.2 Add the reset sequence floor and the ingress drain
    - Files: `skeleton-core/core_engine/world_state/graph.py` (the `Reset` mutation gains `seq_floor: Mapping[str, int] | None = None`; on commit each listed Unit's `last_seq` is set to its floor, others to `None` as today), `skeleton-core/core_engine/world_state/ingress.py` (`async def drain(self, timeout: float) -> bool`: returns `True` once the transport's `pending_count()` is 0 and no message is being applied, `False` after `timeout`; returns `True` at once if the transport has no `pending_count`), and `skeleton-core/core_engine/mqtt/transport.py` (`SubscribeOnlyTransport` forwards `pending_count` when the inner transport has it)
    - Create `skeleton-core/tests/test_reset_isolation.py` with: `Reset(seq_floor={"unit1": 10})` then telemetry `seq` 9 and 10 discarded, 11 applied; `Reset()` keeps accepting any `seq`; `drain()` with queued messages on an `EmbeddedTransport` returns `True` after they are applied
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_reset_isolation.py skeleton-core/tests/test_world_state_graph.py skeleton-core/tests/test_reducer.py -q`
    - _Requirements: 33.2, 33.3_

  - [x] 28.3 Reorder the Judge reset
    - Files: `skeleton-core/core_engine/operator/controls.py` (`ControlService.__init__` gains `ingress_drain: Callable[[float], Awaitable[bool]] | None = None`; `_reset` runs: `cancel_all`, `floors = await sim.quiesce()`, `await ingress_drain(0.5)` when set, `await sim.reset()`, `world.submit(wsg.Reset(seq_floor=floors))`, `sim.resume()`, `cancel_all`; `sim.resume()` also runs if a later step fails) and `skeleton-core/core_engine/container.py` (pass `ingress.drain` when the core transport has `pending_count`, else `None`)
    - Add to `skeleton-core/tests/test_reset_isolation.py`: in `ScenarioHarness`, with unit1 moving, place an obstacle and reset before the harness lets ingress run; after the reset unit1 is `IDLE` at A1 and `B2_C2` (or the faulted Edge) is not locked; a telemetry message from unit1 after the reset is applied
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_reset_isolation.py skeleton-core/tests/test_judge_reset.py skeleton-core/tests/test_scenario_wiring.py -q`
    - _Requirements: 33.1, 33.2, 33.3, 33.4, 33.5_

  - [ ]* 28.4 Write property test for reset isolation
    - Create `skeleton-core/tests/test_reset_isolation_props.py`, tag `# Feature: bone-yard-skeleton, Property 75: A reset discards every pre-reset device message`
    - **Property 75: A reset discards every pre-reset device message**
    - **Validates: Requirements 33.1, 33.2, 33.4**

  - [x] 28.5 Add the `sim.reconnect_unit` control
    - Files: `skeleton-core/ui_components/protocol.py` (control model `sim.reconnect_unit {unit_id}`, added to the SIM allow-list only), `skeleton-core/core_engine/operator/controls.py` (frozen dataclass `Reconnect(unit_id: str)` defined in this module, not in `core_engine/scenarios/actions.py`; handler under the control lock: `BAD_ARGUMENT` for a missing or unknown `unit_id` or a Unit that is not killed, else `await sim.reconnect(unit_id)`; `SIM_DISABLED` when no simulator; after a successful Restore_Unit commit in SIM, `_restore_unit` calls `sim.place_unit(unit_id, node)`)
    - Update control-list expectations in `skeleton-core/tests/test_ws_protocol.py` and `skeleton-core/tests/test_dashboard_server.py` only if they enumerate the allow-list
    - Create `skeleton-core/tests/test_reconnect_control.py` (ScenarioHarness, FakeClock): kill unit1 → `STATUS_OFFLINE` → `sim.reconnect_unit` → first telemetry → `AWAITING_RESTORE` → `op.restore_unit` at A1 → `IDLE` at A1 and the next telemetry reports A1; `BAD_ARGUMENT` for `unit3`, missing `unit_id`, and a Unit that is not killed; `SIM_DISABLED` in HARDWARE
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_reconnect_control.py skeleton-core/tests/test_ws_protocol.py skeleton-core/tests/test_dashboard_server.py skeleton-core/tests/test_operator_controls.py -q`
    - _Requirements: 11.5, 12.4, 12.8, 34.1, 34.2, 34.3, 34.5_

  - [x] 28.6 Show a Reconnect control in the Judge_Control_Bar
    - Files: `skeleton-core/ui_components/viewmodels.py` (per-Unit `sim_killed: bool`, default `False`), `skeleton-core/ui_components/hub.py` (accepts an optional `killed_units: Callable[[], frozenset[str]]` and passes it to the view model), `skeleton-core/core_engine/container.py` (in SIM pass `lambda: frozenset(u for u in ("unit1", "unit2") if simulator.is_killed(u))`), `skeleton-core/ui_components/web/src/by-judge-bar.ts` (a "Reconnect" button per Unit with `sim_killed`, sending `{"type":"sim.reconnect_unit","unit_id":u}`, disabled while disconnected)
    - Tests: add a case to `skeleton-core/tests/test_dashboard_viewmodels.py` for `sim_killed`; create `skeleton-core/ui_components/web/test/by-judge-bar-reconnect.test.ts` (button shown only for killed Units, sends the control, disabled after socket close)
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_dashboard_viewmodels.py -q`, `npm --prefix skeleton-core/ui_components/web test`, `npm --prefix skeleton-core/ui_components/web run build`
    - _Requirements: 34.4_

- [x] 29. Wayside COMPLETE retry
  - [x] 29.1 Add a publish-failure callback to the CommandPublisher
    - File: `skeleton-core/core_engine/publishing/command_publisher.py`. Constructor kwarg `on_publish_failed: Callable[[ProposedAction], None] | None = None`, called once after a `PUBLISH_FAILED` discard; an exception raised by the callback is logged and never propagates. No other behaviour changes
    - Create `skeleton-core/tests/test_command_publisher_failed_hook.py`: callback called with the action when the broker is down (`InMemoryBroker.go_down()`), not called on success, not called for `UNGATED_ACTION` or `HALT_LATCHED`; a raising callback still returns `PUBLISH_FAILED`
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_command_publisher_failed_hook.py skeleton-core/tests/test_command_publisher.py -q`
    - _Requirements: 32.1_

  - [x] 29.2 Retry pending wayside COMPLETEs in the SystemActionScheduler
    - Files: `skeleton-core/core_engine/system_actions.py` and `skeleton-core/core_engine/container.py`
    - `SystemActionScheduler.note_publish_failed(action)`: when any command of the action is a `SectorCommand` with `cmd == "COMPLETE"`, store `PendingWaysideComplete(sector, incident_id, created_at, last_attempt_at)` (one per Sector; a new one replaces the old)
    - A loop (started with the scheduler's other tasks) wakes every 0.5 s on the Clock. With the core transport connected (`is_connected` callable passed in by the container), it submits a new `__sector_complete__(sector)` when the transport has just reconnected or the last attempt was ≥ 2 s ago. It removes the record when that publish succeeds, when the snapshot has an Open_Incident for the Sector, when the World_State_Graph `reset_count` changed since the record was created, or 300 s after `created_at`, and logs `wayside_complete_retry_done` with `sector` and `reason`
    - Container: pass `on_publish_failed=scheduler.note_publish_failed` to the CommandPublisher and `is_connected=core_transport.is_connected` to the scheduler (construct the scheduler first if needed)
    - Create `skeleton-core/tests/test_wayside_retry.py`, testing the scheduler with fakes in the style of `skeleton-core/tests/test_system_actions.py`: disconnected → no submit; reconnect → one submit within 1 s of fake time; failed retry → next attempt after 2 s; success removes; new Open_Incident removes; reset removes; 300 s removes; a second failure for the same Sector keeps one record
    - Create `app1-yard-dispatcher/tests/test_complete_publish_failed.py`: with the broker down, an approved `complete_dock_delivery` returns `PUBLISH_FAILED`, the Incident stays `COMPLETE`, and the publisher's callback received an action with a `COMPLETE` `SectorCommand` (follow the harness pattern in `app1-yard-dispatcher/tests/test_domain_tools.py`)
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_wayside_retry.py skeleton-core/tests/test_system_actions.py skeleton-core/tests/test_sector_complete.py -q` and `.venv/bin/python -m pytest app1-yard-dispatcher/tests/test_complete_publish_failed.py -q`
    - _Requirements: 14.7, 32.1, 32.2, 32.3, 32.4_

  - [ ]* 29.3 Write property test for the wayside retry
    - Create `skeleton-core/tests/test_wayside_retry_props.py`, tag `# Feature: bone-yard-skeleton, Property 74: Wayside COMPLETE is retried exactly once to success`
    - **Property 74: Wayside COMPLETE is retried exactly once to success**
    - **Validates: Requirements 32.1, 32.2, 32.3, 32.4, 32.5**

- [x] 30. Optional Anthropic LLM path
  - [x] 30.1 Add the `llm-anthropic` extra and report the LLM in `engine_status`
    - Files: `skeleton-core/pyproject.toml` (`[project.optional-dependencies]` gains `llm-anthropic = ["langchain-anthropic>=0.3"]`), `skeleton-core/core_engine/agent/fallback.py` (`EngineStatus` gains `llm_provider: str | None = None`, `llm_model: str | None = None`), `skeleton-core/ui_components/protocol.py` (`EngineStatusPayload` gains both fields; `from_status` copies them), and the place that builds the initial `EngineStatus` in `skeleton-core/core_engine/agent/cycle_runner.py` or `skeleton-core/core_engine/container.py` (fill both only in `LLM` mode with a chat model; `None` in fallback mode)
    - Do not install `langchain-anthropic`. Create `skeleton-core/tests/test_llm_demo_path.py` that injects a stub module `langchain_anthropic` with a `ChatAnthropic` class (records kwargs, has `bind_tools`) through `monkeypatch.setitem(sys.modules, ...)`: `build_chat_model` returns the stub with `api_key` a `SecretStr`, `max_retries=0`, `timeout=15`; with key `sk-test-SECRET123`, the key string appears in no `structlog.testing.capture_logs` entry during `prepare()` and not in `EngineStatusPayload.model_dump_json()`; the payload has `llm_provider == "anthropic"` and the model name; with no key in SIM the engine status is `SCRIPTED_FALLBACK` with both fields `None`
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_llm_demo_path.py skeleton-core/tests/test_fallback.py skeleton-core/tests/test_ws_protocol.py -q`
    - _Requirements: 30.1, 30.2, 30.3, 30.4, 30.5, 30.6_

  - [x] 30.2 Show the agent mode in the Dashboard banner
    - File: `skeleton-core/ui_components/web/src/by-banner.ts`: in `LLM` mode with `llm_provider` set, show `Agent: LLM (<provider>, <model>)`; keep `FALLBACK_BANNER_TEXT` unchanged for fallback mode
    - Create `skeleton-core/ui_components/web/test/by-banner-llm.test.ts`: LLM text shown for an `engine_status` fixture with provider and model; fallback text shown for `SCRIPTED_FALLBACK`; nothing extra when `llm_provider` is null in `LLM` mode
    - Verify: `npm --prefix skeleton-core/ui_components/web test`, `npm --prefix skeleton-core/ui_components/web run build`
    - _Requirements: 30.4_

- [x] 31. Checkpoint - Core demo features
  - Run `.venv/bin/python -m pytest skeleton-core/tests -q`, `.venv/bin/python -m pytest app1-yard-dispatcher/tests -q`, `.venv/bin/python -m pytest app2-drone-dfr-utm/tests -q`, `npm --prefix skeleton-core/ui_components/web test`.
  - Ensure all tests pass, ask the user if questions arise.

- [x] 32. Demo_Launcher
  - [x] 32.1 Write `scripts/demo.py`
    - File: `scripts/demo.py` (standard library; `websockets` imported lazily only to print preset titles, skipped if the import fails). Functions as in the design "Demo_Launcher" table: `parse_args`, `required_builds(repo_root, app)`, `missing_builds(builds)`, `child_env(base_env, app, port, broker_url)`, `wait_ready(url, proc, timeout=30.0)`, and `main(argv=None, *, repo_root=<folder above scripts/>, child_cmd=None)`; `child_cmd` defaults to `[sys.executable, "-m", "core_engine", "--host", "127.0.0.1", "--port", str(port)]`
    - Behaviour: exit 2 with usage for a missing or bad `--app`; with missing builds and no `--build`, exit 1 listing each missing file and its `npm --prefix ... run build` command; with `--build`, run the build commands and exit 1 if one fails; start the child with `cwd=repo_root` and the child env; echo child output and keep the last 40 lines; on ready print `Dashboard: http://127.0.0.1:<port>/` and the preset titles; on child early exit or 30 s timeout, stop the child, print the 40 lines, exit 1; on SIGINT or SIGTERM send SIGINT to the child, wait 10 s, kill if needed, exit 0 after a clean child exit. Print no environment values
    - Verify: `.venv/bin/python scripts/demo.py --help` exits 0; `.venv/bin/python scripts/demo.py` exits 2
    - _Requirements: 28.1, 28.2, 28.3, 28.4, 28.5, 28.6, 28.7, 28.8, 28.9_

  - [x] 32.2 Write unit tests for the Demo_Launcher
    - Create `skeleton-core/tests/test_demo_launcher.py`, loading `scripts/demo.py` with `importlib.util.spec_from_file_location` (it is not a package): bad and missing `--app` exit 2; `required_builds` paths for app1 and app2; `missing_builds` on a `tmp_path` tree; `child_env` sets `BONEYARD_RUN_MODE=SIM`, `BONEYARD_APP`, `BONEYARD_BROKER_MODE=embedded`, switches to `external` + `BONEYARD_BROKER_URL` with `--broker-url`, and passes `BONEYARD_LLM_API_KEY` through unchanged; `main(["--app","app1"], repo_root=tmp_path)` with no builds exits 1 and prints both `npm --prefix` commands; `main` with complete fake builds and `child_cmd=[sys.executable, "-c", "import sys; sys.exit(3)"]` exits 1 and leaves no child running; captured output never contains the value of a test `BONEYARD_LLM_API_KEY`
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_demo_launcher.py -q` and `.venv/bin/python -m pytest skeleton-core/tests/test_boundary_live.py -q`
    - _Requirements: 28.1, 28.2, 28.3, 28.4, 28.6, 28.8, 28.9_

- [x] 33. Live smoke tests
  - [x] 33.1 Write the LiveServer test helper
    - File: `skeleton-core/testkit/live.py` (package `boneyard_testkit.live`). `free_port()`; `LiveServer(app: str, env_overrides: Mapping[str, str] = {})` context manager: env = `os.environ` without any `BONEYARD_*` key, plus `BONEYARD_RUN_MODE=SIM`, `BONEYARD_APP=app`, `BONEYARD_BROKER_MODE=embedded`, `BONEYARD_SIM_STEP_INTERVAL_S=0.5`, and the overrides; starts `[sys.executable, "-m", "core_engine", "--host", "127.0.0.1", "--port", port]` with output to a temp file; waits up to 30 s for `GET /` 200; on exit sends SIGINT, waits 10 s, then kills; `base_url`, `ws_url`, `http_get(path) -> (status, bytes)` (urllib), `output_tail(n=40)`. Do not import any app package
    - Acceptance: importing `boneyard_testkit.live` needs no app and no network
    - Verify: `.venv/bin/python -c "import boneyard_testkit.live"` and `.venv/bin/python -m pytest skeleton-core/tests/test_boundary_live.py -q`
    - _Requirements: 29.1, 29.5_

  - [x] 33.2 Write the App 1 live smoke test
    - Create `app1-yard-dispatcher/tests/test_live_smoke.py`, marked `@pytest.mark.scenario_slow`. First assert the four build files exist (`skeleton-core/ui_components/web/dist/index.html`, `boneyard-ui.js`, `app1-yard-dispatcher/ui/dist/panels.js`, `theme.css`), failing with the build command if not. With `LiveServer("app1")`: `GET /` contains `<html`; `/boneyard-ui.js`, `/app/panels.js`, `/app/theme.css` return 200 and non-empty; over `websockets.sync.client.connect(ws_url)`, read messages until both `hello` (app name non-empty, `panels` non-empty, `demo_scenarios` ids include `d2_obstacle_failover`) and `snapshot` were seen; send `{"type":"sim.run_scenario","scenario_id":<first catalogue id>}`; read `scenario_status` messages until `COMPLETED` within 90 s; on failure include the last Scenario_Status and `output_tail()`
    - Verify: `.venv/bin/python -m pytest app1-yard-dispatcher/tests/test_live_smoke.py -q`
    - _Requirements: 29.1, 29.2, 29.3, 29.4, 29.5, 29.6_

  - [x] 33.3 Write the App 2 live smoke test
    - Create `app2-drone-dfr-utm/tests/test_live_smoke.py`, same as 33.2 with `LiveServer("app2", {"BONEYARD_OVERWATCH_DURATION_S": "5"})`, the App 2 build files, `hello.control_labels["sim.place_obstacle"] == "Inject DAA conflict"`, and first preset `d2_daa_failover`
    - Verify: `.venv/bin/python -m pytest app2-drone-dfr-utm/tests/test_live_smoke.py -q`, then `.venv/bin/python scripts/run_app_suites.py --trigger save` (the hook run must exclude both live tests through `scenario_slow`)
    - _Requirements: 29.1, 29.2, 29.3, 29.4, 29.5, 29.6_

- [x] 34. Demo runbook
  - [x] 34.1 Write the README demo runbook
    - File: `README.md` only, with the sections listed in the design "Demo_Runbook": what it is and the simulation disclaimer (31.5, wording from the requirements Introduction and 19.8), prerequisites (Python ≥ 3.12, tested on 3.14; Node.js + npm; Mosquitto optional), install A (`uv sync`) and B (the three commands of task 25.1), build the UIs (`npm --prefix skeleton-core/ui_components/web ci && npm --prefix skeleton-core/ui_components/web run build`, same for `app1-yard-dispatcher/ui` and `app2-drone-dfr-utm/ui`), run (`.venv/bin/python scripts/demo.py --app app1`, `--app app2`, `--build`, `--port`), what to click first and what you should see (design "Demo_Runbook" paragraph), optional LLM (`pip install -e "./skeleton-core[llm-anthropic]"`, `BONEYARD_LLM_PROVIDER=anthropic`, `BONEYARD_LLM_MODEL=<model id>`, `BONEYARD_LLM_API_KEY` in the environment or an env file kept out of git; no key = scripted fallback), optional Mosquitto (`mosquitto -c skeleton-core/broker/mosquitto.sim.conf` and `--broker-url mqtt://127.0.0.1:1883`), running the tests (`.venv/bin/python -m pytest ...` for the three suites, `npm --prefix skeleton-core/ui_components/web test`), troubleshooting (missing UI build, `no entry point 'app1'` → reinstall per install B, port in use → `--port`, provider package missing → install the extra)
    - Verify: `grep -c "scripts/demo.py --app app1" README.md`, `grep -c "scripts/demo.py --app app2" README.md`, `grep -c "not certified avionics" README.md`, `grep -c "llm-anthropic" README.md` each print at least 1
    - _Requirements: 31.1, 31.2, 31.3, 31.4, 31.5_

- [x] 35. Final checkpoint - Demo ready
  - Run `.venv/bin/python -m pytest skeleton-core/tests -q`, `.venv/bin/python -m pytest app1-yard-dispatcher/tests -q`, `.venv/bin/python -m pytest app2-drone-dfr-utm/tests -q` (these include both live smoke tests), `.venv/bin/python scripts/run_app_suites.py --trigger save`, `npm --prefix skeleton-core/ui_components/web test`, `npm --prefix skeleton-core/ui_components/web run build`, `npm --prefix app1-yard-dispatcher/ui run build`, `npm --prefix app2-drone-dfr-utm/ui run build`; confirm `test_boundary_live.py` and both app `test_boundary.py` report no violations.
  - Ensure all tests pass, ask the user if questions arise.

## Phase E: Presenter flow and demo verification

- [x] 36. Launcher presenter options
  - [x] 36.1 Add `--fast` with environment precedence and help text
    - Files: `scripts/demo.py`, `skeleton-core/tests/test_demo_launcher.py`
    - Add `--fast` to `parse_args` and a `fast: bool = False` parameter to `child_env`. When `fast` is true, set `BONEYARD_SIM_STEP_INTERVAL_S=0.5` and `BONEYARD_OVERWATCH_DURATION_S=5` only when each key is absent from the base environment; never overwrite a caller's value. Without `--fast`, leave both keys unchanged. Add help text that says without `--fast` the App 2 default Overwatch_Duration is 120 s per preset. Do not print any environment value.
    - Tests in `skeleton-core/tests/test_demo_launcher.py`: `child_env(base, "app1", None, fast=True)` sets both keys when absent; a base mapping with `BONEYARD_OVERWATCH_DURATION_S=30` keeps 30 and still sets the step interval; `fast=False` leaves both absent; `parse_args(["--app","app1","--fast"])` exposes `fast`; `--help` output contains `120 s`.
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_demo_launcher.py -q`
    - Verify: `.venv/bin/python scripts/demo.py --help | grep -q "120 s"`
    - _Requirements: 28.10, 28.11, 35.1_

  - [x] 36.2 Add `--open ask|yes|no` with tty-safe prompting
    - Files: `scripts/demo.py`, `skeleton-core/tests/test_demo_launcher.py`
    - Add `--open` with choices `ask`, `yes`, `no`, default `ask`. After the Dashboard answers HTTP 200, `yes` opens the printed URL with `webbrowser.open`, `no` opens nothing, and `ask` prints `Open the Dashboard in your browser? [Y/n] ` and reads one line only when `sys.stdin.isatty()` is true. Empty or `y`/`yes` input opens; any other answer does not; without a tty it opens nothing and reads nothing. The URL is always printed. Keep the prompt after the ready check so no test can block on it.
    - Tests: `ask` with a fake non-tty stdin returns without reading; `ask` with a fake tty and empty input calls the injected opener; `ask` with `n` does not; `yes` and `no` call or skip the opener; a test with `sys.stdin.isatty()` false never calls `input`.
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_demo_launcher.py -q`
    - _Requirements: 35.2, 35.3, 35.4, 35.5, 35.6_

  - [x] 36.3 Add `--doctor` preflight report
    - Files: `scripts/demo.py`, `skeleton-core/tests/test_demo_launcher.py`
    - Add `preflight(repo_root, app, port, environ)` returning a report with booleans for the `app1` and `app2` entry points, each required UI build file, each UI `node_modules` directory, whether the port is free, the selected app, the Broker_Mode, and the presence booleans `llm_provider_present`, `llm_model_present`, `llm_key_present`, `llm_base_url_present`. `--doctor` prints the report and exits 0 when every required item is present, 1 otherwise, and starts no server. Report only booleans for LLM values, never values.
    - Tests: a complete `tmp_path` tree with monkeypatched `importlib.metadata.entry_points` and a free port exits 0; a missing entry point, missing build, missing `node_modules`, or busy port exits 1 and names the item; the report never contains a dummy key value; the child is not started.
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_demo_launcher.py -q`
    - _Requirements: 36.7, 38.6_

- [x] 37. Launcher preflight and `--port auto`
  - [x] 37.1 Check entry points, UI builds, node_modules, and the port before starting
    - Files: `scripts/demo.py`, `skeleton-core/tests/test_demo_launcher.py`
    - Run `preflight()` in `main()` before building or starting the child. Missing entry points, UI build files, or `node_modules` directories without `--build` exit 1 naming the item and its fix command (`npm --prefix <dir> ci` for `node_modules`, `npm --prefix <dir> run build` for a build, the editable install for an entry point). With `--build`, run `npm ci` for any UI folder whose `node_modules` is missing before the matching `npm run build`. A fixed port already bound on 127.0.0.1 exits 1 naming the port and `--port auto`. Never print an environment value.
    - Tests: each missing item exits 1 with its fix command and starts no child; `--build` invokes `npm ci` before `npm run build` (stub `subprocess.run`); a busy fixed port exits 1 and mentions `--port auto`; output contains no dummy key.
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_demo_launcher.py -q`
    - _Requirements: 36.1, 36.2, 36.3, 36.4, 36.6_

  - [x] 37.2 Add `--port auto`
    - Files: `scripts/demo.py`, `skeleton-core/tests/test_demo_launcher.py`
    - Accept `--port auto` as a string choice alongside the existing integer port, resolve it to a free port on 127.0.0.1 before starting the child, and use that port for the child command and the printed URL. `--doctor` with `--port auto` reports the chosen port and that it is free.
    - Tests: `parse_args(["--app","app1","--port","auto"])` yields `auto`; the resolver returns a bindable port; `child_env` and the child command use the resolved port; `--doctor --port auto` exits 0 in a complete `tmp_path` tree.
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_demo_launcher.py -q`
    - _Requirements: 36.5_

- [x] 38. LLM provider configuration and rehearsal
  - [x] 38.1 Add the `openai-compatible` provider and `BONEYARD_LLM_BASE_URL`
    - Files: `skeleton-core/core_engine/settings.py`, `skeleton-core/core_engine/llm.py`, `skeleton-core/tests/test_llm_provider_config.py` (new)
    - Add `LlmProvider.OPENAI_COMPATIBLE = "openai-compatible"`, the `llm_base_url` raw field and `LLM_BASE_URL: str | None`. Validate it as an HTTP or HTTPS URL with a host and no embedded credentials, with an error naming `BONEYARD_LLM_BASE_URL` and never echoing the value. Extend `llm_setting_errors` so `openai-compatible` names each missing `BONEYARD_LLM_BASE_URL`, `BONEYARD_LLM_MODEL`, and `BONEYARD_LLM_API_KEY`. Map the provider to `("langchain_openai", "langchain-openai", "ChatOpenAI")` and pass `base_url=settings.LLM_BASE_URL` in `build_chat_model`. Keep the `SecretStr` key, the `timeout=15`, `max_retries=0`, and constructor-error handling that reports only the exception type.
    - Tests: a stub `langchain_openai` module records `base_url`, the model name, `max_retries=0`, `timeout=15`, and a `SecretStr` key; missing base URL, model, key, and package each produce an error naming the setting or package; malformed base URL (non-HTTP, embedded credentials) is rejected without echoing the value; the key string appears in no captured log, `EngineStatusPayload.model_dump_json()`, or error; `openai-compatible` with no key stays unconfigured (26.6) and uses no network.
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_llm_provider_config.py -q`
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_settings_broker_mode.py skeleton-core/tests/test_llm_demo_path.py skeleton-core/tests/test_ws_protocol.py -q`
    - _Requirements: 30.5, 38.1, 38.2, 38.3, 38.4, 38.5, 38.6, 38.7_

  - [x] 38.2 Add `scripts/rehearse_llm.py`
    - Files: `scripts/rehearse_llm.py`, `skeleton-core/tests/test_rehearse_llm.py` (new)
    - Write a standard-library script that calls `BoneyardSettings.load()` and `core_engine.llm.build_chat_model`, sends one minimal prompt, prints a success line with elapsed seconds or a clean error, prints no key or base URL credentials, and exits 0 on success and 1 on any failure. Add no secret-printing flag. Keep the script out of pytest collection (it is not a `test_` module) and out of `scripts/run_app_suites.py`.
    - Tests in `skeleton-core/tests/test_rehearse_llm.py`: run the script through `subprocess` with a stub provider injected through a temporary `PYTHONPATH` module, assert exit 0 and a latency line on success, exit 1 and a message naming the missing setting on failure, and assert the dummy key value never appears in stdout or stderr.
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_rehearse_llm.py -q`
    - Verify: `.venv/bin/python scripts/rehearse_llm.py --help`
    - _Requirements: 38.8, 38.9_

- [x] 39. Start here card and Recommended badge
  - [x] 39.1 Render the Start here card and Recommended badge in `by-judge-bar`
    - Files: `skeleton-core/ui_components/web/src/by-judge-bar.ts`, `skeleton-core/ui_components/web/test/by-judge-bar-start-here.test.ts` (new)
    - Add a `Recommended` badge to the first entry of the Demo Scenarios area and a Start here card above the catalogue while `scenarioStatus.status` is `IDLE` and the component has not observed a run in this session. The card uses the first catalogue entry's title and description and a launch button that sends `sim.run_scenario` with that entry's id. Hide the card on the first transition out of `IDLE` and keep it hidden for the component instance, including across a reconnect. Disable both controls while disconnected. Keep no app-specific ids or labels; an empty catalogue renders neither the card nor the badge.
    - Vitest: first entry has the badge and the card launches the first id; the card is hidden after a `RUNNING` status and stays hidden after returning to `IDLE`; empty catalogue renders neither; disconnected disables both.
    - Verify: `npm --prefix skeleton-core/ui_components/web test`
    - Verify: `npm --prefix skeleton-core/ui_components/web run build`
    - _Requirements: 37.1, 37.2, 37.3, 37.4, 37.5_

- [x] 40. Demo static asset freshness
  - [x] 40.1 Serve `Cache-Control: no-store` for HTML, JS, and CSS
    - Files: `skeleton-core/ui_components/server.py`, `skeleton-core/tests/test_dashboard_server.py`
    - Add a middleware or `StaticFiles` wrapper that sets `Cache-Control: no-store` on responses for `/`, `/index.html`, any `.js` path, and any `.css` path, including `/app/panels.js` and `/app/theme.css`. Leave all other assets on the Starlette default.
    - Tests in `skeleton-core/tests/test_dashboard_server.py`: `GET /`, `/boneyard-ui.js`, `/app/panels.js`, and `/app/theme.css` return `Cache-Control: no-store`; a non-HTML/JS/CSS static fixture keeps the default header behaviour.
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_dashboard_server.py -q`
    - _Requirements: 40.1, 40.2_

- [x] 41. Playwright browser smoke tests
  - [x] 41.1 Add Playwright config and one e2e spec per app
    - Files: `skeleton-core/ui_components/web/package.json`, `skeleton-core/ui_components/web/playwright.config.ts` (new), `skeleton-core/ui_components/web/e2e/app1.spec.ts` (new), `skeleton-core/ui_components/web/e2e/app2.spec.ts` (new)
    - Add `@playwright/test` as a dev dependency, a `playwright.config.ts` with a `webServer`/global setup that starts the real Core_Engine on a free loopback port with the embedded broker, a 0.5 s step interval, and (App 2) a 5 s Overwatch_Duration, and an `e2e` script (`playwright test`). Keep `npm test` as Vitest only. Each spec loads `/`, asserts the Simulation banner and the app's panels, checks the Start here card and Recommended badge, launches the first preset, waits for the `COMPLETED` chip, and asserts key evidence (App 1: `B2_C2` locked, `handoff_manifest` approved in the trace, green LED; App 2: TFR polygon, `handoff_overwatch_station` approved, `COMPLETED`). Configure `screenshot: "only-on-failure"` and an output folder under `test-results/`.
    - Verify: `npm --prefix skeleton-core/ui_components/web ci`
    - Verify: `npx --prefix skeleton-core/ui_components/web playwright install chromium`
    - Verify: `npm --prefix skeleton-core/ui_components/web run e2e -- --project=chromium`
    - _Requirements: 39.1, 39.2, 39.3_

- [x] 42. Launcher-level end-to-end tests
  - [x] 42.1 Add launcher process e2e tests marked `scenario_slow`
    - Files: `skeleton-core/tests/test_launcher_e2e.py` (new)
    - Start `scripts/demo.py` as a child process with `--app`, `--port <free>`, `--open=no`, and (per test) `--fast`, read the printed Dashboard URL, connect to `/ws` with `websockets`, send `sim.run_scenario` for the first catalogue entry, wait up to 90 s for `scenario_status COMPLETED`, then send SIGINT and assert the launcher exits 0 and leaves no child. Cover `--fast` setting both variables in the child, an explicit `BONEYARD_OVERWATCH_DURATION_S` overriding `--fast`, and `BONEYARD_LLM_API_KEY=dummy` passing through without appearing in captured stdout or stderr. Mark the module `pytestmark = pytest.mark.scenario_slow`.
    - Verify: `.venv/bin/python -m pytest skeleton-core/tests/test_launcher_e2e.py -q -m scenario_slow`
    - _Requirements: 39.4, 39.5, 39.6_

- [x] 43. Demo runbook updates
  - [x] 43.1 Document presenter options, LLM configuration, and the end-to-end flow
    - File: `README.md` only
    - Add or extend sections for: `--fast` with precedence and expected durations with and without it, including the note that App 2 uses 120 s of overwatch per preset without `--fast`; `--open ask|yes|no` with a recommendation (`yes` for a presentation, `no` for headless or test use, `ask` only on a tty); `--doctor` and `--port auto`; the two-terminal presentation (App 1 on 8000, App 2 on 8001); the `openai-compatible` provider with `BONEYARD_LLM_BASE_URL`, `BONEYARD_LLM_MODEL`, and `BONEYARD_LLM_API_KEY`, an Azure or custom endpoint note, `scripts/rehearse_llm.py`, and the scripted-fallback recommendation as the main path; and an "End-to-end flow" section that narrates the launcher, preflight, Core_Engine startup, Embedded_Broker, static mounts and `/ws`, `hello`/`snapshot`, Start here, runner steps, Foreman trigger and gate/publish path, simulated device response, World_State_Graph update, Dashboard delta, and `COMPLETED`.
    - Verify: `grep -c -- "--fast" README.md`
    - Verify: `grep -c -- "--open" README.md`
    - Verify: `grep -c -- "--doctor" README.md`
    - Verify: `grep -c -- "--port auto" README.md`
    - Verify: `grep -c "openai-compatible" README.md`
    - Verify: `grep -c "End-to-end flow" README.md`
    - Verify: `grep -c "8001" README.md`
    - _Requirements: 31.8, 31.9, 31.10, 31.11, 35.1, 36.7, 38.7, 39.4_

- [-] 44. Final checkpoint - Presenter flow and demo verification
  - Run `.venv/bin/python -m pytest skeleton-core/tests -q -m "not scenario_slow"`, `.venv/bin/python -m pytest app1-yard-dispatcher/tests -q -m "not scenario_slow"`, `.venv/bin/python -m pytest app2-drone-dfr-utm/tests -q -m "not scenario_slow"`, `.venv/bin/python -m pytest skeleton-core/tests/test_launcher_e2e.py -q -m scenario_slow`, `npm --prefix skeleton-core/ui_components/web test`, `npm --prefix skeleton-core/ui_components/web run build`, `npm --prefix skeleton-core/ui_components/web run e2e -- --project=chromium`, and `.venv/bin/python scripts/run_app_suites.py --trigger save`; confirm `test_boundary_live.py` and both app `test_boundary.py` report no violations and that the hook run excludes `scenario_slow` and Playwright.
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP. Requirement 21 asks for most of these tests, so skipping them leaves those acceptance criteria unverified.
- Each task references requirement clauses for traceability; property sub-tasks reference the design's Correctness Property numbers (1–75, each implemented once).
- Checkpoints run the test suites and the Boundary_Check (through `test_boundary_live.py` in core and `test_boundary.py` in each app).
- The One-Click Demo Scenarios feature is in tasks 13 (core runner, protocol, by-judge-bar, runner properties, Vitest), 19 (App 1 presets), and 22 (App 2 presets).
- The D18 additions are spread by phase: Phase A holds the `HALT` gate path and `HALT_LATCHED` rule (6.2), the publisher latch check (6.5), the Rejection_Streak ledger and CycleRunner trigger rules (7.2, 7.4), LLM limits and the fallback switch (7.5, 7.6), the rate limiter and server stages (10.3), Operator-control view models and components (10.2, 10.10), Incident_Retry/Cancel, E-Stop and Release, and the RecoveryCoordinator (11.5–11.8), and device `HALT` (9.1, 14.2, 14.3, 15.3). Phase B holds the Manifest_Route_Command lifecycle, `CMD_REJECTED`/`HALTED` releases, the cancel effect, and `YardScriptedFallbackPolicy` (18.1–18.4). Phase C holds the `CMD_REJECTED` rollback, latch-aware handoff, cancel effects, and `DfrScriptedFallbackPolicy` (21.1–21.5).
- Sub-tasks 7.5–7.10 and 11.5–11.19 were renumbered when the D18 implementation sub-tasks were inserted ahead of the existing tests; task content is unchanged apart from the D18 extensions.
- Design Open Items 2 (`CMD_REJECTED` after an approved `ROUTE`) and 3 (`HALT` semantics) are resolved by D18 and implemented in the tasks above.
- Design Open Items 1, 4–20 are not resolved by these tasks; tasks follow the design's proposed resolutions. Item 1 (Restore_Unit after a Judge kill in SIM) is resolved by Requirement 34 and task 28.5. The D18 items are: 14 E-Stop in the shared hosted instance is accepted (no extra hosted limit); 15 a `HALT` to an `OFFLINE` Unit is not delivered under clean sessions, and the Halt_Latch blocks later commands; 16 the pre-send token check uses the conservative prompt upper bound and `LLM_MAX_OUTPUT_TOKENS` (task 7.5); 17 the control rate limit counts every non-E_Stop message, including rejected ones (task 10.3); 18 a blocker that arrives after Clear_Obstacle produces a gate rejection and a retry rather than a Recovery_Pending (task 11.7); 19 Requirement 26.14 is referenced by number despite its position in requirements.md; 20 Incident_Retry may show `IN_PROGRESS` briefly before `WAITING_FOR_UNIT` when the Holding_Unit is latched.
- Phase D decisions (requirements D21): the Embedded_Broker is the core's promoted in-memory broker, SIM only, with a `.../cmd` ACL (tasks 26.1–26.5); a failed wayside `COMPLETE` is retried and the Incident is never rolled back (task 29); a Judge reset uses per-Unit sequence floors plus an ingress drain (task 28); a killed simulated Unit returns through `sim.reconnect_unit` and then Restore_Unit (task 28.5); the overwatch ticker's 250 ms commits are accepted; App 1 has no ticker. Design Open Items 21–23 record the install-tooling constraint, the reset residue with an external Broker, and the long-outage wayside case.
- Deferred work (lean scope, D19): tasks 14.3–14.12 (ESP32 firmware wiring, wayside firmware, host drivers, Unity tests, conformance suite and its properties) and 15.1–15.10 (MAVLink_Bridge). They are kept for a later release, stay in their original graph waves, are marked optional (`[ ]*`) so a "run all required tasks" pass never picks them up, and must be skipped by any scheduler running the lean release. Their waves still list the DEFERRED task ids because the graph follows document order; a scheduler must treat every optional task as skippable.
- Phase E conventions (Requirements 35–40): the launcher stays standard-library only and never prints an environment value; `--fast` never overrides an explicit environment value; `--open` never blocks a non-tty run; `--doctor` starts no server; the `openai-compatible` provider keeps the API key as `SecretStr`, never logs it, and reports a missing setting or package by name; Playwright runs only through `npm --prefix skeleton-core/ui_components/web run e2e` and is not part of `npm test`; launcher end-to-end tests carry `scenario_slow` so the save hook excludes them. New tasks are ordered and small, name their files, and give exact verification commands. Optional property tests 26.3, 28.4 and 29.3 remain optional and are not promoted by Phase E (D12).
- Prioritized optional property tests for a later pass, highest value first (each needs no hardware and guards a safety-relevant path):
  1. 6.14, Property 18: nothing reaches a cmd topic without a matching approval
  2. 6.16, Property 60: HALT is always approved and never consults the domain hook
  3. 11.14, Property 61: a latched Unit receives no command other than HALT
  4. 6.6, Property 14: core rules match the reference predicate and order
  5. 4.7, Property 4: reducer matches the reference fold
  6. 7.8, Property 11: Rejection_Streak escalates at three
  7. 13.9, Property 54: runner follows the scenario state machine
  8. 5.2, Property 7: Path_Planner returns the lexicographically first shortest Route


## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "1.3", "1.4", "2.1", "3.1"] },
    { "id": 2, "tasks": ["1.5", "1.6", "2.2", "3.2", "4.1"] },
    { "id": 3, "tasks": ["2.3", "3.3", "4.2", "4.3", "5.1"] },
    { "id": 4, "tasks": ["2.4", "4.4", "4.5", "6.1"] },
    { "id": 5, "tasks": ["4.6", "4.7", "4.8", "4.9", "5.2", "5.3", "6.2"] },
    { "id": 6, "tasks": ["6.3", "6.4"] },
    { "id": 7, "tasks": ["6.5", "6.6", "6.7", "6.8", "6.9", "6.10", "6.11", "6.12", "6.13", "6.16", "7.1", "7.2"] },
    { "id": 8, "tasks": ["6.14", "6.15", "7.3"] },
    { "id": 9, "tasks": ["7.4"] },
    { "id": 10, "tasks": ["7.5"] },
    { "id": 11, "tasks": ["7.6"] },
    { "id": 12, "tasks": ["7.7", "7.8", "7.9", "7.10", "7.11", "7.12"] },
    { "id": 13, "tasks": ["8"] },
    { "id": 14, "tasks": ["9.1", "10.1", "10.2", "10.4"] },
    { "id": 15, "tasks": ["9.2", "10.3", "10.5", "10.6", "10.7", "10.8"] },
    { "id": 16, "tasks": ["9.3", "9.4", "9.5", "10.9", "10.10"] },
    { "id": 17, "tasks": ["10.11", "11.1", "11.2"] },
    { "id": 18, "tasks": ["11.3", "11.4"] },
    { "id": 19, "tasks": ["11.5"] },
    { "id": 20, "tasks": ["11.6"] },
    { "id": 21, "tasks": ["11.7"] },
    { "id": 22, "tasks": ["11.8"] },
    { "id": 23, "tasks": ["11.9", "11.10", "11.11", "11.12", "11.13", "11.14", "11.15", "11.18", "11.19"] },
    { "id": 24, "tasks": ["11.16", "11.17"] },
    { "id": 25, "tasks": ["12"] },
    { "id": 26, "tasks": ["13.1", "14.1", "15.1", "16.1"] },
    { "id": 27, "tasks": ["13.2", "13.4", "13.5", "13.6", "14.2", "14.4", "15.2", "16.2"] },
    { "id": 28, "tasks": ["13.3", "14.3", "14.5", "15.3", "16.3"] },
    { "id": 29, "tasks": ["13.7", "13.8", "13.9", "13.10", "13.11", "13.12", "13.13", "13.14", "13.15", "14.6", "14.7"] },
    { "id": 30, "tasks": ["15.4", "15.5", "15.6", "15.7", "15.9", "15.10"] },
    { "id": 31, "tasks": ["14.8", "14.9", "14.10", "14.11", "14.12", "15.8"] },
    { "id": 32, "tasks": ["17"] },
    { "id": 33, "tasks": ["18.1"] },
    { "id": 34, "tasks": ["18.2", "18.3", "18.4", "18.5"] },
    { "id": 35, "tasks": ["18.6"] },
    { "id": 36, "tasks": ["18.7", "18.8", "18.9", "18.10", "18.11", "18.12", "18.13", "18.14", "18.15", "18.16", "19.1"] },
    { "id": 37, "tasks": ["19.2", "19.3", "19.4"] },
    { "id": 38, "tasks": ["20"] },
    { "id": 39, "tasks": ["21.1"] },
    { "id": 40, "tasks": ["21.2", "21.3", "21.4", "21.5", "21.6"] },
    { "id": 41, "tasks": ["21.7"] },
    { "id": 42, "tasks": ["21.8", "21.9", "21.10", "21.11", "21.12", "21.13", "21.14", "21.15", "21.16", "21.17", "21.18", "21.19", "21.20", "22.1"] },
    { "id": 43, "tasks": ["22.2", "22.3", "22.4"] },
    { "id": 44, "tasks": ["23"] },
    { "id": 45, "tasks": ["24", "25.1"] },
    { "id": 46, "tasks": ["25.2", "26.1"] },
    { "id": 47, "tasks": ["26.2", "26.3", "26.4"] },
    { "id": 48, "tasks": ["26.5"] },
    { "id": 49, "tasks": ["27"] },
    { "id": 50, "tasks": ["28.1", "29.1", "30.1"] },
    { "id": 51, "tasks": ["28.2", "29.2", "30.2"] },
    { "id": 52, "tasks": ["28.3", "29.3"] },
    { "id": 53, "tasks": ["28.4", "28.5"] },
    { "id": 54, "tasks": ["28.6"] },
    { "id": 55, "tasks": ["31"] },
    { "id": 56, "tasks": ["32.1", "33.1"] },
    { "id": 57, "tasks": ["32.2", "33.2", "33.3"] },
    { "id": 58, "tasks": ["34.1"] },
    { "id": 59, "tasks": ["35"] },
    { "id": 60, "tasks": ["36.1", "38.1", "39.1"] },
    { "id": 61, "tasks": ["36.2", "38.2", "40.1"] },
    { "id": 62, "tasks": ["36.3", "41.1"] },
    { "id": 63, "tasks": ["37.1"] },
    { "id": 64, "tasks": ["37.2"] },
    { "id": 65, "tasks": ["42.1"] },
    { "id": 66, "tasks": ["43.1"] },
    { "id": 67, "tasks": ["44"] }
  ]
}
```
