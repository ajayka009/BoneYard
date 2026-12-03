# Design Document: BONE-YARD Skeleton

## Overview

BONE-YARD is a reusable edge Physical AI and safety-interlock skeleton. One shared foundation (`/skeleton-core`) hosts two applications that run one at a time on the same 4x4 grid testbed, the same two ESP32 Units, and the same ESP32 Wayside_Node, with no reflash:

- **App 1, Yard_Dispatcher** (`/app1-yard-dispatcher`): priority Manifests to Dock D2, PTC-style block reservation, custody failover between Loco-01 and Loco-02.
- **App 2, Drone_DFR_UTM** (`/app2-drone-dfr-utm`): DFR sorties to Sector D2 at FL150/FL300, TFRs, bingo-fuel RTH, overwatch-station relief and failover between DFR-Scout-01 and DFR-Relief-02.

The design keeps three tiers separate:

| Tier | Latency | Component | Authority |
|---|---|---|---|
| 1. Deliberative | 1–3 s (15 s hard timeout) | `BaseForemanAgent` (LangGraph ReAct) | Proposes Tool_Calls only |
| 2. Deterministic interlock | < 5 ms per validation | `BasePolicyGate` subclass + `CommandPublisher` | Sole path to every `.../cmd` topic |
| 3. Reflex | ≤ 50 ms stop | Unit_Firmware (ToF reflex), MAVLink_Bridge hold | Stops a Unit with no network or LLM |

This is a demonstration testbed. App 2 is not certified avionics, holds no airspace authorization, and connects to no CAD/911 or FAA UTM/LAANC system. FL150/FL300 are testbed labels in feet AGL (D11). The MAVLink_Bridge is for PX4 SITL and lab use only.

### Design goals

1. **No ungated command.** Every `cmd` publish passes through one `validate_action` template method and one `CommandPublisher`, both owned by Skeleton_Core. The apps cannot reach the MQTT client (enforced by AST Boundary_Check, Mosquitto ACLs, and a runtime `__init_subclass__` guard).
2. **Apps only add.** Apps register tools, domain gate rules, world-state extensions, triggers, themes, and panels through one `AppPlugin` interface. They cannot weaken the core rules (D7) or edit Skeleton_Core files.
3. **One contract for three device kinds.** ESP32 firmware, the Virtual_Hardware_Simulator, and the MAVLink_Bridge speak the same versioned JSON Schemas, and one conformance suite checks all three.
4. **Testable without hardware or an LLM.** The full stack, including LangGraph, runs in tests with a scripted chat model, an in-memory broker, and a fake clock (Requirement 21.8).
5. **One-click demos that never decide.** The Demo_Scenario_Runner (Requirements 22, 23) only injects triggers and faults through the same control handlers the Judge_Control_Bar uses. Every dispatch decision stays with the Foreman_Agent, the Policy_Gate, and the Command_Publisher (D17).
6. **The Operator's stop always wins.** `HALT` is approved by core rules alone, is exempt from rate limiting, and sets a Halt_Latch that blocks every other command to that Unit until an Operator releases it (D18 B, Requirement 25). Stuck Incidents are resolved by Operator retry or cancel, never by a manual "complete" (D18 A, Requirement 24).
7. **Bounded LLM use with a deterministic fallback.** Per-cycle token cap, cycle rate limit, and run token budget are enforced before each LLM request. In `SIM` mode an exhausted budget or missing LLM switches to the app's Scripted_Fallback_Policy, whose Tool_Calls still pass the gate (D18 F, Requirement 26).

### Technology choices

Requirements leave these open. Each choice below is fixed for the first release.

| Concern | Choice | Rationale |
|---|---|---|
| Language/runtime | Python 3.12 or later (`requires-python = ">=3.12"`); the workspace `.venv` runs Python 3.14 (D20 (o)), `asyncio` | LangGraph and pymavlink support it; one event loop runs the World_State_Graph actor, MQTT, WebSocket, and timers. |
| Package/workspace manager | `uv` workspace with three members (`skeleton-core`, `app1-yard-dispatcher`, `app2-drone-dfr-utm`); a plain venv with `pip install -e` of the three members is the documented alternative (Requirement 31.1) | Hyphenated folders cannot be Python packages; each folder is a workspace member that exposes underscore-named packages. One lockfile. Entry points (`boneyard.apps`, `boneyard-core`) must come from a real install, never hand-written metadata (31.6). |
| Agent framework | `langgraph` `StateGraph` (custom graph, not `create_react_agent`) with `langchain-core` chat-model interface | The prebuilt ReAct agent routes tool calls straight to a ToolNode. BONE-YARD needs a mandatory gate node between the LLM and every tool, so the graph is built explicitly ([LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)). |
| LLM provider | Configurable (`BONEYARD_LLM_PROVIDER` = `anthropic`, `openai`, or `bedrock`), any `BaseChatModel` that supports `bind_tools` | Provider is not a safety concern; the gate is. Tests use `ScriptedChatModel`. The demo's primary provider is Anthropic through the optional extra `llm-anthropic` (Requirement 30); the other two stay supported but undocumented for demos. |
| MQTT client (Python) | `aiomqtt` 2.x (paho-mqtt backed), pinned to one major version, wrapped by `MqttTransport` | Async iterator API, Last Will, keepalive, QoS 1. aiomqtt 3 moved to a pure-asyncio sans-io core ([aiomqtt](https://github.com/empicano/aiomqtt)); the 2.x line exposes the paho socket, which the simulator needs to drop a connection without DISCONNECT (Requirement 12.6). The adapter keeps an upgrade local. In SIM, `BONEYARD_BROKER_MODE=embedded` replaces the network client with the in-process `EmbeddedBroker` (Requirement 27). |
| Broker | Eclipse Mosquitto 2.x | `allow_anonymous false`, `password_file`, `acl_file`, per-listener settings, no bridge stanza in hosted mode. |
| Schema validation | JSON Schema draft 2020-12 files + `jsonschema` (validation) + Pydantic v2 (typed messages) | JSON files are the language-neutral contract shared with firmware test vectors; Pydantic gives typed Python objects. |
| Dashboard server | FastAPI (Starlette) WebSocket + `uvicorn` | Native async WebSocket in the same event loop as the World_State_Graph. |
| Dashboard front end | TypeScript + Lit web components, built with Vite | Small runtime; apps ship their own custom elements (panels) without editing core files (Requirement 13.5). All formatting is computed server-side in Python view models, so it is testable with `hypothesis`. |
| ESP32 firmware | PlatformIO, `espressif32` platform, Arduino framework, ESP-IDF `esp-mqtt` client, ArduinoJson 7, Pololu `VL53L0X` | PubSubClient only publishes QoS 0 ([PubSubClient README](https://github.com/ThingX-Smart/pubsubclient)), but Requirement 7.4 needs QoS 1 events held until reconnect. `esp-mqtt` supports QoS 0–2, Last Will, keepalive, and an outbox that retransmits unacknowledged QoS 1 messages ([ESP-MQTT guide](https://docs.espressif.com/projects/esp-mqtt/en/latest/)). |
| Firmware host tests | PlatformIO `native` environment + Unity; logic in a hardware-free C++17 library | Lets the reflex, command validation, and wayside state machines run on a laptop and in the conformance suite. |
| MAVLink bridge | `pymavlink` | Direct access to MISSION_COUNT / MISSION_REQUEST_INT / MISSION_ITEM_INT / MISSION_ACK upload ([mission protocol](https://ardupilot.org/dev/docs/mavlink-mission-upload-download.html)) and `MAV_CMD_DO_SET_MODE`. |
| Tests | `pytest`, `pytest-asyncio`, `hypothesis` (property and stateful tests), Vitest + Playwright for the browser, Unity for firmware | Requirement 21. |

### Research findings that shape the design

- **LangGraph**: a graph is state + nodes + conditional edges; `tools_condition` routes to a tool node when the last AI message has tool calls ([langgraph.prebuilt](https://reference.langchain.com/python/langgraph.prebuilt/tool_node/tools_condition)). BONE-YARD replaces the plain tool node with `resolve → gate → execute` nodes and keeps the topology in a `final` builder so subclasses cannot remove the gate.
- **PX4 hold**: `MAV_CMD_DO_SET_MODE` takes base mode, custom main mode, and custom sub mode; PX4 Hold is main mode AUTO (4) with sub mode LOITER (3) ([PX4 forum](https://discuss.px4.io/t/mav-cmd-do-set-mode-all-possible-modes/8495), [PX4 Hold mode](https://docs.px4.io/main/ko/flight_modes_fw/hold)). The bridge sends `param1=1` (custom mode enabled), `param2=4`, `param3=3`.
- **MAVLink missions**: upload is MISSION_COUNT, then one MISSION_ITEM_INT per MISSION_REQUEST_INT, ending in MISSION_ACK; then COMMAND_LONG `MAV_CMD_MISSION_START`.
- **esp-mqtt**: QoS 1/2 messages are always enqueued and retried until acknowledged or until `CONFIG_MQTT_OUTBOX_EXPIRED_TIMEOUT_MS` expires. The Unit firmware relies on this for `FAULT_OBSTACLE` (Requirement 7.4). The Wayside firmware must check its own connected flag before publishing, because enqueueing would violate Requirement 8.6.
- **Hypothesis**: default is 100 examples; `print_blob=True` prints a `@reproduce_failure` token; stateful `RuleBasedStateMachine` supports invariants ([settings](https://hypothesis.readthedocs.io/en/latest/tutorial/settings.html), [replaying failures](https://hypothesis.readthedocs.io/en/latest/tutorial/replaying-failures.html)).
- **asyncio cancellation**: `Task.cancel()` only requests cancellation; `CancelledError` is raised in the task at its next suspension point, and the task may still be running when `cancel()` returns ([asyncio task cancellation](https://docs.python.org/3/library/asyncio-task.html#task-cancellation)). `task.cancel()` alone therefore cannot guarantee "zero actions after cancel" (Requirement 22.11). The runner adds a generation token that is checked under the control lock immediately before each action dispatch.
- **LLM token accounting**: LangChain chat models report provider token counts on the returned `AIMessage.usage_metadata` (`input_tokens`, `output_tokens`, `total_tokens`), and `bind`/model constructor `max_tokens` bounds the output ([LangChain token usage tracking](https://python.langchain.com/docs/how_to/chat_token_usage_tracking/)). Provider counts are only known after the reply, so the pre-send check of Requirement 26.4 needs an upper-bound estimate of the prompt (see CycleRunner).
- **MQTT session semantics**: with a clean session, a QoS 1 message published while the subscriber is disconnected is not stored for it. Every device connects with a clean session, so a `HALT` sent to an `OFFLINE` Unit is not delivered later; the Halt_Latch still blocks every later command (Open Item 15).

## Architecture

### Tier and process view

```mermaid
flowchart LR
  subgraph T1["Tier 1: Deliberative (Core_Engine process)"]
    LLM[(LLM provider)]
    FA[BaseForemanAgent<br/>LangGraph ReAct]
    SFP[Scripted_Fallback_Policy<br/>app-registered, SIM only]
    CR[CycleRunner<br/>TriggerQueue, token cap,<br/>rate limit, budget]
  end
  subgraph T2["Tier 2: Interlock (Core_Engine process)"]
    WSG[WorldStateGraph<br/>single-writer actor]
    PP[PathPlanner]
    PG[BasePolicyGate subclass<br/>PTC_Gate or UTM_Gate]
    CP[CommandPublisher]
    MC[MessageCodec]
    DS[Dashboard server<br/>FastAPI WebSocket]
    CS[ControlService<br/>Judge + Operator handlers,<br/>E-Stop fast path]
    RL[SessionRateLimiter<br/>E-Stop exempt]
    RC[RecoveryCoordinator<br/>auto RECOVER, Recovery_Pending]
    DSR[DemoScenarioRunner<br/>SIM only]
  end
  subgraph BR["Broker (Tier 2 transport)"]
    MQ[(Mosquitto)]
  end
  subgraph T3["Tier 3: Reflex (edge)"]
    U1[Unit_Firmware unit1]
    U2[Unit_Firmware unit2]
    WN[Wayside_Firmware D2]
    VP[Vertiport_Pad A1/A4 optional]
    MB[MAVLink_Bridge optional<br/>PX4 SITL]
    VHS[Virtual_Hardware_Simulator<br/>SIM mode only]
  end
  Browser[Dashboard browser] <-- WebSocket only --> DS
  FA <--> LLM
  FA -. fallback mode .-> SFP
  CR --> FA
  FA -- Tool_Call --> PP --> PG
  PG -- Validation_Result --> FA
  PG -- approved action --> CP --> MC --> MQ
  MQ --> MC --> WSG
  WSG -- triggers --> CR
  WSG -- snapshot --> FA
  WSG --> DS
  DS --> RL
  RL -- allow-listed controls --> CS
  CS -- HALT / RECOVER / sector COMPLETE system actions --> PG
  WSG -- changes --> RC
  RC -- RECOVER system action --> PG
  DSR -- ScenarioActionPort --> CS
  WSG -- changes --> DSR
  CS -- sim actions --> VHS
  CS -- Clear_Obstacle / Restore_Unit --> WSG
  MQ <--> U1 & U2 & WN & VP & MB & VHS
```

The browser never connects to the Broker (Requirement 11.9). The Core_Engine is the only client with publish rights on `.../cmd` topics (Mosquitto ACL), and inside the Core_Engine only `CommandPublisher` holds a publishing handle. The DemoScenarioRunner has no edge to the Foreman, the gate, the publisher, or the Broker. Its only outbound path is the `ScenarioActionPort`, which `ControlService` implements with the same handlers that serve the Judge_Control_Bar (Requirement 22.15). Operator E-Stop, Unit_Recover, and Incident_Cancel never publish directly: `ControlService` submits `HALT`, `RECOVER`, or sector `COMPLETE` as system actions to the same Policy_Gate and Command_Publisher (Requirements 6.7, 25.4).

### Repository structure

```text
/
├── README.md
├── LICENSE
├── pyproject.toml                      # uv workspace root (members below), shared tool config
├── uv.lock
├── scripts/
│   ├── run_app_suites.py               # Test_Hook runner (Requirement 21.9–21.12)
│   └── demo.py                         # Demo_Launcher (Requirement 28)
├── deploy/
│   ├── hosted/                         # Hosted_Judge_Deployment: Dockerfile, Caddyfile, entrypoint
│   └── hardware/                       # LAN deployment notes, credential generation script
├── .kiro/
│   ├── specs/bone-yard-skeleton/       # requirements.md, design.md, tasks.md
│   ├── steering/
│   │   ├── boneyard-architecture.md    # the six boundary rules (Requirement 20.1)
│   │   └── boneyard-testing.md         # test conventions (PBT tags, no-LLM rule)
│   └── hooks/
│       └── core-change-app-suites.json # Test_Hook (Requirement 21.9)
├── skeleton-core/                      # workspace member: distribution "boneyard-core"
│   ├── pyproject.toml
│   ├── contracts/                      # Python package `contracts`: Message_Codec + schemas
│   │   ├── codec.py
│   │   ├── messages.py                 # Pydantic typed messages
│   │   ├── schemas/                    # JSON Schema files, one per topic kind and version
│   │   │   ├── telemetry.v1.json
│   │   │   ├── event.v1.json
│   │   │   ├── unit-cmd.v1.json
│   │   │   ├── sector-alert.v1.json
│   │   │   └── sector-cmd.v1.json
│   │   └── vectors/                    # golden valid/invalid payloads shared with firmware tests
│   ├── core_engine/                    # Python package `core_engine`
│   │   ├── main.py                     # entry point: settings → plugin → wiring → run
│   │   ├── settings.py                 # BoneyardSettings (pydantic-settings), startup validation
│   │   ├── clock.py                    # Clock protocol, SystemClock
│   │   ├── grid.py                     # Node, EdgeId, adjacency (D1)
│   │   ├── world_state/                # WorldStateGraph actor, reducer, snapshot, extensions
│   │   ├── planning/path_planner.py
│   │   ├── gate/base_policy_gate.py    # BasePolicyGate, ValidationResult, reason codes
│   │   ├── actions/                    # ToolSpec, ToolCall, ProposedAction, ActionResolver
│   │   ├── agent/                      # BaseForemanAgent, graph builder, TriggerQueue, CycleRunner
│   │   │   ├── streak.py               # Rejection_Streak ledger (pure, Req 4.5)
│   │   │   ├── budget.py               # TokenBudget, CycleRateLimiter, prompt upper-bound estimator (Req 26)
│   │   │   └── fallback.py             # ScriptedFallbackPolicy protocol, AgentMode switch (Req 26.6–26.9)
│   │   ├── publishing/command_publisher.py
│   │   ├── mqtt/transport.py           # MqttTransport protocol + aiomqtt adapter
│   │   ├── mqtt/embedded.py            # EmbeddedBroker for SIM (Requirement 27); testkit re-exports it
│   │   ├── recovery.py                 # RecoveryCoordinator: auto RECOVER, Recovery_Pending (Req 10.3, 10.9–10.17)
│   │   ├── operator/                   # Clear_Obstacle, Restore_Unit, Incident_Retry/Cancel, E-Stop, Release
│   │   │   ├── controls.py             # ControlService: one handler per Judge/Operator control,
│   │   │   │                           #   control lock, E-Stop fast path, implements ScenarioActionPort (Req 22.15)
│   │   │   ├── incidents.py            # incident.retry / incident.cancel (Req 24)
│   │   │   └── estop.py                # unit.halt, fleet.halt_all, unit.recover, unit.release, fleet.release_all (Req 25)
│   │   ├── scenarios/                  # Demo_Scenario_Runner (Requirement 22), SIM only
│   │   │   ├── spec.py                 # DemoScenarioSpec, ScenarioStep, ScenarioStatus (frozen)
│   │   │   ├── actions.py              # ScenarioAction union (Reset, TriggerAlert, PlaceObstacle, ...)
│   │   │   ├── port.py                 # ScenarioActionPort protocol, ControlResult
│   │   │   ├── predicates.py           # scenario_incident(), unit/incident predicate helpers
│   │   │   ├── validation.py           # catalogue checks at startup (22.2)
│   │   │   └── runner.py               # DemoScenarioRunner
│   │   ├── plugin.py                   # AppPlugin protocol, loader for BONEYARD_APP
│   │   ├── pads.py                     # Vertiport_Pad state derivation (Requirement 8.9)
│   │   └── boundary/check.py           # AST Boundary_Check (Requirement 20)
│   ├── ui_components/                  # Python package `ui_components` + web sources
│   │   ├── protocol.py                 # WebSocket message models: allow-listed controls (incl.
│   │   │                               #   sim.run_scenario, sim.cancel_scenario), hello, snapshot,
│   │   │                               #   scenario_status, control_result
│   │   ├── server.py                   # FastAPI app, /ws endpoint, per-Run_Mode allow-list dispatch
│   │   │                               #   to ControlService, static mounts
│   │   ├── ratelimit.py                # SessionRateLimiter (sliding 1 s window, E-Stop exempt, Req 26.12)
│   │   ├── viewmodels.py               # map, trace, badges, MM:SS, BINGO flags
│   │   └── web/                        # TypeScript + Lit, Vite library build
│   │       ├── src/by-grid-map.ts
│   │       ├── src/by-trace-pane.ts
│   │       ├── src/by-judge-bar.ts     # Judge_Control_Bar incl. Demo Scenarios area (13.10–13.12)
│   │       ├── src/by-banner.ts        # Simulation, disconnected, and "Scripted fallback active" banners
│   │       ├── src/by-estop-bar.ts     # E-Stop, per-Unit halt, HALT LATCHED badges, Release (Req 25)
│   │       ├── src/by-incident-controls.ts  # Incident_Retry / Incident_Cancel (Req 24.10)
│   │       ├── src/by-recovery-pending.ts   # Recovery_Pending badge and RECOVERY_TIMEOUT options (Req 10.10–10.17)
│   │       └── test/                   # Vitest (happy-dom), incl. by-judge-bar.test.ts (21.16),
│   │                                   #   by-operator-controls.test.ts (21.25)
│   ├── edge_nodes/
│   │   ├── firmware/                   # PlatformIO project
│   │   │   ├── platformio.ini          # envs: unit_esp32, wayside_esp32, native
│   │   │   ├── lib/contract/           # C++ payload validation (ArduinoJson) + vector tests
│   │   │   ├── lib/unit_core/          # hardware-free Unit state machine, reflex, route follower
│   │   │   ├── lib/wayside_core/       # hardware-free trigger/pad state machine
│   │   │   ├── src/unit/main.cpp       # ESP32 HAL wiring for Unit_Firmware
│   │   │   ├── src/wayside/main.cpp    # ESP32 HAL wiring for Wayside_Firmware
│   │   │   ├── src/host/               # host driver executables (JSON lines over stdio)
│   │   │   └── test/                   # Unity tests (native env)
│   │   ├── virtual_hardware/           # Python package `virtual_hardware` (simulator)
│   │   ├── mavlink_bridge/             # Python package `mavlink_bridge` (optional extra)
│   │   └── conformance/                # one pytest suite, three device adapters (Req 12.2)
│   ├── broker/
│   │   ├── mosquitto.sim.conf          # local SIM: 127.0.0.1 only
│   │   ├── mosquitto.hosted.conf       # hosted: 127.0.0.1 only, no bridge
│   │   ├── mosquitto.hardware.conf     # LAN: password_file + acl_file
│   │   └── acl.hardware                # per-device ACL template
│   ├── testkit/                        # Python package `boneyard_testkit` (test-only)
│   │   ├── strategies.py               # hypothesis generators (Requirement 21.1), scenario strategies
│   │   ├── reference_core.py           # independent core-rule reference predicate
│   │   ├── reference_runner.py         # independent Demo_Scenario_Runner reference model
│   │   ├── broker.py                   # InMemoryBroker = EmbeddedBroker with recording, no cmd ACL
│   │   ├── live.py                     # LiveServer for the live smoke tests (Requirement 29)
│   │   ├── scripted_llm.py             # ScriptedChatModel (script = f(trigger, snapshot))
│   │   ├── fake_clock.py               # FakeClock (now, sleep resolved by advance)
│   │   ├── fake_controls.py            # RecordingControlPort (fake ScenarioActionPort)
│   │   ├── runner_props.py             # shared runner property tests imported by both app suites
│   │   └── scenario.py                 # ScenarioHarness (SIM full stack); re-exports
│   │                                   #   InMemoryBroker and ScriptedChatModel
│   └── tests/                          # core unit + property tests
├── app1-yard-dispatcher/               # workspace member: package `yard_dispatcher`
│   ├── pyproject.toml
│   ├── yard_dispatcher/
│   │   ├── plugin.py                   # YardDispatcherPlugin(AppPlugin)
│   │   ├── gate.py                     # PTCBlockSignalingGate
│   │   ├── foreman.py                  # YardForemanAgent
│   │   ├── tools.py                    # assign_manifest, handoff_manifest, complete_dock_delivery
│   │   ├── state.py                    # Manifests, Reserved_Edges extension
│   │   ├── scenarios.py                # demo presets: d2_obstacle_failover, lwt_power_loss (Req 23)
│   │   ├── fallback.py                 # YardScriptedFallbackPolicy (Req 26.6, 26.14)
│   │   └── viewmodels.py               # block states, SLA tracker
│   ├── ui/                             # theme.css + Lit panels (Yard Control Tower)
│   └── tests/                          # unit, PBT, reference_ptc.py, scenarios/ (reference +
│                                       #   preset end-to-end), test_scenario_runner.py, test_boundary.py
└── app2-drone-dfr-utm/                 # workspace member: package `drone_dfr_utm`
    ├── pyproject.toml
    ├── drone_dfr_utm/
    │   ├── plugin.py                   # DroneDfrUtmPlugin(AppPlugin)
    │   ├── gate.py                     # UTMAirspacePolicyGate
    │   ├── foreman.py                  # DfrForemanAgent
    │   ├── tools.py                    # launch_dfr_sortie, execute_bingo_fuel_rth,
    │   │                               #   declare_tfr_airspace, handoff_overwatch_station
    │   ├── state.py                    # Flight_Plans, TFRs, Overwatch_Stations extension
    │   ├── overwatch.py                # accumulation ticker, completion
    │   ├── scenarios.py                # demo presets: d2_daa_failover, lwt_c2_failover,
    │   │                               #   bingo_fuel_relief (Req 23)
    │   ├── fallback.py                 # DfrScriptedFallbackPolicy (Req 26.6, 26.14)
    │   └── viewmodels.py               # FL badges, TFR polygons, Bingo gauges, stopwatches
    ├── ui/                             # theme.css + Lit panels (Tactical Aviation UTM console)
    └── tests/                          # unit, PBT, reference_utm.py, scenarios/ (reference, failover,
                                        #   preset end-to-end), test_scenario_runner.py, test_boundary.py
```

Test locations:

| Suite | Path | Runner | Run by Test_Hook |
|---|---|---|---|
| Core unit + PBT | `skeleton-core/tests/` | `pytest` | No (CI runs it) |
| Conformance (sim, firmware host driver, bridge with fake vehicle) | `skeleton-core/edge_nodes/conformance/` | `pytest` | No (CI runs it) |
| Firmware logic | `skeleton-core/edge_nodes/firmware/test/` | `pio test -e native` | No (CI runs it) |
| Dashboard web (incl. `by-judge-bar` scenario tests, 21.16, and Operator-control tests, 21.25) | `skeleton-core/ui_components/web/test/` | Vitest, Playwright | No |
| App 1 unit + PBT + scenarios + preset end-to-end + runner PBT + Boundary_Check | `app1-yard-dispatcher/tests/` | `pytest` | Yes |
| App 2 unit + PBT + scenarios + preset end-to-end + runner PBT + Boundary_Check | `app2-drone-dfr-utm/tests/` | `pytest` | Yes |

The App suites also contain the inherited-core property tests (Requirement 5.8) because they exercise each concrete gate, and the shared runner property tests from `boneyard_testkit.runner_props` (21.13, 21.14) because Requirement 21 places them in both app suites.

Test helper names used throughout this document: package `boneyard_testkit` (folder `skeleton-core/testkit/`); broker test double `boneyard_testkit.broker.InMemoryBroker`; scripted LLM `boneyard_testkit.scripted_llm.ScriptedChatModel`; full-stack harness `boneyard_testkit.scenario.ScenarioHarness`, which re-exports the other two so tests import all three from `boneyard_testkit.scenario`. `InMemoryBroker` is not part of `core_engine`; production code only knows the `MqttTransport` protocol. Boundary_Check self-test fixtures are stored as string literals or `.pyfixture` files, never as `.py` files, because Requirement 20.5 scans every Python module under `/skeleton-core`.

Python package boundaries used by Boundary_Check:

| Folder | Packages |
|---|---|
| `/skeleton-core` | `contracts`, `core_engine`, `ui_components`, `virtual_hardware`, `mavlink_bridge`, `boneyard_testkit` |
| `/app1-yard-dispatcher` | `yard_dispatcher` |
| `/app2-drone-dfr-utm` | `drone_dfr_utm` |

### Deployment modes and safety boundaries

```mermaid
flowchart TB
  subgraph Hosted["Hosted_Judge_Deployment (BONEYARD_HOSTED=true, Run_Mode SIM only)"]
    Caddy[Caddy TLS reverse proxy<br/>HTTPS / WSS :443 only]
    subgraph Container["single container"]
      CE1[Core_Engine + Virtual_Hardware_Simulator<br/>uvicorn 127.0.0.1:8000]
      MQ1[(Mosquitto 127.0.0.1:1883<br/>no bridge, no external listener)]
    end
    Caddy --> CE1
    CE1 <--> MQ1
  end
  Judge[Judge browser] -->|WSS| Caddy

  subgraph LAN["HARDWARE mode (local lab network)"]
    CE2[Core_Engine<br/>Dashboard on LAN, operator token]
    MQ2[(Mosquitto LAN listener<br/>password_file + acl_file)]
    ESP[ESP32 Units, Wayside_Node, Vertiport_Pads]
    BRG[MAVLink_Bridge optional] --- SITL[PX4 SITL]
    CE2 <--> MQ2
    ESP <--> MQ2
    BRG <--> MQ2
  end
  Op[Operator browser] -->|WS + operator token| CE2
```

| Boundary | Hosted (SIM) | Local SIM | HARDWARE |
|---|---|---|---|
| Run_Mode | Forced `SIM`; `HARDWARE` exits at startup (11.3) | `SIM` | `HARDWARE` |
| Broker reachability | 127.0.0.1 inside container; no published port; no `connection` (bridge) stanza; startup self-check parses the conf and refuses to start if a bridge or non-loopback listener exists (11.4) | 127.0.0.1 | LAN listener, TLS optional, credentials required (11.8) |
| Broker clients | Core_Engine and simulator clients (same host) | same | Core_Engine, one credential per ESP32, one per bridge Unit |
| Dashboard controls | Judge_Control_Bar + Operator_Actions, all applied to simulated devices only (11.10) | same | Operator_Actions only (Clear_Obstacle, Restore_Unit, Incident_Retry/Cancel, E_Stop, Unit_Recover, Unit_Release), operator token required (11.6, 11.7) |
| E-Stop | Always shown; one shared simulation, so any judge can halt any simulated Unit (Open Item 14) | same | Always shown; token required (25.7) |
| Control rate limit | 10 per session per 1 s (default), E_Stop exempt (26.12, 26.13) | same | same |
| LLM | Scripted_Fallback_Policy when no key or budget exhausted, "Scripted fallback active" banner (26.6) | same | No fallback; `AGENT_TIMEOUT` with `NO_LLM_CONFIGURED` or `BUDGET_EXHAUSTED` (26.7) |
| Simulator | Enabled | Enabled | Disabled; sim controls rejected `SIM_DISABLED` (11.5) |
| Demo scenarios | Enabled; one shared run for all sessions (22.17) | Enabled | Disabled; `sim.run_scenario` / `sim.cancel_scenario` rejected `SIM_DISABLED` (11.5) |
| MAVLink_Bridge | Refuses to start (9.16) | Refuses to start | Optional (deferred in the lean release, D19) |
| Broker_Mode | `external` (container Mosquitto) or `embedded` (no listener; Mosquitto self-check skipped, 27.6) | `external` or `embedded` (Demo_Launcher default) | `external` only; `embedded` exits at startup (27.2) |
| Instances | One shared simulation (D5 assumption) | One | One |

HARDWARE-mode Mosquitto ACL (template `skeleton-core/broker/acl.hardware`, generated per device by `deploy/hardware/make_credentials.py`, output excluded from git):

```text
# Core_Engine
user boneyard-core
topic read  fleet/units/+/telemetry
topic read  fleet/units/+/event
topic read  fleet/sectors/+/alert
topic write fleet/units/+/cmd
topic write fleet/sectors/+/cmd

# Units (ESP32 or MAVLink_Bridge client), pattern on username unit1/unit2
pattern write fleet/units/%u/telemetry
pattern write fleet/units/%u/event        # includes the Last Will topic
pattern read  fleet/units/%u/cmd

# Wayside_Node
user wayside-d2
topic write fleet/sectors/D2/alert
topic read  fleet/sectors/D2/cmd

# Vertiport_Pads
user pad-a1
topic read  fleet/sectors/A1/cmd
user pad-a4
topic read  fleet/sectors/A4/cmd
```

The ACL is a second line of defense: even a compromised device credential cannot write a `cmd` topic.

### Core_Engine concurrency model

The Core_Engine runs one `asyncio` event loop with these tasks:

| Task | Role |
|---|---|
| `MqttIngress` | Reads from `MqttTransport`, calls `MessageCodec.parse`, forwards typed messages to the World_State_Graph inbox. |
| `WorldStateGraph` actor | The only writer of world state. Processes an inbox of `Mutation` items one at a time. Each mutation runs in a copy-on-write transaction and commits a new immutable `WorldSnapshot`. Emits change notifications and trigger events. |
| `StalenessMonitor` | Every 250 ms checks last-telemetry times with the Clock and submits `MarkStale` mutations (1.4). |
| `CycleRunner` | Owns the `TriggerQueue`, the Rejection_Streak escalation (ledger stored on each Incident), the `TokenBudget`, the `CycleRateLimiter`, and the `AgentMode` switch, and runs at most one Foreman reasoning cycle at a time (4.9, 4.11, 26.3–26.10). |
| `SystemActionScheduler` | Submits core-originated actions: `PAD_STATE` on change (8.9), wayside `COMPLETE` for every `SECTOR_COMPLETE` trigger (App 2 completion 18.8, D20 (e)), wayside `COMPLETE` after Incident_Cancel (24.6), and retries of every Pending_Wayside_Complete (Requirement 32). |
| `RecoveryCoordinator` | Watches World_State_Graph changes for faulted Units whose Edge Clear_Obstacle removed; submits the automatic `RECOVER` (10.3), maintains Recovery_Pending records, raises `RECOVERY_BLOCKED`, and marks `RECOVERY_TIMEOUT` on the Clock (10.9–10.17). |
| App tickers | App-registered periodic tasks, such as App 2 overwatch accumulation (every 250 ms). |
| `DashboardHub` | Fans out snapshot deltas, trace items, control results, and `scenario_status` messages to WebSocket sessions. |
| `ControlService` | Not a task. Every Judge, Operator, and Scenario_Action control runs under one `asyncio.Lock` (the control lock), so scenario actions and Judge actions never interleave. The E_Stop controls (`unit.halt`, `fleet.halt_all`) take a fast path that does not wait for the control lock or a running reasoning cycle, so a Judge reset holding the lock for up to 2 s cannot delay a `HALT` past 200 ms (25.1). |
| `DemoScenarioRunner` run task | At most one per Core_Engine (SIM only). Created per run, cancelled on cancel, replacement, Judge reset, or terminal status (22.16). |

Gate validation and the resulting domain-state commit run **inside one World_State_Graph transaction** (`ApplyApprovedAction` mutation). This removes the time-of-check/time-of-use gap: no telemetry, event, or other action can change state between `validate_action` and the reservation, Flight_Plan, custody, or station change that the approval implies. The `ROUTE` publish happens after the commit; a publish failure triggers a compensating mutation (16.13), and so does a later `CMD_REJECTED` from the Unit (15.10, 16.14) or a publish refused because the Unit's Halt_Latch was set after approval (6.8).

**Halt_Latch ordering.** The E-Stop path commits `SetHaltLatch(unit)` (25.9) and then publishes `HALT`. The Command_Publisher holds a `publish_lock`; for every non-`HALT` unit command it reads the Halt_Latch from `world.current()` and enqueues the publish under that lock with no `await` between check and enqueue. The `HALT` publish also takes the lock. A non-`HALT` command is therefore either enqueued before the latch commit (and the Unit receives it before the `HALT`) or refused with `HALT_LATCHED`. No non-`HALT` command is published while the latch is set (5.17).

### Action pipeline

```mermaid
flowchart TD
  TC[Tool_Call from Foreman<br/>or SystemAction from Core] --> RS[ActionResolver<br/>arg schema parse, Path_Planner routing]
  RS -->|NO_ROUTE| NR[Tool result NO_ROUTE<br/>no gate call, nothing published 3.4]
  RS --> PA[ProposedAction<br/>action_id, tool, args, derived commands, digest]
  PA --> TX{{WSG transaction}}
  TX --> VA[validate_action<br/>core rules in fixed order, then domain hook]
  VA -->|rejected| RJ[Validation_Result rejected<br/>state unchanged, tool result to Foreman]
  VA -->|approved| AP[apply domain effects<br/>reservations, Flight_Plan, custody, station, locks, TFR]
  AP --> CM[commit snapshot]
  CM --> PB[CommandPublisher.publish<br/>checks result, action_id, digest, not yet published,<br/>Halt_Latch for non-HALT unit commands]
  PB -->|ok| OK[Tool result APPROVED + command ids]
  PB -->|broker down| PF[discard, log, tool result PUBLISH_FAILED<br/>app compensation 16.13]
  PB -->|latched after approval| HL[publish nothing, log HALT_LATCHED,<br/>tool result HALT_LATCHED, app compensation 6.8]
  OK -.->|later CMD_REJECTED from Unit| CR[trigger + Rejection_Streak,<br/>App 1 release 15.10, App 2 rollback 16.14]
  HA[HALT system action<br/>E-Stop] --> VH[validate_action HALT path<br/>core only, no domain hook 5.13]
  VH --> PB
```

`ActionResolver` rules:

- If the tool arguments fail the tool's argument schema, or name an unknown Unit, Node, or Edge, the resolver derives no commands and passes the action to the gate, which rejects it with `INVALID_ACTION` (3.5, 5.6).
- For Path_Planner-routed tools (`dispatch_unit`, `handoff_manifest`, `execute_bingo_fuel_rth`), the resolver computes the Route on the current snapshot. It excludes the Locked_Edges, and every Node other than the start and every Edge that rule 5.3 treats as Occupied by another Unit in Vertical_Conflict with the commanded Flight_Level (3.2, D17 (a)). The commanded Flight_Level is null for `dispatch_unit` and `handoff_manifest`, and the RTH level of 16.6 for `execute_bingo_fuel_rth`. If the planner finds none, the Core_Engine returns `NO_ROUTE` with the start and destination Nodes, publishes nothing, and changes no state (3.4).
- For supplied-route tools (`launch_dfr_sortie`), the resolver copies the `route` argument verbatim into the `ROUTE` command; the gate checks start, adjacency, locks, and occupancy (16.3).

### Foreman_Agent state machine

```mermaid
stateDiagram-v2
  [*] --> Idle
  Idle --> Wake: trigger dequeued (FIFO)
  Wake --> Logged: Concerned_Incident is NEEDS_OPERATOR or AGENT_TIMEOUT (log type + Clock, 4.11)
  Logged --> Idle
  Wake --> RateWait: LLM mode and Cycle_Rate_Limit reached in last 60 s (26.10)
  RateWait --> Wake: earliest allowed start (trigger stays queued)
  Wake --> Snapshot: take WorldSnapshot, resolve Concerned_Incident
  Snapshot --> Waiting: Holding_Unit and other Unit both not Available (4.7)
  Waiting --> End: Incident WAITING_FOR_UNIT, watcher armed
  Snapshot --> Reason: build prompt (system + app context + snapshot JSON)
  Reason --> BudgetCheck: LLM mode
  BudgetCheck --> TokenCap: estimate + max_output > Cycle_Token_Cap remaining (26.4)
  BudgetCheck --> Exhausted: estimate + max_output > Run_Token_Budget remaining (26.5)
  BudgetCheck --> CallLLM: within both limits
  Reason --> CallPolicy: SCRIPTED_FALLBACK mode (no tokens, 26.9)
  CallLLM --> Timeout: LLM error or no reply in 15 s
  CallLLM --> Proposals: reply received, provider tokens added (26.3)
  CallPolicy --> Proposals
  Proposals --> End: no Tool_Call
  Proposals --> Resolve: Tool_Calls (processed in order)
  Resolve --> Observe: NO_ROUTE
  Resolve --> Gate: ProposedAction
  Gate --> Execute: approved
  Gate --> Rejected: rejected
  Execute --> Observe: tool result (APPROVED / PUBLISH_FAILED / HALT_LATCHED)
  Rejected --> Escalate: Rejection_Streak reaches 3
  Rejected --> Observe: streak < 3
  Observe --> Resolve: more Tool_Calls in this reply
  Observe --> Reason: all Tool_Calls answered
  Escalate --> End: Incident NEEDS_OPERATOR
  Timeout --> End: Incident AGENT_TIMEOUT (LLM_ERROR / LLM_TIMEOUT), no further publish
  TokenCap --> End: Incident AGENT_TIMEOUT (TOKEN_CAP)
  Exhausted --> Switch: SIM
  Exhausted --> End: HARDWARE, Incident AGENT_TIMEOUT (BUDGET_EXHAUSTED)
  Switch --> End: AgentMode = SCRIPTED_FALLBACK, re-enqueue Concerned_Incident (26.6)
  End --> Idle: next queued trigger within 1 s
```

LangGraph realization (`core_engine/agent/graph.py`):

| Graph node | Function |
|---|---|
| `prepare` | Copies the cycle-start snapshot into state, renders `system_prompt()` and `domain_context(snapshot)` from the subclass. |
| `propose` | In `LLM` mode: asks `TokenBudget.reserve(estimate, max_output)`; on refusal sets `outcome="TOKEN_CAP"` or `"BUDGET_EXHAUSTED"`; otherwise `await asyncio.wait_for(model.ainvoke(messages), 15)`, then `TokenBudget.settle(usage_metadata)`; on `TimeoutError` or provider error sets `outcome="AGENT_TIMEOUT"` with cause `LLM_TIMEOUT` or `LLM_ERROR`. In `SCRIPTED_FALLBACK` mode: calls `policy.propose(trigger, snapshot, results_so_far)`; no tokens. |
| `route_after_propose` (conditional edge) | any `outcome` → `finish`; no tool calls → `finish`; otherwise → `gate_and_execute`. |
| `gate_and_execute` | For each tool call in order: resolve, submit `ApplyApprovedAction` to the World_State_Graph (gate + commit), publish, and append a `ToolMessage` with the reason code and message. Records approvals and rejections in the Incident's streak ledger. Emits trace items. |
| `route_after_tools` (conditional edge) | streak reached 3 → `escalate`; cycle cancelled by Incident_Cancel or reset → `finish` without publishing; otherwise → `propose`. |
| `escalate` | Sets the Concerned_Incident to `NEEDS_OPERATOR`. |
| `finish` | Sets `AGENT_TIMEOUT` with its Agent_Timeout_Cause on the Concerned_Incident in one update when applicable (4.12); in `SIM` with `BUDGET_EXHAUSTED`, switches the agent mode instead (26.6); ends the cycle. |

Rules:

- The LLM sees the cycle-start snapshot (4.1). The gate always validates against the **current** snapshot at transaction time, so a stale LLM view cannot produce an unsafe approval.
- **Concerned_Incident.** For an alert trigger it is the Incident created; for a Unit trigger it is the Open_Incident whose Holding_Unit is that Unit, or for which the event's command was issued (looked up by `command_id → incident_id`, recorded at publish); otherwise none. `focus_incident(trigger, snapshot)` may refine but not widen this. The cycle runner never changes the status of a `COMPLETE` or `CANCELLED` Incident (1.13).
- **Stuck Incidents (4.11).** When a dequeued trigger's Concerned_Incident is `NEEDS_OPERATOR` or `AGENT_TIMEOUT`, the runner logs the trigger type and Clock time and starts no cycle. Triggers concerning other Incidents or none are handled normally. App 2 timer completion (18.8) is a ticker, not a cycle, so it still applies. `incident.retry` enqueues a `RETRY` trigger for the Incident (24.1).
- **Rejection_Streak (4.5).** Each Incident's `streak_log` in the snapshot (Data Models) is a ledger, maintained through `agent/streak.py`, of `APPROVAL(action_id, has_commands)`, `REJECTION(source)`, and `RETRY` entries. A `CMD_REJECTED` for a command of approved action A appends `REJECTION(CMD_REJECTED)` and marks A as answered. The streak is the number of `REJECTION` entries after the anchor, where the anchor is the latest `RETRY` or `APPROVAL` that is not marked answered. When the streak reaches 3, from a gate rejection inside a cycle or from a `CMD_REJECTED` outside one, the runner ends any cycle for that Incident and sets `NEEDS_OPERATOR`. The ledger is a pure function, tested by Property 11.
- `BaseForemanAgent.build_graph()` is decorated `@typing.final` and guarded at runtime by `__init_subclass__`; subclasses extend behavior only through hooks: `system_prompt()`, `domain_tools()`, `domain_context(snapshot)`, `battery_thresholds()`, and `focus_incident(trigger, snapshot)`.
- `WAITING_FOR_UNIT` (4.7) is set by the cycle runner, not by the LLM: before `propose`, if the Holding_Unit of the Concerned_Incident and the other Unit are both not Available_Units (Available now also requires no Halt_Latch), the runner sets `WAITING_FOR_UNIT`, ends the cycle, and arms a watcher that enqueues an `UNIT_AVAILABLE` trigger within 1 s of either Unit becoming available.
- Trigger sources (4.1): new Incident; events `FAULT_OBSTACLE`, `STATUS_OFFLINE`, `POSITION_LOST`, `ROUTE_COMPLETE`, `RECOVERED`, `HALTED`; `CMD_REJECTED` for a command of an approved action; `RECOVERY_BLOCKED` (10.9); `UNIT_RELEASED` (25.10, 25.11); a Unit becoming Stale; a battery level crossing an app-registered threshold downward (App 2 registers 35); internal `UNIT_AVAILABLE` and `RETRY`.

#### CycleRunner limits and agent mode (Requirement 26)

```python
class TokenBudget:                      # core_engine/agent/budget.py
    cycle_cap: int; run_budget: int; cycle_used: int; run_used: int
    def reserve(self, prompt_upper_bound: int, max_output: int) -> Literal["OK", "TOKEN_CAP", "BUDGET_EXHAUSTED"]
    def settle(self, input_tokens: int, output_tokens: int) -> None   # adds provider counts (26.3)

class CycleRateLimiter:
    limit: int; starts: deque[float]    # Clock times of LLM_Driven_Cycle starts in the last 60 s
    def earliest_start(self, now: float) -> float
```

- **Pre-send check (26.4, 26.5).** Provider counts arrive only after the reply, so `reserve` uses `prompt_upper_bound`, computed by `budget.prompt_upper_bound(messages, tools)`: the UTF-8 byte length of the serialized messages and tool schemas plus 16 per message. For byte-level BPE tokenizers a token covers at least one byte, so this bounds the provider's prompt count; output is bounded by the request's `max_tokens = LLM_MAX_OUTPUT_TOKENS`. `TOKEN_CAP` is checked first, then `BUDGET_EXHAUSTED`. If a provider ever reports more than was reserved, the actual count is still added, `TOKEN_ESTIMATE_EXCEEDED` is logged, and the next `reserve` sees the true totals (Open Item 16).
- **Rate limit (26.10).** Only `LLM_Driven_Cycle`s count. The head trigger stays queued; the runner sleeps on the Clock until `earliest_start(now)` and then starts the cycle (within 1 s). No trigger is dropped or reordered. Scripted fallback cycles are not counted.
- **Agent mode.** `AgentMode` is `LLM` or `SCRIPTED_FALLBACK`, held by the CycleRunner, not in the World_State_Graph, so a reset leaves it and the run token total unchanged (12.7). At startup with no `LLM_PROVIDER` or credentials: `SIM` starts in `SCRIPTED_FALLBACK`; `HARDWARE` stays in `LLM` mode with no model, and every cycle that needs one ends `AGENT_TIMEOUT` `NO_LLM_CONFIGURED` with no request (26.7). When the run budget is exhausted in `SIM`, the runner switches to `SCRIPTED_FALLBACK` for the rest of the run and re-enqueues a trigger for the ended cycle's Concerned_Incident (26.6). Each switch is broadcast as `engine_status` so every session shows "Scripted fallback active" within 500 ms (26.11).

#### Scripted_Fallback_Policy versus ScriptedChatModel

| | `ScriptedFallbackPolicy` (production) | `ScriptedChatModel` (test double) |
|---|---|---|
| Location | App package (`yard_dispatcher/fallback.py`, `drone_dfr_utm/fallback.py`), returned by `AppPlugin.scripted_fallback_policy()` | `boneyard_testkit/scripted_llm.py` |
| Slot | Replaces the LLM call in the `propose` node when `AgentMode = SCRIPTED_FALLBACK` | Implements `BaseChatModel.bind_tools/ainvoke`; sits in the LLM slot, `AgentMode = LLM` |
| Tokens | None counted, no LLM request (26.9) | Reports scripted `usage_metadata`, so token accounting and caps are exercised (21.22) |
| Used in | `SIM` runs with no key or exhausted budget; 21.24 reruns | Scenario and end-to-end tests of 21.4–21.6, 21.15 |
| Contract | `propose(trigger, snapshot, results) -> list[ToolCallSpec]`; pure and deterministic: identical inputs give identical Tool_Call sequences (26.9) | `(trigger, snapshot) -> list[ToolCall]` script |

```python
class ScriptedFallbackPolicy(Protocol):      # core_engine/agent/fallback.py
    def propose(self, trigger: Trigger, snapshot: WorldSnapshot,
                results: tuple[ToolResult, ...]) -> list[ToolCallSpec]: ...   # [] ends the cycle
```

Both go through the same `gate_and_execute` node, so every fallback Tool_Call passes the Policy_Gate and Command_Publisher (26.9). The two are written independently: a fallback policy bug cannot hide behind a test script that makes the same mistake.

### Primary flow: App 1 Yard_Dispatcher (D2, D3, D4)

```mermaid
sequenceDiagram
  autonumber
  participant WN as Wayside D2
  participant MQ as Broker
  participant WSG as WorldStateGraph
  participant FA as YardForemanAgent
  participant G as PTC_Gate
  participant CP as CommandPublisher
  participant L1 as Loco-01 (unit1)
  participant L2 as Loco-02 (unit2)
  WN->>MQ: alert {sector D2, trigger LONG}; LED red
  MQ->>WSG: alert
  WSG->>WSG: Incident OPEN, Manifest HEAVY, SLA 120 s
  WSG-->>FA: trigger NEW_INCIDENT
  FA->>G: assign_manifest(M1, unit1)
  G-->>FA: APPROVED (battery ≥ 30%)
  FA->>G: dispatch_unit(unit1, D2) route A1,A2,B2,C2,D2
  G-->>FA: APPROVED; Reserved_Edges(unit1)=A1_A2,A2_B2,B2_C2,C2_D2; Manifest_Route_Command = cmd id
  CP->>MQ: fleet/units/unit1/cmd ROUTE
  MQ->>L1: ROUTE
  L1->>MQ: NODE_REACHED A2, B2
  Note over L1: ToF < 100 mm on B2_C2, stop ≤ 50 ms
  L1->>MQ: FAULT_OBSTACLE edge B2_C2
  MQ->>WSG: FAULTED, halted on B2_C2, lock B2_C2 (FAULT_OBSTACLE), release unit1 reservations
  WSG-->>FA: trigger FAULT_OBSTACLE
  FA->>G: lock_corridor_edge(B2_C2)
  G-->>FA: APPROVED (idempotent, reason stays FAULT_OBSTACLE)
  FA->>G: handoff_manifest(M1, unit1, unit2) route A4,A3,B3,C3,C2,D2
  G-->>FA: APPROVED; custody unit2, Manifest_Route_Command cleared then set to unit2's ROUTE id (one update); Reserved_Edges(unit2) set
  CP->>MQ: fleet/units/unit2/cmd ROUTE
  MQ->>L2: ROUTE
  L2->>MQ: NODE_REACHED ... ROUTE_COMPLETE D2 (command_id = Manifest_Route_Command)
  MQ->>WSG: unit2 IDLE at D2, reservations released
  WSG-->>FA: trigger ROUTE_COMPLETE
  FA->>G: complete_dock_delivery(D2)
  G-->>FA: APPROVED (ROUTE_COMPLETE carries the Manifest_Route_Command, 14.8); Manifest delivered, SLA MET/MISSED, Incident COMPLETE
  CP->>MQ: fleet/sectors/D2/cmd COMPLETE
  MQ->>WN: COMPLETE; LED green
  Note over WSG: Operator Clear_Obstacle(B2_C2) later unlocks; RecoveryCoordinator sends RECOVER to unit1, or records a Recovery_Pending while unit2 occupies the far Node C2
```

If unit2 answers its `ROUTE` with `CMD_REJECTED`, the Yard_Dispatcher releases unit2's Reserved_Edges before the next cycle (15.10), the rejection counts toward the Incident's Rejection_Streak, and the Foreman is woken to replan (D18 D). If the Operator E-Stops unit2 mid-route, `HALTED` releases its Reserved_Edges (15.11); unit2 is latched, so `handoff_manifest(M1, unit2, unit1)` is permitted with cause `HALT_LATCHED` (14.4, 14.5) once unit1 is available. `incident.cancel` marks the Manifest cancelled, clears custody and Manifest_Route_Command, leaves Reserved_Edges unchanged, and turns the wayside LED green (24.4, 24.6).

### Primary flow: App 2 Drone_DFR_UTM (D2, D3, D4, D11–D14)

```mermaid
sequenceDiagram
  autonumber
  participant WN as Wayside D2
  participant WSG as WorldStateGraph
  participant FA as DfrForemanAgent
  participant G as UTM_Gate
  participant CP as CommandPublisher
  participant S1 as DFR-Scout-01 (unit1)
  participant S2 as DFR-Relief-02 (unit2)
  WN->>WSG: alert {D2, SHORT}; LED red
  WSG->>WSG: Incident CAD_911 OPEN + Overwatch_Station (unassigned), one update
  WSG-->>FA: trigger NEW_INCIDENT
  FA->>G: launch_dfr_sortie(unit1, 150, [A1,A2,B2,C2,D2])
  G-->>FA: APPROVED; Flight_Plan(unit1)@150; station=unit1; IN_PROGRESS
  CP->>S1: ROUTE FL150 HOLD
  S1->>WSG: NODE_REACHED A2, B2
  Note over S1: DAA conflict on B2_C2, LOITER/BRAKE hold ≤ 50 ms
  S1->>WSG: FAULT_OBSTACLE B2_C2 (FL150 held)
  WSG->>WSG: unit1 FAULTED, lock B2_C2 (FAULT_OBSTACLE), clear Flight_Plan(unit1)
  WSG-->>FA: trigger FAULT_OBSTACLE
  FA->>G: declare_tfr_airspace(B2_C2, "DAA obstruction")
  G-->>FA: APPROVED; TFR recorded, lock reason stays FAULT_OBSTACLE
  FA->>G: handoff_overwatch_station(D2, unit1, unit2)
  G-->>FA: APPROVED (failover, cause FAULT_OBSTACLE); station=unit2; no command
  FA->>G: launch_dfr_sortie(unit2, 300, [A4,A3,B3,C3,C2,D2])
  G-->>FA: APPROVED (no TFR, no altitude conflict)
  CP->>S2: ROUTE FL300 HOLD
  S2->>WSG: ... ROUTE_COMPLETE D2 (IDLE, FL300): Overwatch_Established, stopwatch stops
  WSG-->>FA: trigger ROUTE_COMPLETE
  FA->>G: launch_dfr_sortie(unit2, 150, [D2])
  G-->>FA: APPROVED (single-waypoint descent)
  CP->>S2: ROUTE [D2] FL150 HOLD
  Note over WSG: overwatch time accumulates at 300 and 150 until Overwatch_Duration
  WSG->>WSG: Incident COMPLETE, station cleared (one update)
  WSG->>G: SystemAction sector COMPLETE
  G-->>CP: APPROVED
  CP->>WN: fleet/sectors/D2/cmd COMPLETE; LED green
  Note over WSG: Clear_Obstacle(B2_C2) closes TFR, Core sends RECOVER to unit1, Foreman sends execute_bingo_fuel_rth(unit1, A1)
```

If a Unit answers an approved sortie or RTH `ROUTE` with `CMD_REJECTED`, the Drone_DFR_UTM clears its Flight_Plan and, while the Incident is open and the station assignment and status still hold the values that approval set, rolls them back in one update (16.14, D18 D). Overwatch time already accumulated is kept. An E-Stop on an assigned Unit leaves the assignment in place (18.11); the latched Unit can be the `outgoing_unit` of a failover handoff with cause `HALT_LATCHED` (18.4, 18.10). `incident.cancel` vacates the station, stops accumulation, leaves Flight_Plans unchanged, and sends the wayside `COMPLETE` (24.5, 24.6). Timer completion (18.8) applies even while the Incident is `NEEDS_OPERATOR` or `AGENT_TIMEOUT`.

### Failover flow: App 2 LWT C2-link loss (D2 step 5)

```mermaid
sequenceDiagram
  autonumber
  participant S1 as DFR-Scout-01 (unit1)
  participant MQ as Broker
  participant WSG as WorldStateGraph
  participant FA as DfrForemanAgent
  participant G as UTM_Gate
  participant CP as CommandPublisher
  participant S2 as DFR-Relief-02 (unit2)
  Note over S1: on station at D2, FL150, assigned
  S1--xMQ: power or C2 loss (no DISCONNECT)
  MQ->>WSG: Last Will STATUS_OFFLINE (keepalive ≤ 5 s)
  WSG->>WSG: unit1 OFFLINE, keeps D2 / FL150, Flight_Plan cleared, assignment kept (18.11)
  WSG-->>FA: trigger STATUS_OFFLINE
  FA->>G: handoff_overwatch_station(D2, unit1, unit2)
  G-->>FA: APPROVED (failover, cause STATUS_OFFLINE)
  FA->>G: launch_dfr_sortie(unit2, 300, [A4,A3,A2,B2,C2,D2])
  G-->>FA: APPROVED (unit1 last known at FL150, no Vertical_Conflict at band 0)
  CP->>S2: ROUTE FL300 HOLD
  S2->>WSG: ROUTE_COMPLETE D2 at FL300: Overwatch_Established (counts at 300, D14)
  WSG->>WSG: accumulated time reaches Overwatch_Duration: COMPLETE
  WSG->>CP: gated sector COMPLETE to D2
  Note over S1: if unit1 reconnects: AWAITING_RESTORE until Operator Restore_Unit (10.6)
```

App 1 handles the same LWT case with `handoff_manifest(M, unit_offline, unit_other)`. The offline Unit occupies its last known Node or Edge in strict 2D, and the Path_Planner excludes that element (3.2, D17 (a)), so the bypass never draws `EDGE_CONFLICT`. For the `lwt_power_loss` preset, with unit1 killed at A2 or on A2_B2, the bypass is A4, A3, B3, B2, C2, D2; with unit1 killed at B2, it is A4, A3, B3, C3, C2, D2. unit1's Reserved_Edges are released when it goes `OFFLINE` (15.4), so `BLOCK_RESERVED` does not fire either.

### Demo scenario flow: App 2 `d2_daa_failover` (Requirements 22, 23.3)

The runner only performs the three Scenario_Actions of the preset (reset, alert, obstacle). Everything between them is the normal D2 flow driven by the Foreman_Agent through the gate and publisher.

```mermaid
sequenceDiagram
  autonumber
  participant J as Judge browser (by-judge-bar)
  participant DS as Dashboard server
  participant CS as ControlService
  participant R as DemoScenarioRunner
  participant VHS as Virtual_Hardware_Simulator
  participant MQ as Broker
  participant WSG as WorldStateGraph
  participant FA as DfrForemanAgent
  participant G as UTM_Gate
  participant CP as CommandPublisher
  J->>DS: sim.run_scenario scenario_id=d2_daa_failover
  DS->>CS: run_scenario (under control lock)
  CS->>R: start(spec) (cancels any RUNNING run first)
  R-->>DS: scenario_status RUNNING 1/4 "Resetting simulation"
  DS-->>J: scenario_status
  R->>CS: execute(Reset, origin=RUNNER, guard=gen)
  CS->>VHS: reset (does not cancel the run)
  CS->>WSG: Reset mutation (canonical state, Incidents cleared)
  CS-->>R: accepted
  R-->>J: scenario_status 2/4 "Trigger CAD_911 alert at D2"
  R->>CS: execute(TriggerAlert SHORT)
  CS->>VHS: wayside press SHORT
  VHS->>MQ: fleet/sectors/D2/alert SHORT
  MQ->>WSG: alert, Incident OPEN (Scenario_Incident) + Overwatch_Station
  CS-->>R: accepted
  R-->>J: scenario_status 3/4 "Injecting DAA conflict on B2_C2"
  WSG-->>FA: trigger NEW_INCIDENT
  FA->>G: launch_dfr_sortie(unit1, 150, [A1,A2,B2,C2,D2])
  G-->>CP: APPROVED
  CP->>MQ: fleet/units/unit1/cmd ROUTE
  MQ->>VHS: ROUTE
  VHS->>MQ: NODE_REACHED A2, NODE_REACHED B2
  MQ->>WSG: unit1 node B2
  WSG-->>R: change (wait_for holds: unit1 at B2)
  R->>CS: execute(PlaceObstacle B2_C2) within 200 ms
  CS->>VHS: obstacle on B2_C2
  VHS->>MQ: FAULT_OBSTACLE B2_C2 (FL150 held)
  MQ->>WSG: unit1 FAULTED, B2_C2 locked
  CS-->>R: accepted
  R-->>J: scenario_status 4/4 "Wait for overwatch to complete"
  WSG-->>FA: trigger FAULT_OBSTACLE
  FA->>G: declare_tfr_airspace, handoff_overwatch_station, launch_dfr_sortie(unit2, 300, ...)
  G-->>CP: APPROVED (each)
  CP->>MQ: fleet/units/unit2/cmd ROUTE FL300
  Note over VHS,WSG: unit2 reaches D2 at FL300, then descends to FL150, while overwatch accumulates
  WSG->>WSG: Incident COMPLETE
  WSG->>G: SystemAction sector COMPLETE
  G-->>CP: APPROVED
  CP->>MQ: fleet/sectors/D2/cmd COMPLETE (sim LED green)
  WSG-->>R: change (wait_for holds: Scenario_Incident COMPLETE)
  R-->>DS: scenario_status COMPLETED
  DS-->>J: scenario_status COMPLETED (pill shows final state)
```

## Components and Interfaces

### Core class model

```mermaid
classDiagram
  direction LR
  class AppPlugin {
    <<protocol>>
    +name: str
    +aliases() dict
    +create_gate(settings, clock, registry) BasePolicyGate
    +holding_unit(snapshot, incident_id) UnitId or None «optional»
    +create_foreman(deps) BaseForemanAgent
    +domain_tools() list~ToolSpec~
    +world_state_extensions() list~WorldStateExtension~
    +battery_thresholds() list~int~
    +event_handlers() list~EventHandler~
    +tickers() list~Ticker~
    +dashboard_extension() DashboardExtension
    +validate_settings(settings) list~str~
    +demo_scenarios() list~DemoScenarioSpec~
    +scripted_fallback_policy() ScriptedFallbackPolicy
  }
  class ScriptedFallbackPolicy {
    <<protocol>>
    +propose(trigger, snapshot, results) list~ToolCallSpec~
  }
  class CycleRunner {
    -queue: TriggerQueue
    -budget: TokenBudget
    -rate: CycleRateLimiter
    -mode: AgentMode
    +enqueue(trigger)
    +cancel_for_incident(incident_id)
    +cancel_all()
  }
  class RecoveryCoordinator {
    +on_obstacle_cleared(edge_id)
    +on_change(snapshot)
    +on_cmd_rejected(unit_id, command_id)
  }
  class ControlService {
    -control_lock: asyncio.Lock
    +handle(control, session) ControlResult
    +halt(unit_ids, session) ControlResult
  }
  class SessionRateLimiter {
    +admit(session_id, control_type, now) bool
  }
  class WorldStateGraph {
    -snapshot: WorldSnapshot
    -inbox: Queue~Mutation~
    +current() WorldSnapshot
    +submit(mutation) Future
    +subscribe_changes() AsyncIterator
    +subscribe_triggers() AsyncIterator
  }
  class WorldSnapshot {
    <<frozen>>
    +units: dict
    +locked_edges: dict
    +incidents: dict
    +ext: dict
    +to_json() str
    +from_json(s) WorldSnapshot
  }
  class WorldStateExtension {
    <<abstract>>
    +key: str
    +initial() object
    +on_unit_event(draft, event)
    +on_unit_status(draft, unit_id, old, new)
    +on_reset(draft)
    +on_incident_cancel(draft, incident_id)
    +on_tick(draft, now)
    +on_obstacle_cleared(draft, edge_id, session)
    +on_route_approved(draft, command_id, command)
    +on_route_compensated(draft, command_id, command, compensation)
  }
  class PathPlanner {
    +plan(start, dest, excluded_nodes, excluded_edges) Route or None
    +exclusions(snapshot, unit_id, flight_level, band) Exclusions
  }
  class ToolSpec {
    +name: str
    +args_model: type
    +routing: RoutingKind
    +derive_commands(args, snapshot, planner) list~Command~
    +apply_effects(draft, action)
    +compensate(draft, action, before)
  }
  class ActionResolver {
    +resolve(tool_call, snapshot) ProposedAction or NoRoute
  }
  class BasePolicyGate {
    <<abstract>>
    +validate_action(tool_call, world_state) ValidationResult
    #check_domain_rules(action, world_state) RuleOutcome
    -_decide_halt(action, world_state) ValidationResult
    -_rule_invalid_action()
    -_rule_halt_latched()
    -_rule_unit_unavailable()
    -_rule_battery_low()
    -_rule_edge_locked()
    -_rule_edge_conflict()
  }
  class PTCBlockSignalingGate {
    #check_domain_rules(action, world_state) RuleOutcome
  }
  class UTMAirspacePolicyGate {
    #check_domain_rules(action, world_state) RuleOutcome
  }
  class ValidationResult {
    <<frozen>>
    +approved: bool
    +reason_code: ReasonCode
    +message: str
    +action_id: str
    +action_digest: str
  }
  class CommandPublisher {
    -transport: MqttTransport
    -published_ids: set
    -publish_lock: asyncio.Lock
    +publish(action, result) PublishOutcome
  }
  class MessageCodec {
    +parse(topic, payload) TypedMessage or CodecError
    +serialize(topic, message) bytes or CodecError
  }
  class MqttTransport {
    <<protocol>>
    +connect(client_id, will, keepalive)
    +publish(topic, payload, qos)
    +messages() AsyncIterator
    +abort()
  }
  class BaseForemanAgent {
    <<abstract>>
    +build_graph() CompiledGraph
    +run_cycle(trigger) CycleOutcome
    #system_prompt() str
    #domain_tools() list~ToolSpec~
    #domain_context(snapshot) str
    #battery_thresholds() list~int~
    #focus_incident(trigger, snapshot) str
  }
  class YardForemanAgent
  class DfrForemanAgent
  class VirtualHardwareSimulator {
    +start()
    +trigger_alert(trigger)
    +place_obstacle(edge_id)
    +clear_obstacle(edge_id)
    +kill(unit_id)
    +reconnect(unit_id, node)
    +set_battery(unit_id, level)
    +reset()
  }
  class MavlinkBridge {
    +run()
  }
  class BridgeTelemetryEventPublisher {
    +publish_telemetry(msg)
    +publish_event(msg)
  }
  BasePolicyGate <|-- PTCBlockSignalingGate
  BasePolicyGate <|-- UTMAirspacePolicyGate
  BaseForemanAgent <|-- YardForemanAgent
  BaseForemanAgent <|-- DfrForemanAgent
  AppPlugin ..> BasePolicyGate : creates
  AppPlugin ..> BaseForemanAgent : creates
  AppPlugin ..> WorldStateExtension : registers
  AppPlugin ..> ToolSpec : registers
  WorldStateGraph *-- WorldSnapshot
  WorldStateGraph o-- WorldStateExtension
  BaseForemanAgent --> ActionResolver
  ActionResolver --> PathPlanner
  BaseForemanAgent --> WorldStateGraph
  WorldStateGraph --> BasePolicyGate : validates inside transaction
  BaseForemanAgent --> CommandPublisher
  CommandPublisher --> MessageCodec
  CommandPublisher --> MqttTransport
  class EmbeddedBroker {
    +client() EmbeddedTransport
    +cmd_publisher_client_id: str or None
  }
  EmbeddedBroker ..> MqttTransport : hands out SIM-only in-process clients
  VirtualHardwareSimulator --> MessageCodec
  VirtualHardwareSimulator --> MqttTransport
  MavlinkBridge --> BridgeTelemetryEventPublisher
  BridgeTelemetryEventPublisher --> MessageCodec
  BridgeTelemetryEventPublisher --> MqttTransport
  AppPlugin ..> DemoScenarioSpec : registers
  AppPlugin ..> ScriptedFallbackPolicy : registers
  CycleRunner --> BaseForemanAgent : runs cycles
  BaseForemanAgent --> ScriptedFallbackPolicy : SCRIPTED_FALLBACK mode
  ControlService --> SessionRateLimiter : checked by server first
  ControlService --> BasePolicyGate : HALT / RECOVER / sector COMPLETE
  RecoveryCoordinator --> BasePolicyGate : RECOVER
  RecoveryCoordinator --> WorldStateGraph : Recovery_Pending mutations
  class DemoScenarioSpec {
    <<frozen>>
  }
```

The runner classes are shown in the Demo_Scenario_Runner section.

App plugins and their extensions:

```mermaid
classDiagram
  direction LR
  class AppPlugin {<<protocol>>}
  class YardDispatcherPlugin
  class DroneDfrUtmPlugin
  class ReservedEdgesExtension {
    +key = "app1.reserved_edges"
    +by_unit: dict
  }
  class ManifestsExtension {
    +key = "app1.manifests"
    +manifests: dict
  }
  class FlightPlansExtension {
    +key = "app2.flight_plans"
    +by_unit: dict
  }
  class TfrExtension {
    +key = "app2.tfrs"
    +active: dict
  }
  class OverwatchExtension {
    +key = "app2.overwatch"
    +stations: dict
  }
  AppPlugin <|.. YardDispatcherPlugin
  AppPlugin <|.. DroneDfrUtmPlugin
  YardDispatcherPlugin --> ReservedEdgesExtension
  YardDispatcherPlugin --> ManifestsExtension
  YardDispatcherPlugin --> PTCBlockSignalingGate
  YardDispatcherPlugin --> YardForemanAgent
  DroneDfrUtmPlugin --> FlightPlansExtension
  DroneDfrUtmPlugin --> TfrExtension
  DroneDfrUtmPlugin --> OverwatchExtension
  DroneDfrUtmPlugin --> UTMAirspacePolicyGate
  DroneDfrUtmPlugin --> DfrForemanAgent
```

### AppPlugin registration interface

`core_engine/plugin.py` loads the plugin named by `BONEYARD_APP` through a Python entry point group `boneyard.apps` (`app1 → yard_dispatcher.plugin:YardDispatcherPlugin`, `app2 → drone_dfr_utm.plugin:DroneDfrUtmPlugin`). Skeleton_Core never imports the app packages by name (Requirement 20.3); it only resolves the entry point string at runtime.

Startup order:

1. `BoneyardSettings.load()` collects every invalid setting (including Recovery_Wait_Timeout, Cycle_Token_Cap, Cycle_Rate_Limit, Run_Token_Budget ≥ Cycle_Token_Cap, Control_Rate_Limit, and `LLM_MAX_OUTPUT_TOKENS < CYCLE_TOKEN_CAP`), then `plugin.validate_settings()` adds app errors (for example Overwatch_Duration), and the loader adds an error naming the Active_App if `plugin.scripted_fallback_policy()` returns `None` or raises. Any error → exit non-zero before connecting to the Broker or opening the Dashboard (10.14, 11.2, 11.3, 12.9, 18.9, 26.2, 26.8).
2. Build the tool registry: built-ins plus `plugin.domain_tools()`. A duplicate name → exit with an error naming the tool (4.10). Assert that no registered tool has the `unlocks_edges` capability flag (3.9).
3. Collect `plugin.demo_scenarios()` and run `scenarios.validation.validate_catalogue` (22.2). Any duplicate or empty `id`, empty `title`, spec with no steps, step with neither `wait_for` nor `action`, label outside 1–80 characters, or timeout outside 1–7,200 s → exit non-zero naming the scenario and step, before Broker or Dashboard connections. The catalogue is validated in both Run_Modes; it is only runnable in `SIM`.
4. Register world-state extensions, event handlers, battery thresholds, and tickers.
5. Create the gate and the Foreman, wire publisher, transport, dashboard, simulator, `ControlService`, `RecoveryCoordinator`, `CycleRunner` (with the fallback policy and the initial `AgentMode`), and `DemoScenarioRunner` (simulator handlers and runner only in SIM).

The plugin class is instantiated with the frozen `BoneyardSettings` (`plugin_cls(settings)`), so `demo_scenarios()` takes no arguments but can read settings such as `OVERWATCH_DURATION_S` for App 2 step timeouts (23.6).

| Hook | App 1 | App 2 |
|---|---|---|
| `aliases()` | `unit1: Loco-01`, `unit2: Loco-02` | `unit1: DFR-Scout-01`, `unit2: DFR-Relief-02` |
| `domain_tools()` | `assign_manifest`, `handoff_manifest`, `complete_dock_delivery` | `launch_dfr_sortie`, `execute_bingo_fuel_rth`, `declare_tfr_airspace`, `handoff_overwatch_station` |
| `world_state_extensions()` | `ReservedEdgesExtension`, `ManifestsExtension` | `FlightPlansExtension`, `TfrExtension`, `OverwatchExtension` |
| `battery_thresholds()` | none | `[35]` (17.8) |
| `event_handlers()` | Manifest creation on Incident (14.1), reservation release (15.3, 15.4, 15.8, 15.10 `CMD_REJECTED`, 15.11 `HALTED`), Manifest_Route_Command record on approved D2 `ROUTE` (14.10), Manifest cancel on Incident_Cancel (24.4), compensation for `HALT_LATCHED` publish refusal (6.8) | Incident classification + station creation (16.1), Flight_Plan release (16.11, 16.12 incl. `HALTED`, `CMD_REJECTED`), `CMD_REJECTED` rollback (16.14), TFR close on Clear_Obstacle (17.5), station vacate on Incident_Cancel (24.5), `HALT_LATCHED` publish-refusal rollback (6.8) |
| `tickers()` | none; the SLA tracker's elapsed time is recomputed by the Dashboard hub's 1 Hz `tick` (D20 (n)) | Overwatch accumulation + completion (18.7, 18.8), 250 ms |
| `holding_unit` (optional attribute) | Custody_Unit of the Incident's Manifest | Overwatch_Station's assigned Unit |
| `dashboard_extension()` | Yard Control Tower theme, block-state layer, SLA tracker; no `control_labels` | Tactical Aviation theme, FL badges, TFR polygons, Bingo gauges, stopwatches, overwatch panel, disclaimer banner; `control_labels = {"sim.place_obstacle": "Inject DAA conflict"}` (D20 (b)) |
| `demo_scenarios()` | `d2_obstacle_failover`, `lwt_power_loss` from `yard_dispatcher/scenarios.py` (23.1, 23.2) | `d2_daa_failover`, `lwt_c2_failover`, `bingo_fuel_relief` from `drone_dfr_utm/scenarios.py` (23.3–23.5) |
| `scripted_fallback_policy()` | `YardScriptedFallbackPolicy`: assign + dispatch on a new Incident, lock + `handoff_manifest` on fault/offline/Stale/latch of the Custody_Unit, `complete_dock_delivery` on the matching `ROUTE_COMPLETE` (26.14) | `DfrScriptedFallbackPolicy`: first sortie at 150, TFR + failover handoff + relief at 300 and descent, planned relief at the 35% trigger, RTH of the outgoing Unit (26.14) |

Extensions receive a mutable **draft** only inside a World_State_Graph transaction; outside, they see the frozen snapshot. Extension state must be JSON-serializable through the extension's Pydantic model so snapshot round-trip (2.9) covers it.

### WorldStateGraph

Interface:

```python
class WorldStateGraph:
    def current(self) -> WorldSnapshot: ...                 # O(1), immutable
    async def submit(self, m: Mutation) -> MutationResult: ...
    def subscribe_changes(self) -> AsyncIterator[Change]: ...
    def subscribe_triggers(self) -> AsyncIterator[Trigger]: ...
```

Mutation kinds: `ApplyUnitMessage(msg, received_at)`, `ApplySectorAlert(msg, received_at)`, `MarkStale(unit_id)`, `ApplyApprovedAction(proposed, gate)`, `CompensatePublishFailure(action_id)`, `CompensateCmdRejected(unit_id, command_id)`, `CompensateHaltLatched(action_id)`, `ClearObstacle(edge_id, session)`, `RestoreUnit(unit_id, node, session)`, `SetHaltLatch(unit_ids, session)`, `ReleaseHaltLatch(unit_ids, session)`, `IncidentRetry(incident_id, session)`, `IncidentCancel(incident_id, reason, session)`, `SetIncidentStatus(incident_id, status, cause)`, `UpsertRecoveryPending(unit_id, causes)`, `RemoveRecoveryPending(unit_id)`, `MarkRecoveryTimeout(unit_id)`, `AppTick(key, now)`, `Reset()`.

`SetIncidentStatus` refuses to change an Incident that is `COMPLETE` or `CANCELLED` (1.13); it is the only mutation besides completion and cancellation that writes an Incident status. `SetHaltLatch` and `ReleaseHaltLatch` are the only mutations that touch a Halt_Latch apart from `Reset` (1.14, 25.17).

Each `Change` carries the committed `WorldSnapshot` and its `version`. Every subscriber has its own unbounded queue, so a subscriber sees every commit in order and none is coalesced. The Demo_Scenario_Runner relies on this to evaluate `wait_for` on each committed snapshot (22.5).

`Reset()` restores the canonical state of 12.7 (including no Recovery_Pending records and no Halt_Latch set) and clears the whole Incident map, including `COMPLETE` and `CANCELLED` Incidents (Incident history stays in the logs). This is stricter than "no Open_Incidents". Token totals and the `AgentMode` live in the CycleRunner, outside the snapshot, so a reset leaves them unchanged. It makes the Scenario_Incident the earliest-created Incident in any snapshot after a run's reset, so scenario predicates stay pure functions of the snapshot.

The reducer for unit messages (`world_state/reducer.py`) is a pure function `reduce(snapshot, msg, now) -> (snapshot', triggers, log)`. The actor calls it, then runs extension hooks on the same draft, then commits once. This gives Requirement 1.2 (all fields of one message applied in one update) and lets a property test compare the actor with an independent reference reducer.

Reducer rules (Requirement 1):

| Input | Precondition | Effect |
|---|---|---|
| Unknown Unit ID, Node, Sector, or Edge_ID | — | Log and discard; exception: `FAULT_OBSTACLE` from a known Unit with empty/undefined Edge_ID sets `FAULTED`, no lock (1.10) |
| Any message except `STATUS_OFFLINE` | `seq ≤ last_seq[unit]` | Discard (1.3) |
| Telemetry | Unit `OFFLINE` | Apply fields, set `AWAITING_RESTORE`, keep last known Node (10.6) |
| Telemetry | otherwise | Apply Node, Edge, status, battery, Flight_Level; clear Stale (1.9); set `last_telemetry_at = received_at` |
| `STATUS_OFFLINE` | — | Status `OFFLINE`; keep Node, Edge, battery, Flight_Level; `last_seq = None` (1.5) |
| `FAULT_OBSTACLE` | Edge known | Status `FAULTED`; `halted_edge = edge`; `far_node = other endpoint of edge than last Node`; keep Flight_Level; add lock reason `FAULT_OBSTACLE` if not locked (1.6) |
| `POSITION_LOST` | — | Status `AWAITING_RESTORE`; keep Node, Edge, Flight_Level; locks unchanged (1.11) |
| `NODE_REACHED` | — | `node = n`, `edge = None` |
| `ROUTE_COMPLETE` | — | Status `IDLE`; `last_route_complete = (command_id, node)` |
| `RECOVERED` | — | Status `IDLE`; `node = far_node`; clear `halted_edge` |
| `HALTED` | Status `OFFLINE` or `AWAITING_RESTORE` | Log only (1.12) |
| `HALTED` | otherwise | Apply `node`, `edge_id`, Flight_Level; clear `active_route`; if `edge_id` non-empty or Unit was `FAULTED`: status `FAULTED`, `halted_edge = edge_id or existing halted_edge`, `far_node` = other endpoint; else `IDLE`. Locks unchanged; trigger `HALTED` (1.12, 4.1) |
| `CMD_REJECTED` | command of an approved action | Log and trace; clear `active_route` if it matches; record `REJECTION(CMD_REJECTED)` in the Concerned_Incident's streak ledger; trigger `CMD_REJECTED`; app handlers release or roll back (15.10, 16.14); `RECOVER` command → RecoveryCoordinator ends auto recovery (10.13) |
| `CMD_REJECTED` | unknown command id | Log and trace only |
| `AUX_DONE` | — | Log and trace only |
| Sector alert | no Open_Incident for Sector | Create Incident `OPEN` with id `INC-{run}-{n}`, trigger, receipt time (1.7) |
| Sector alert | Open_Incident exists | Log Sector, trigger, receipt time as duplicate, no change (1.8) |

No reducer rule reads or writes `halt_latch` (1.14).

Unit_Status changes produced by telemetry are taken from the message, except the `OFFLINE → AWAITING_RESTORE` rule above. A Unit in `AWAITING_RESTORE` stays there until Restore_Unit, even if telemetry reports `IDLE`.

### PathPlanner

`exclusions(snapshot, unit_id, flight_level, band) -> Exclusions(nodes, edges)` builds the excluded sets (3.2, D17 (a)):

```python
def exclusions(s, unit_id, fl, band):
    start = s.units[unit_id].node
    nodes, edges = set(), set(s.locked_edges)
    for o in s.units.values():
        if o.unit_id == unit_id or not vertical_conflict(fl, o.flight_level_ft, band):
            continue
        for el in occupied(o):            # last known element for every status (rule 5.3)
            if is_edge(el): edges.add(el)
            elif el != start: nodes.add(el)
    return Exclusions(frozenset(nodes), frozenset(edges))
```

`occupied` and `vertical_conflict` are the same predicates the gate uses (Data Models), so planner and rule 5.3 cannot drift apart. The start Node is never excluded.

`plan(start, dest, excluded_nodes, excluded_edges) -> Route | None`:

1. Remove `excluded_nodes` (with their incident Edges) and `excluded_edges` from the Grid.
2. BFS from `dest` over the remaining graph to compute `dist[n]`. If `dest` itself is excluded, `dist` is empty.
3. If `dist[start]` is undefined, return `None` (caller returns `NO_ROUTE`, 3.4).
4. Walk from `start`: at each Node choose the lexicographically smallest neighbor `m` with `dist[m] = dist[n] − 1`.

Because Node names have fixed width and the comparison is position by position, the greedy walk yields the lexicographically first shortest Route (3.3). Complexity is O(16 + 24).

A Unit on an Edge occupies only that Edge, so its endpoints stay usable. A Unit stopped at a Node removes that Node, which also removes the Edges incident to it.

Checked examples:

| Case | Exclusions | Route | Req |
|---|---|---|---|
| unit1 A1→D2, no locks (unit1 at A1 is the start, unit2 at A4) | node A4 | A1, A2, B2, C2, D2 (A2 < B1 at the first tie) | 3.10 |
| unit2 A4→D2, B2_C2 locked, unit1 halted on B2_C2 (last Node B2) | edge B2_C2 | A4, A3, B3, C3, C2, D2 | 3.10 |
| unit2 A4→D2, unit1 `OFFLINE` at A2 | node A2 | A4, A3, B3, B2, C2, D2 | D17 (a) |
| unit2 A4→D2, unit1 `OFFLINE` on A2_B2 | edge A2_B2 | A4, A3, B3, B2, C2, D2 | D17 (a) |
| unit2 A4→D2, unit1 `OFFLINE` at B2 | node B2 | A4, A3, B3, C3, C2, D2 | D17 (a) |

App 2 example: `execute_bingo_fuel_rth(unit1, A1)` from D2 at FL150 while unit2 holds D2 at FL300 gives no exclusions at band 0 (150 and 300 are not in Vertical_Conflict), so the Route is D2, C2, B2, A2, A1.

### BasePolicyGate

```python
class BasePolicyGate(ABC):
    @final
    def validate_action(self, tool_call: ProposedAction, world_state: WorldSnapshot) -> ValidationResult:
        try:
            if tool_call.tool == "__halt__":             # E-Stop: core rules alone, hook never consulted (5.13)
                return self._decide_halt(tool_call, world_state)
            for rule in self._CORE_RULES:                # fixed order (5.10)
                outcome = rule(self, tool_call, world_state)
                if outcome.rejected:
                    return self._result(tool_call, outcome)
            outcome = self.check_domain_rules(tool_call, world_state)   # only if core passed (5.7)
            return self._result(tool_call, outcome)
        except Exception as exc:                          # 5.11
            return self._result(tool_call, Reject("GATE_ERROR", f"{type(exc).__name__}: {exc}"))

    def check_domain_rules(self, action, world_state) -> RuleOutcome:   # the only overridable hook
        return APPROVE
```

- The gate holds no mutable state and reads only the snapshot, the action, its constructor settings (Vertical_Conflict_Band), and the injected Clock (5.9).
- `__init_subclass__` raises `TypeError` if a subclass defines `validate_action`, any name in `_CORE_RULE_NAMES`, or `_result`. Boundary_Check enforces the same statically (20.4).
- `_result` builds a `ValidationResult` with exactly one reason code (`APPROVED` when approved), a non-empty message, `action_id`, and `action_digest` (5.1).
- `_decide_halt` (also `@final` and in `_CORE_RULE_NAMES`) approves `__halt__` when it was submitted with `origin=SYSTEM`, its arguments parse, and `unit_id` is a Unit in the snapshot; otherwise it rejects `INVALID_ACTION`. It reads no Unit_Status, Stale flag, Halt_Latch, battery, lock, reservation, Flight_Plan, TFR, or occupancy, and never calls `check_domain_rules` (5.13, 5.14). The `GATE_ERROR` fallback still applies, but `_decide_halt` has no data-dependent branch that can raise for a well-formed `HALT`.

Core rules for every action other than `HALT`, evaluated in this order:

| # | Code | Rejects when (Requirement) |
|---|---|---|
| 1 | `INVALID_ACTION` | Tool not registered (system actions only accepted with `origin=SYSTEM`); args fail the tool's schema; Unit, Node, or Edge_ID not in the snapshot; `dispatch_unit` destination not in A1–D4 or `lock_corridor_edge` edge not one of the 24 (3.5); a `ROUTE` command whose first waypoint ≠ the Unit's current Node or whose consecutive waypoints are not adjacent (5.6) |
| 2 | `HALT_LATCHED` | The action targets a Unit whose Halt_Latch is set: it would send `ROUTE`, `RECOVER` (including `__recover__` from 10.3 and Unit_Recover 25.5), or `AUX_ACTION` to that Unit, or names it in any Unit argument (`unit_id`, `to_unit`, `relief_unit`). `from_unit` / `outgoing_unit` are exempt (5.15) |
| 3 | `UNIT_UNAVAILABLE` | A `ROUTE` or `AUX_ACTION` target is not an Available_Unit (`IDLE`/`MOVING`, not Stale, no Halt_Latch); a `RECOVER` target is not `FAULTED` or is Stale. `from_unit` / `outgoing_unit` are exempt (5.4) |
| 4 | `BATTERY_LOW` | A `ROUTE` command whose final Node ∉ {A1, A4} targets a Unit with battery < 15; 15 passes (5.5, D9) |
| 5 | `EDGE_LOCKED` | A `ROUTE` contains a Locked_Edge; a `RECOVER` target's halted Edge is still locked (5.2) |
| 6 | `EDGE_CONFLICT` | A `ROUTE` Node or Edge is Occupied by another Unit in Vertical_Conflict with the commanded Flight_Level; a `RECOVER` far Node is Occupied by another Unit in Vertical_Conflict (5.3, D8) |

Rule 2 runs once per action over all targeted Units. Rules 3–6 run once per derived unit command, in command order; the first failing rule over all commands wins in the table order (5.10). Sector commands (`COMPLETE`, `PAD_STATE`) target no Unit, so only rule 1 applies to them.

### PTCBlockSignalingGate (App 1)

`check_domain_rules` evaluates, in order:

| Code | Tool | Rejects when |
|---|---|---|
| `INVALID_ACTION` | `assign_manifest`, `handoff_manifest`, `complete_dock_delivery` | Manifest id unknown, delivered, or cancelled; Sector has no undelivered Manifest (14.9) |
| `ALREADY_ASSIGNED` | `assign_manifest` | Manifest already has a Custody_Unit (14.3) |
| `HANDOFF_NOT_PERMITTED` | `handoff_manifest` | `from_unit` ≠ Custody_Unit, or `from_unit` is not `FAULTED`, not `OFFLINE`, not Stale, and has no Halt_Latch (14.4) |
| `BATTERY_HEAVY_MIN` | `assign_manifest`, `handoff_manifest` | HEAVY Manifest and receiving Unit battery < 30; 30 passes (15.5) |
| `BLOCK_RESERVED` | any tool with a `ROUTE` | Route contains an Edge in another Unit's Reserved_Edges (15.1) |
| `NOT_AT_DOCK` | `complete_dock_delivery` | `zone_id` ≠ D2, no Custody_Unit, Custody_Unit Node ≠ D2, no Manifest_Route_Command, or the Custody_Unit's `last_route_complete` is not `(Manifest_Route_Command, D2)` (14.8). A `ROUTE_COMPLETE` from before custody or for another command id never matches, because the record is keyed by the command id the Manifest stored after custody began |

Manifest_Route_Command lifecycle (14.10–14.12): an approved `ROUTE` with final Node D2 for the Custody_Unit of an undelivered Manifest stores its command id in the same transaction as the approval, so it is recorded before the publish. The command id is allocated at resolve time (`ProposedAction.command_ids`) and reused by the Command_Publisher, so the record and the published id are equal. An approved `handoff_manifest` clears the record in the same update that moves custody; its own derived `ROUTE` then records the new id. `dispatch_unit(u, D2)` from D2 yields the single-waypoint Route [D2] (Path_Planner returns one Node when start equals destination), which the Unit completes in place.

### UTMAirspacePolicyGate (App 2)

`check_domain_rules` evaluates, in order:

| Code | Tool | Rejects when |
|---|---|---|
| `FLIGHT_PLAN_REQUIRED` | `dispatch_unit` | Always in App 2 (16.9) |
| `INVALID_ACTION` | `handoff_overwatch_station` | No Open_Incident for `sector_id`, or `relief_unit == outgoing_unit` (18.1). Argument-range cases of 16.2, 16.7, and 17.4 are already rejected by the tool schemas under core rule 1. |
| `ROUTE_INVALID` | `launch_dfr_sortie` | Final Node is not the Sector Node of an Open_Incident (16.3) |
| `HANDOFF_NOT_PERMITTED` | `handoff_overwatch_station` | `outgoing_unit` ≠ station's assigned Unit (including none), or `outgoing_unit` is `AWAITING_RESTORE`, not Stale, and has no Halt_Latch (18.2) |
| `UNIT_UNAVAILABLE` | `handoff_overwatch_station` | `relief_unit` not an Available_Unit (18.3) |
| `BINGO_FUEL` | all except `execute_bingo_fuel_rth` | `unit_id` or `relief_unit` battery < 35; 35 passes; `outgoing_unit` exempt (17.7) |
| `TFR_ACTIVE` | `launch_dfr_sortie`, `execute_bingo_fuel_rth` | Route contains an Edge with an active TFR (17.6) |
| `ALTITUDE_CONFLICT` | `launch_dfr_sortie`, `execute_bingo_fuel_rth` | Route Node or Edge is in another Unit's Flight_Plan and the Flight_Levels are in Vertical_Conflict (17.1) |
| `RELIEF_NOT_ON_STATION` | `handoff_overwatch_station` | Planned relief (outgoing is an Available_Unit, so not latched) and relief is not `IDLE`, Airborne, at the Sector Node, at a Flight_Level not in Vertical_Conflict with the outgoing Unit's (18.4). A latched, `FAULTED`, `OFFLINE`, or Stale outgoing Unit is a failover and skips this rule |

`BINGO_FUEL`, `TFR_ACTIVE`, `ALTITUDE_CONFLICT` keep the relative order of 17.10. In practice `TFR_ACTIVE` is reached only if an Edge has an active TFR but is not locked, which cannot happen through the normal paths (D12); it remains as defense in depth.

### Tool catalog

| Tool | Args (schema) | Routing | Derived commands | Effects on approval |
|---|---|---|---|---|
| `get_world_state` | none | none | none | none; returns snapshot JSON (3.1) |
| `dispatch_unit` | `unit_id ∈ {unit1, unit2}`, `destination ∈ Nodes` | Path_Planner | `ROUTE` (no FL, `HOLD`); [D2] when already at D2 | App 1: replace Reserved_Edges (15.2); record Manifest_Route_Command if the Unit holds custody and the destination is D2 (14.10, 14.12) |
| `lock_corridor_edge` | `edge_id ∈ Edge_IDs` | none | none | Add lock `lock_corridor_edge` if not locked (3.7, 3.8) |
| `assign_manifest` | `manifest_id`, `unit_id` | none | none | Custody_Unit = `unit_id`; Incident `IN_PROGRESS` (14.2) |
| `handoff_manifest` | `manifest_id`, `from_unit`, `to_unit` | Path_Planner (`to_unit` → D2) | `ROUTE` for `to_unit` | Custody moves and Manifest_Route_Command cleared, then set to the derived `ROUTE` id, in one update (14.5, 14.11); Reserved_Edges(`to_unit`) replaced; handoff log with cause `FAULT_OBSTACLE`, `STATUS_OFFLINE`, Stale, or `HALT_LATCHED` (14.5) |
| `complete_dock_delivery` | `zone_id ∈ Nodes` | none | sector `COMPLETE` to D2 | Manifest delivered; elapsed, SLA MET/MISSED; Incident `COMPLETE` (14.7) |
| `launch_dfr_sortie` | `unit_id`, `flight_level_ft ∈ {150, 300}`, `route: list[Node]` (1–16 items) | supplied | `ROUTE` (route, FL, `HOLD`) | Flight_Plan replaced; first-sortie station assignment (16.5, 16.10) |
| `execute_bingo_fuel_rth` | `unit_id`, `vertiport_id ∈ {A1, A4}` | Path_Planner | `ROUTE` (FL = current or 300, `LAND`) | Flight_Plan replaced; station vacated + `STATION_VACATED` log if assigned (16.6, 16.8) |
| `declare_tfr_airspace` | `edge_id ∈ Edge_IDs`, `reason` (1–200 chars after strip, not whitespace-only) | none | none | TFR recorded + lock `TFR` if not locked; idempotent (17.2, 17.3) |
| `handoff_overwatch_station` | `sector_id`, `outgoing_unit`, `relief_unit` | none | none | Station = `relief_unit`; Incident `IN_PROGRESS`; handoff log with cause (18.5, 18.10) |

System actions (core-originated, `origin=SYSTEM`, not visible to the LLM or the Scripted_Fallback_Policy):

| Action | Command | Submitted by |
|---|---|---|
| `__recover__(unit_id)` | `RECOVER` | RecoveryCoordinator (10.3), ControlService for `unit.recover` (25.5) |
| `__halt__(unit_id)` | `HALT` | ControlService E-Stop fast path, one per Unit for `fleet.halt_all` (25.1, 25.2) |
| `__sector_complete__(sector)` | sector `COMPLETE` | App 2 completion (18.8), Incident_Cancel in both apps (24.6) |
| `__pad_state__(pad, state)` | `PAD_STATE` | SystemActionScheduler (8.9) |

All go through `validate_action` and the publisher (6.7). The Command_Publisher derives each command's Incident from the action, so `HALTED`, `ROUTE_COMPLETE`, and `CMD_REJECTED` can be mapped back to their Concerned_Incident.

No tool removes a lock (3.9). Only the `ClearObstacle` mutation, reachable only from the Dashboard Operator control, does.

### CommandPublisher

```python
class CommandPublisher:
    async def publish(self, action: ProposedAction, result: ValidationResult) -> PublishOutcome
```

Checks, in order; any failure logs `UNGATED_ACTION` and publishes nothing (6.1, 6.2, 6.5):

1. `result.approved` is true.
2. `result.action_id == action.action_id`.
3. `result.action_digest == sha256(canonical_json(action.tool, action.args, action.commands))`.
4. `action.action_id` not in `published_ids`.

Then, under `publish_lock`, for each derived command:

5. If the command is a unit command other than `HALT` and `world.current().units[unit].halt_latch` is set, publish nothing for the action, log the action id with `HALT_LATCHED`, return `HALT_LATCHED`, and submit `CompensateHaltLatched(action_id)` so App 1 releases the Unit's Reserved_Edges and App 2 applies the 16.13 rollback (6.8). The check and the enqueue have no `await` between them.
6. Use the `command_id` that the ActionResolver allocated as `f"{run_id}-{counter:06d}"` (unique per run, 6.4; part of the digest), serialize with the codec, publish at QoS 1, and record `command_id → (action_id, incident_id)`.

If the transport reports the Broker is down, discard (no queue), log the action id, and return `PUBLISH_FAILED` (6.6). `published_ids` gets the action id before the first publish attempt, so a retry of the same approval is refused.

`CommandPublisher` is the only holder of a `MqttTransport` reference with publish rights in the Core_Engine. Other components receive a `SubscribeOnlyTransport` view.

### MessageCodec

```python
class MessageCodec:
    def parse(self, topic: str, payload: bytes) -> TypedMessage | CodecError
    def serialize(self, topic: str, message: TypedMessage) -> bytes | CodecError
```

Parse pipeline (2.2–2.4): size ≤ 4,096 bytes → UTF-8 JSON → topic pattern match and `{id}`/`{zone}` segment check → `schema` field lookup in the registry for that topic kind → `jsonschema` validation (draft 2020-12, `additionalProperties: false`) → payload identifier equals topic segment → Pydantic model. `CodecError(topic, field_or_failure_type, detail)`.

Serialize (2.6, 2.7): Pydantic `model_dump(mode="json", exclude_none=False)` → schema validation → compact JSON (`separators=(",", ":")`, sorted keys). Equality for round trip is Pydantic model equality.

### MQTT topics and schemas

| Topic | Direction | QoS | Schema id | Notes |
|---|---|---|---|---|
| `fleet/units/{id}/telemetry` | Unit → Core | 0 | `boneyard/telemetry/v1` | 1 Hz |
| `fleet/units/{id}/event` | Unit → Core | 1 | `boneyard/event/v1` | includes Last Will |
| `fleet/units/{id}/cmd` | Core → Unit | 1 | `boneyard/unit-cmd/v1` | only CommandPublisher |
| `fleet/sectors/{zone}/alert` | Wayside → Core | 1 | `boneyard/sector-alert/v1` | `{zone}` = D2 only |
| `fleet/sectors/{zone}/cmd` | Core → Wayside / Pad | 1 | `boneyard/sector-cmd/v1` | `{zone}` ∈ {D2, A1, A4} |

`{id}` ∈ {`unit1`, `unit2`}. No message is retained. Every payload carries `"schema"` (2.1).

Common definitions (`schemas/defs.v1.json`): `NodeName` = enum A1…D4; `EdgeId` = enum of the 24 IDs; `UnitId` = enum unit1, unit2; `FlightLevel` = integer 0–10,000 or null; `CommandId` = string 1–64 chars `^[A-Za-z0-9-]+$`.

**Telemetry** (`boneyard/telemetry/v1`, required: all fields; 7.7, 2.11):

```json
{"schema":"boneyard/telemetry/v1","unit_id":"unit1","seq":42,"ts_ms":183020,
 "node":"B2","edge_id":"B2_C2","status":"MOVING","battery_pct":87,"flight_level_ft":150}
```

`edge_id` is `""` when stopped at a Node. `ts_ms` is device uptime in ms (no wall clock on ESP32); the Core_Engine uses its own receipt time for staleness. `status` ∈ {`IDLE`, `MOVING`, `FAULTED`} from devices (the Core derives `OFFLINE` and `AWAITING_RESTORE`).

**Event** (`boneyard/event/v1`, `oneOf` discriminated by `type`):

| `type` | Extra fields | Sender |
|---|---|---|
| `NODE_REACHED` | `node` | firmware, sim, bridge |
| `ROUTE_COMPLETE` | `command_id`, `node` | firmware, sim, bridge |
| `FAULT_OBSTACLE` | `edge_id` (any string, including `""` and IDs outside the Grid, so the reducer can apply 1.10; D20 (g)), `node`, `flight_level_ft`, `cause` ∈ {`TOF_OBSTACLE`, `TOF_ERROR`, `LINE_LOST`, `SIM_OBSTACLE`, `MAV_COLLISION`, `MAV_DISTANCE`} | all |
| `CMD_REJECTED` | `command_id`, `reason` ∈ {`SCHEMA`, `NOT_AT_START`, `NOT_ADJACENT`, `BUSY`, `UNIT_FAULTED`, `NOT_FAULTED`, `UNSUPPORTED_PATTERN`, `NO_FLIGHT_LEVEL`, `POSITION_LOST`, `MAV_NACK`} | all |
| `RECOVERED` | `node` | all |
| `HALTED` | `command_id` (of the `HALT`), `node` (last Node reached), `edge_id` (`""` when stopped at a Node), `flight_level_ft` | firmware, sim, bridge (7.14, 9.20) |
| `AUX_DONE` | `command_id` | firmware, sim (retained in contract for `AUX_ACTION`, 7.8) |
| `POSITION_LOST` | none | bridge |
| `STATUS_OFFLINE` | `lwt: true\|false`; `seq` and `ts_ms` are `null` | Last Will (all), bridge heartbeat loss (9.13) |

Examples:

```json
{"schema":"boneyard/event/v1","unit_id":"unit1","seq":57,"ts_ms":191440,"type":"FAULT_OBSTACLE",
 "edge_id":"B2_C2","node":"B2","flight_level_ft":150,"cause":"TOF_OBSTACLE"}
{"schema":"boneyard/event/v1","unit_id":"unit2","seq":88,"ts_ms":240100,"type":"ROUTE_COMPLETE",
 "command_id":"r7f3a91c2-000014","node":"D2"}
{"schema":"boneyard/event/v1","unit_id":"unit1","seq":null,"ts_ms":null,"type":"STATUS_OFFLINE","lwt":true}
{"schema":"boneyard/event/v1","unit_id":"unit2","seq":12,"ts_ms":5100,"type":"CMD_REJECTED",
 "command_id":"r7f3a91c2-000009","reason":"BUSY"}
{"schema":"boneyard/event/v1","unit_id":"unit2","seq":31,"ts_ms":96020,"type":"HALTED",
 "command_id":"r7f3a91c2-000040","node":"B3","edge_id":"B3_C3","flight_level_ft":300}
{"schema":"boneyard/event/v1","unit_id":"unit1","seq":64,"ts_ms":201310,"type":"HALTED",
 "command_id":"r7f3a91c2-000041","node":"A2","edge_id":"","flight_level_ft":null}
{"schema":"boneyard/event/v1","unit_id":"unit2","seq":32,"ts_ms":97100,"type":"CMD_REJECTED",
 "command_id":"r7f3a91c2-000044","reason":"UNIT_FAULTED"}
```

Cause and reason fields: `FAULT_OBSTACLE.cause` names the reflex source (ToF, line loss, simulator obstacle, MAVLink collision or distance). A `HALT` never produces `FAULT_OBSTACLE` (7.16), so `HALTED` carries no `cause`; its `command_id` identifies the E-Stop, and the Core_Engine records the Operator session against that id for the trace (25.8). `CMD_REJECTED.reason` `UNIT_FAULTED` is the required reason for any command other than `RECOVER` and `HALT` while `FAULTED` (7.5). The HALTED-on-Edge example above makes unit2 `FAULTED` with no Locked_Edge (D18 B); the at-Node example leaves unit1 `IDLE`.

The Last Will payload is static (fixed at connect), so it carries no sequence number; Requirement 1.3 exempts it from sequence checks.

**Unit command** (`boneyard/unit-cmd/v1`, `oneOf` by `cmd`):

| `cmd` | Fields |
|---|---|
| `ROUTE` | `waypoints: NodeName[1..16]`, `flight_level_ft?: FlightLevel` (absent = ground), `end_action: HOLD\|LAND` (default `HOLD`) |
| `HALT` | none; accepted in every Unit_Status (7.14) |
| `RECOVER` | none |
| `AUX_ACTION` | `pattern ∈ {BEACON, STROBE, SOS}` in schema enum v1; firmware support list may be narrower (7.11) |

```json
{"schema":"boneyard/unit-cmd/v1","unit_id":"unit2","command_id":"r7f3a91c2-000015","cmd":"ROUTE",
 "waypoints":["A4","A3","B3","C3","C2","D2"],"flight_level_ft":300,"end_action":"HOLD"}
{"schema":"boneyard/unit-cmd/v1","unit_id":"unit2","command_id":"r7f3a91c2-000016","cmd":"ROUTE",
 "waypoints":["D2"],"flight_level_ft":150,"end_action":"HOLD"}
{"schema":"boneyard/unit-cmd/v1","unit_id":"unit1","command_id":"r7f3a91c2-000021","cmd":"RECOVER"}
{"schema":"boneyard/unit-cmd/v1","unit_id":"unit2","command_id":"r7f3a91c2-000040","cmd":"HALT"}
```

Waypoint count is capped at 16 (the longest simple path on the Grid has 16 Nodes). Because AUX patterns are enumerated in the schema, an unsupported pattern can only arise when a device supports fewer patterns than the schema lists; the firmware then publishes `CMD_REJECTED` `UNSUPPORTED_PATTERN`.

**Sector alert** (`boneyard/sector-alert/v1`):

```json
{"schema":"boneyard/sector-alert/v1","sector":"D2","trigger":"LONG","ts_ms":71234}
```

**Sector command** (`boneyard/sector-cmd/v1`, `oneOf` by `cmd`):

```json
{"schema":"boneyard/sector-cmd/v1","sector":"D2","command_id":"r7f3a91c2-000030","cmd":"COMPLETE"}
{"schema":"boneyard/sector-cmd/v1","sector":"A1","command_id":"r7f3a91c2-000031","cmd":"PAD_STATE","state":"INBOUND"}
```

`COMPLETE` is valid only for `sector = D2`; `PAD_STATE` only for A1 or A4 (schema `if/then`).

### Dashboard server and ui_components

WebSocket endpoint `/ws` in `ui_components/server.py`. All messages are JSON objects with a `type` field. Message models live in `ui_components/protocol.py`.

Server → client: `hello` (app name, Run_Mode, aliases, theme URL, panel modules, `demo_scenarios` catalogue, current `scenario_status`, current `engine_status`), `snapshot` (full view model plus the same `demo_scenarios`, `scenario_status`, and `engine_status`), `delta` (changed view-model paths), `trace` (model text, Tool_Call, Validation_Result, `HALT` entries with Unit, Operator session, and command id, Recovery_Pending changes, in emission order), `control_result` (accepted or rejected with reason), `scenario_status` (runner state, 22.14), `engine_status` (`agent_mode` `LLM` or `SCRIPTED_FALLBACK`, `reason`, and in `LLM` mode `llm_provider` and `llm_model` (Requirement 30.4), broadcast to every session on change, 26.11), `tick` (Core Clock values for stopwatches, 1 Hz).

Client → server controls (the allow-list, 11.7, 12.4):

| `type` | Args | Allowed in | Handler in `ControlService` |
|---|---|---|---|
| `auth` | `token` | HARDWARE (first message; a handshake, not a control) | session auth |
| `op.clear_obstacle` | `edge_id` | SIM, HARDWARE | `ClearObstacle` (10.1, 10.2; in SIM also removes a placed obstacle) |
| `op.restore_unit` | `unit_id`, `node` | SIM, HARDWARE | `RestoreUnit` (10.7, 10.8) |
| `sim.trigger_alert` | `trigger ∈ {SHORT, LONG}` | SIM | `TriggerAlert` |
| `sim.place_obstacle` | `edge_id` | SIM | `PlaceObstacle` |
| `sim.kill_unit` | `unit_id` | SIM | `Kill` |
| `sim.reconnect_unit` | `unit_id` | SIM | `Reconnect` (Requirement 34; not a Scenario_Action) |
| `sim.set_battery` | `unit_id`, `level: int 0..100` | SIM | `SetBattery` |
| `sim.reset` | none | SIM | `Reset` (origin `JUDGE`, cancels a running scenario first) |
| `sim.run_scenario` | `scenario_id: str` | SIM | runner `start` (22.3, 22.4) |
| `sim.cancel_scenario` | none | SIM | runner `cancel` (22.11, 22.12) |
| `incident.retry` | `incident_id` | SIM, HARDWARE | `IncidentRetry` (24.1, 24.2) |
| `incident.cancel` | `incident_id`, `reason` (1–200 chars, not whitespace-only) | SIM, HARDWARE | `IncidentCancel` (24.3–24.7) |
| `unit.halt` | `unit_id` | SIM, HARDWARE; rate-limit exempt | E-Stop fast path (25.1, 25.3) |
| `fleet.halt_all` | none | SIM, HARDWARE; rate-limit exempt | E-Stop fast path, both Units (25.2) |
| `unit.recover` | `unit_id` | SIM, HARDWARE | `__recover__` through the gate (25.5) |
| `unit.release` | `unit_id` | SIM, HARDWARE | `ReleaseHaltLatch` + `UNIT_RELEASED` trigger (25.10, 25.12) |
| `fleet.release_all` | none | SIM, HARDWARE | `ReleaseHaltLatch` for every latched Unit; no-op when none (25.11) |

Allow-list per Run_Mode (11.7):

| Run_Mode | Control_Allow_List |
|---|---|
| `SIM` | `op.clear_obstacle`, `op.restore_unit`, `sim.trigger_alert`, `sim.place_obstacle`, `sim.kill_unit`, `sim.reconnect_unit`, `sim.set_battery`, `sim.reset`, `sim.run_scenario`, `sim.cancel_scenario`, `incident.retry`, `incident.cancel`, `unit.halt`, `fleet.halt_all`, `unit.recover`, `unit.release`, `fleet.release_all` |
| `HARDWARE` | `op.clear_obstacle`, `op.restore_unit`, `incident.retry`, `incident.cancel`, `unit.halt`, `fleet.halt_all`, `unit.recover`, `unit.release`, `fleet.release_all`, all requiring the operator token (11.6, 24.9, 25.7, 25.13) |

Control handling has a rate-limit stage followed by two validation stages, so a known control with bad arguments is distinguishable from an unknown message:

0. **Rate limit (26.12, 26.13).** If `type` is the string `unit.halt` or `fleet.halt_all`, skip this stage and do not count the message. Otherwise `SessionRateLimiter.admit(session, now)` counts the message in the session's sliding 1 s window (a deque of Clock times); if the session already has Control_Rate_Limit counted messages in the preceding 1 s, reject `RATE_LIMITED`. Every non-E_Stop message counts, including malformed, unauthorized, rejected, and rate-limited ones, and including `auth`, `unit.release`, and `fleet.release_all` (25.14), so a flood of bad messages is throttled too (Open Item 17).
1. Read `type`. If the message is not a JSON object, has no string `type`, or `type` is not in the table → reject `NOT_ALLOWED`. If `type` is a `sim.*` control and the Run_Mode is `HARDWARE` → reject `SIM_DISABLED` (11.5). If the session in `HARDWARE` mode has not authenticated (constant-time `hmac.compare_digest` against `BONEYARD_OPERATOR_TOKEN`) → reject `UNAUTHORIZED` (11.6). E_Stop controls are still subject to this stage.
2. Parse the arguments with the control's Pydantic model, then run the `ControlService` validation (unknown Edge_ID, Node, Unit, or Incident; battery not an integer 0–100; kill of a killed Unit; Restore_Unit on a Unit not `AWAITING_RESTORE` or onto an Occupied Node; Clear_Obstacle on an Edge that is neither locked nor holding a placed obstacle; missing, non-string, or unregistered `scenario_id`; `incident.retry` on an Incident not `NEEDS_OPERATOR`/`AGENT_TIMEOUT`; `incident.cancel` on a terminal Incident or with an invalid reason; `unit.release` on an unlatched Unit) → reject `BAD_ARGUMENT` with a message naming the argument (10.2, 10.8, 12.8, 22.4, 24.2, 24.7, 25.3, 25.12).

Every rejection leaves the World_State_Graph, the simulator, and the runner unchanged, executes no Tool_Call or command, and returns a `control_result` to the sending session only, within 500 ms (13.9). The `control_result` echoes the rejected control. A `unit.recover` that passes stage 2 but is rejected by the gate returns the gate's reason code (`HALT_LATCHED`, `EDGE_LOCKED`, `EDGE_CONFLICT`, `UNIT_UNAVAILABLE`) and message (25.5).

Examples:

```json
{"type":"sim.run_scenario","scenario_id":"d2_daa_failover"}
{"type":"sim.cancel_scenario"}

{"type":"control_result","accepted":true,"control":{"type":"sim.run_scenario","scenario_id":"d2_daa_failover"},
 "reason_code":"ACCEPTED","message":"Scenario d2_daa_failover started"}
{"type":"control_result","accepted":true,"control":{"type":"sim.cancel_scenario"},"reason_code":"ACCEPTED",
 "message":"No scenario running","scenario_status":{"scenario_id":"d2_daa_failover",
 "title":"DFR Sortie & DAA Conflict Failover","status":"COMPLETED","step_index":4,"total_steps":4,
 "step_label":"Wait for overwatch to complete"}}
{"type":"control_result","accepted":false,"control":{"type":"sim.run_scenario","scenario_id":"nope"},
 "reason_code":"BAD_ARGUMENT","message":"scenario_id 'nope' is not a registered Demo_Scenario_Spec"}
{"type":"control_result","accepted":false,"control":{"type":"sim.run_scenario","scenario_id":42},
 "reason_code":"BAD_ARGUMENT","message":"scenario_id must be a string"}
{"type":"control_result","accepted":false,"control":{"type":"sim.cancel_scenario"},
 "reason_code":"SIM_DISABLED","message":"Simulator controls are disabled in HARDWARE mode"}

{"type":"fleet.halt_all"}
{"type":"unit.release","unit_id":"unit2"}
{"type":"incident.cancel","incident_id":"INC-r7f3a91c2-1","reason":"Dock blocked by maintenance crew"}
{"type":"control_result","accepted":false,"control":{"type":"unit.release","unit_id":"unit1"},
 "reason_code":"BAD_ARGUMENT","message":"unit1 has no Halt_Latch set"}
{"type":"control_result","accepted":false,"control":{"type":"incident.retry","incident_id":"INC-r7f3a91c2-1"},
 "reason_code":"BAD_ARGUMENT","message":"INC-r7f3a91c2-1 is IN_PROGRESS; retry needs NEEDS_OPERATOR or AGENT_TIMEOUT"}
{"type":"control_result","accepted":false,"control":{"type":"unit.recover","unit_id":"unit2"},
 "reason_code":"HALT_LATCHED","message":"unit2 is halt-latched; release it first"}
{"type":"control_result","accepted":false,"control":{"type":"sim.set_battery","unit_id":"unit1","level":50},
 "reason_code":"RATE_LIMITED","message":"More than 10 controls in 1 s from this session"}
{"type":"engine_status","engine_status":{"agent_mode":"SCRIPTED_FALLBACK","reason":"NO_LLM_CONFIGURED"}}

{"type":"scenario_status","scenario_status":{"scenario_id":"d2_daa_failover",
 "title":"DFR Sortie & DAA Conflict Failover","status":"RUNNING","step_index":3,"total_steps":4,
 "step_label":"Injecting DAA conflict on B2_C2"}}
{"type":"scenario_status","scenario_status":{"scenario_id":"lwt_power_loss","title":"LWT Power-Loss Failover",
 "status":"FAILED","step_index":4,"total_steps":4,"step_label":"Wait for delivery to complete",
 "error":"Step 4 'Wait for delivery to complete': Scenario_Incident entered NEEDS_OPERATOR"}}

{"type":"hello","app":"Drone_DFR_UTM","run_mode":"SIM","aliases":{"unit1":"DFR-Scout-01","unit2":"DFR-Relief-02"},
 "theme_url":"/app/theme.css","panels":["/app/panels.js"],
 "demo_scenarios":[
   {"id":"d2_daa_failover","title":"DFR Sortie & DAA Conflict Failover","description":"..."},
   {"id":"lwt_c2_failover","title":"C2-Link Loss (LWT) Overwatch Failover","description":"..."},
   {"id":"bingo_fuel_relief","title":"Bingo-Fuel Planned Relief","description":"..."}],
 "scenario_status":{"scenario_id":null,"title":null,"status":"IDLE","step_index":0,"total_steps":0,"step_label":""}}
```

`scenario_status.error` is present only when `status` is `FAILED`. When `IDLE`, `scenario_id` and `title` are null, `step_index` and `total_steps` are 0, and `step_label` is empty. The catalogue is listed in registration order (22.13) and is sent in both Run_Modes; the browser shows the Demo Scenarios area only in `SIM`.

#### by-judge-bar (Judge_Control_Bar web component)

`ui_components/web/src/by-judge-bar.ts` is a Lit element rendered only when `hello.run_mode == "SIM"` (13.6). It renders the alert, obstacle, Clear_Obstacle, kill, Restore_Unit, battery, and reset controls, Incident_Retry and Incident_Cancel for Incidents in the statuses of 24.10, and Unit_Recover for `FAULTED` Units (12.4), and a Demo Scenarios area (13.10–13.12). The E_Stop and Release controls are not in the Judge_Control_Bar; `by-estop-bar` shows them in both Run_Modes (25.6, 25.15, 25.16).

- **Launch controls**: one button per catalogue entry, in catalogue order, labelled with `title` and with `description` as secondary text. Clicking sends `{"type":"sim.run_scenario","scenario_id":id}`. The component holds no scenario IDs or labels of its own; it renders only what `hello` or `snapshot` delivered (13.10). Launch buttons stay enabled while a run is `RUNNING`, because a new `sim.run_scenario` cancels and replaces the running run (22.11).
- **Running state**: while `status == "RUNNING"`, a Stop button sends `{"type":"sim.cancel_scenario"}`, and a progress pill reads `Step {step_index}/{total_steps}: {step_label}`, for example `Step 3/4: Injecting DAA conflict on B2_C2`. The pill re-renders on each `scenario_status` message; Lit's reactive update renders in the next microtask, well inside the 500 ms budget (13.11).
- **Final state**: for `COMPLETED`, `CANCELLED`, or `FAILED`, the area shows a status chip with the scenario title: `COMPLETED` in green, `CANCELLED` in neutral grey, `FAILED` in red followed by the `error` text. The chip stays until the next `scenario_status` with `RUNNING` arrives (13.12). `IDLE` shows no chip.
- **Disabled state**: while the disconnected indicator of 13.8 is shown, every launch control and the Stop control are disabled (`disabled` attribute plus `aria-disabled`), and the last status is shown marked "not live" (13.12).
- **Rejections**: a `control_result` with `accepted:false` for a scenario control shows the reason code and message beside the Demo Scenarios area (13.9).

App themes style the component through CSS custom properties (`--by-ok`, `--by-warn`, `--by-fail`, `--by-muted`), so neither app edits core web code (13.5).

#### View models and app UI registration

View models are computed in Python (`ui_components/viewmodels.py` plus each app's `viewmodels.py`) from the snapshot and the Core Clock:

- Map pane: 16 Nodes, 24 Edges, Unit icons with alias, Unit_Status, Stale flag, battery, Flight_Level (when not null), "HALT LATCHED" badge while the Halt_Latch is set (25.15), Recovery_Pending badge with blocking causes and `RECOVERY_TIMEOUT` marker (10.10), last `RECOVER` rejection (10.13), Locked_Edges red, every Open_Incident with status and, for `AGENT_TIMEOUT`, its Agent_Timeout_Cause (13.1, 4.12).
- Operator controls (computed server-side, rendered by `by-estop-bar`, `by-incident-controls`, `by-recovery-pending`): E-Stop and per-Unit halt always present (25.6); Unit_Recover per `FAULTED` Unit (25.6); Release per latched Unit (25.15); "Release all" from an accepted `fleet.halt_all` until no latch is set (25.16); Incident_Cancel (with reason entry) per Open_Incident and Incident_Retry per `NEEDS_OPERATOR`/`AGENT_TIMEOUT` Incident (24.10); for a `RECOVERY_TIMEOUT` Recovery_Pending, Restore_Unit for a blocking Unit that is `OFFLINE` or `AWAITING_RESTORE` (enabled only in `AWAITING_RESTORE`), `unit.halt` for the blocker, Incident_Cancel for the faulted Unit's Concerned_Incident, and `unit.release` for the faulted Unit when `HALT_LATCHED` is a cause (10.11, 10.17). All are shown in both Run_Modes and disabled while disconnected (13.13); the E-Stop controls are disabled only then (25.6).
- Banners (`by-banner`): "Simulation" in SIM (13.6), disconnected (13.8), "Scripted fallback active" while `engine_status.agent_mode == SCRIPTED_FALLBACK` (26.11), App 2 disclaimer (19.8). The E-Stop bar and banners sit in a fixed header so they are visible without scrolling on every view (25.6).
- App 1: block state per Edge `locked > reserved > free` → red, cyan, emerald (15.6); SLA tracker rows (15.7).
- App 2: `flight_level_badge(fl)` → `GND` for null, else `FL{fl}` (19.1); TFR polygons with full reason (19.2); `bingo(b) = b < 35` (19.3); `mmss(s) = f"{s // 60:02d}:{s % 60:02d}"` with minutes past 59 (19.4); response stopwatch frozen at first Overwatch_Established, or at the cancellation's Clock time when cancelled before any overwatch (19.5, 19.6, 19.9); overwatch panel for Open_Incidents (19.7); disclaimer banner fixed at top of every view in both modes (19.8).

The browser renders strings it is given and computes no safety-relevant value. Changes are pushed within 100 ms of commit (budget 500 ms, 13.2). On reconnect the client replaces all map values with the `snapshot` message (13.7). On disconnect the client shows a disconnected indicator within 5 s, disables controls, marks values "not live", and retries every 2 s, capped at 5 s (13.8).

Apps register their UI without editing core files (13.5): `DashboardExtension(theme_css=Path, panels=[PanelSpec(tag="by-sla-tracker", module="ui/dist/panels.js", slot="right")], viewmodel=callable, control_labels={...})`. The server mounts the app's `ui/dist` under `/app/` and lists panel modules and `control_labels` in `hello`. Each panel module exports `panels = [{tag, slot}]` with `slot` `left`, `right`, or `header`, and the shell places each custom element in that slot (D20 (k)).

### ControlService and Operator controls

`core_engine/operator/controls.py` holds one handler per control. All handlers except the E-Stop fast path run under the control lock. Every handler returns a `ControlResult` and logs the Operator session, the control, and the Clock time.

| Control | Handler behavior | Req |
|---|---|---|
| `incident.retry(id)` | Validate status `NEEDS_OPERATOR`/`AGENT_TIMEOUT`; commit `IncidentRetry`: status `IN_PROGRESS` if the Incident has a Holding_Unit, else `OPEN`, and `RETRY` in the streak ledger (streak 0), in one update; log session, id, previous status, Clock; enqueue a `RETRY` trigger (cycle within 1 s, subject to 26.10) | 24.1, 24.2 |
| `incident.cancel(id, reason)` | Validate Open_Incident and reason; `CycleRunner.cancel_for_incident(id)` drops that cycle's pending Tool_Calls; commit `IncidentCancel` (status `CANCELLED`, reason, session, Clock, plus app effects of 24.4/24.5) in one update; within 1 s submit `__sector_complete__(D2)` through the gate. No Unit command; Unit_Status, Node, Edge, Flight_Level unchanged | 24.3–24.7 |
| `unit.halt(u)` / `fleet.halt_all()` | Fast path (no control lock, no rate limit): commit `SetHaltLatch([u])`, then for each Unit submit `__halt__(u)` to the gate and publish under `publish_lock`, target ≤ 200 ms from receipt. Does not wait for a running reasoning cycle. Trace entry with Unit, session, command id | 25.1, 25.2, 25.8, 25.9 |
| `unit.recover(u)` | Within 1 s submit `__recover__(u)`; validated like 10.3 (latch, `FAULTED`, not Stale, Edge unlocked, far Node free); approved → publish; rejected → reason code to the session | 25.5 |
| `unit.release(u)` | Validate latch set; commit `ReleaseHaltLatch([u])` (and remove `HALT_LATCHED` from u's Recovery_Pending in the same update, 10.16); no command; log; enqueue `UNIT_RELEASED` | 25.10, 25.12 |
| `fleet.release_all()` | Commit `ReleaseHaltLatch(latched)` in one update; one `UNIT_RELEASED` per released Unit; with no latch set, accept and change nothing | 25.11 |

`HALT` for a Unit that is `OFFLINE` is still approved and published (5.13); with clean sessions the Broker does not keep it for the absent Unit (Open Item 15). The Halt_Latch is what blocks later commands.

### RecoveryCoordinator

`core_engine/recovery.py` implements Requirements 10.3 and 10.9–10.17 as a small per-Unit state machine fed by `ClearObstacle` commits and by every later change.

```mermaid
stateDiagram-v2
  [*] --> None
  None --> Armed: ClearObstacle removed the halted Edge of a FAULTED Unit
  Armed --> Submit: far Node free of Vertical_Conflict Units and no Halt_Latch
  Armed --> Pending: far Node blocked or Halt_Latch set (UpsertRecoveryPending, causes)
  Pending --> Pending: blocker status changes (record kept equal, 10.10)
  Pending --> Pending: Recovery_Wait_Timeout on Clock (MarkRecoveryTimeout, 10.11)
  Pending --> Pending: Unit_Release (remove HALT_LATCHED cause, 10.16)
  Pending --> Submit: all causes cleared
  Submit --> None: RECOVER approved and handed to the publisher (RemoveRecoveryPending, 10.12)
  Submit --> Armed: gate rejects (for example Stale) and no record exists; retry on next change of that Unit
  Submit --> Pending: gate rejects and a record exists; record kept until an approved RECOVER (10.12)
  Armed --> None: Unit OFFLINE, reset, or CMD_REJECTED for RECOVER (10.12, 10.13)
  Pending --> None: Unit OFFLINE or reset (10.12)
```

- The decision at `ClearObstacle` is taken inside the same mutation, against the snapshot that removed the lock: blocked far Node (another Unit Occupies it in Vertical_Conflict with the faulted Unit's Flight_Level) or latched Unit → `UpsertRecoveryPending`; otherwise `Submit`. A blocked far Node also enqueues `RECOVERY_BLOCKED` (10.9); a latch alone does not (10.15).
- The record holds `blocking_unit`, `far_node`, `blocking_status` (kept equal to the blocker's current Unit_Status, 10.10), `halt_latched`, `since`, and `timed_out`. The Dashboard shows it within 500 ms of each change (10.10).
- A `RECOVER` is never submitted while the far Node is blocked or the latch is set (10.3, 10.15).
- A `CMD_REJECTED` for a `RECOVER` disarms the Unit for the current fault, records `last_recover_rejection` for the badge, and leaves Unit_Recover available (10.13).
- A Unit made `FAULTED` by `HALT` on an Edge has no Locked_Edge, so Clear_Obstacle does not apply; it is recovered only by Unit_Recover (D18 B).

### VirtualHardwareSimulator

Package `virtual_hardware`, runs in the Core_Engine process in SIM mode, but talks to the Broker through its own `MqttTransport` clients (one per `unit1`, `unit2`, Wayside_Node, configured pads), each with its Last Will and a 5 s keepalive (2.10, 12.1). It does not touch the World_State_Graph.

- `SimUnit` implements the same state machine as `unit_core` (see Unit firmware) in Python: command validation, `IDLE/MOVING/FAULTED`, telemetry at 1 Hz, Flight_Level reporting, one Edge per step interval (default 2 s, 0.5–10 s) (12.2, 12.3).
- Obstacles: `placed_obstacles: set[EdgeId]`. A Unit entering an Edge with an obstacle, or on an Edge when an obstacle is placed, halts mid-Edge and publishes `FAULT_OBSTACLE` cause `SIM_OBSTACLE` (12.5).
- Kill: stop the Unit, stop telemetry, call `transport.abort()`, which closes the TCP socket without DISCONNECT so the Broker publishes the Last Will (12.6).
- Battery: Judge-set level appears in the next telemetry (12.10); Airborne Units drain `Airborne_Drain` per step, floor 0 (12.11).
- `SimWayside`: same `wayside_core` behavior; Judge `sim.trigger_alert` publishes an alert as if the button had been pressed `SHORT` or `LONG` (subject to the red-LED rule).
- `HALT`: same `unit_core` rules as the firmware (7.14–7.17): stop at once in the current step, discard waypoints, publish `HALTED`; `IDLE` at a Node, `FAULTED` halted mid-Edge (no `FAULT_OBSTACLE`), stays `FAULTED` if already faulted.
- Reset: cancels the running Foreman cycle (cycle runner discards pending tool calls), clears obstacles, reconnects killed Units, and submits a `Reset` mutation that restores the canonical state of 12.7 (no Recovery_Pending, no Halt_Latch), all within 2 s. The CycleRunner keeps the run token total and the `AgentMode`. `ControlService` runs the reset with an origin: a Judge reset (`JUDGE`) first cancels a running scenario (22.11); the runner's own step-1 reset (`RUNNER`) does not (22.3).
- The simulator's control methods are called only by `ControlService`, never directly by the runner or the Dashboard server.

### Demo_Scenario_Runner

Package `core_engine.scenarios` (Requirements 22, D17). The runner plays one Demo_Scenario_Spec at a time in the Core_Engine event loop. It reads World_State_Graph changes and calls one port. It holds no MQTT client, no Command_Publisher reference, no Foreman reference, and no tool registry.

#### Models

```python
# core_engine/scenarios/actions.py
@dataclass(frozen=True) class Reset: pass
@dataclass(frozen=True) class TriggerAlert:  trigger: Literal["SHORT", "LONG"]
@dataclass(frozen=True) class PlaceObstacle: edge_id: str
@dataclass(frozen=True) class ClearObstacle: edge_id: str          # Operator Clear_Obstacle
@dataclass(frozen=True) class Kill:          unit_id: str
@dataclass(frozen=True) class SetBattery:    unit_id: str; level: int
@dataclass(frozen=True) class RestoreUnit:   unit_id: str; node: str  # Operator Restore_Unit
ScenarioAction = Reset | TriggerAlert | PlaceObstacle | ClearObstacle | Kill | SetBattery | RestoreUnit

# core_engine/scenarios/spec.py
DEFAULT_STEP_TIMEOUT_S = 30.0

@dataclass(frozen=True)
class ScenarioStep:
    label: str                                              # 1–80 characters
    wait_for: Callable[[WorldSnapshot], bool] | None = None # pure predicate
    action: ScenarioAction | None = None
    timeout_s: float = DEFAULT_STEP_TIMEOUT_S               # 1–7,200 s

@dataclass(frozen=True)
class DemoScenarioSpec:
    id: str
    title: str
    description: str
    steps: tuple[ScenarioStep, ...]

class RunStatus(StrEnum): IDLE; RUNNING; COMPLETED; CANCELLED; FAILED

@dataclass(frozen=True)
class ScenarioStatus:
    scenario_id: str | None
    title: str | None
    status: RunStatus
    step_index: int          # 1-based; 0 when IDLE
    total_steps: int         # 1 (reset) + len(spec.steps); 0 when IDLE
    step_label: str
    error: str | None        # only when FAILED

# core_engine/scenarios/port.py
@dataclass(frozen=True)
class ControlResult:
    accepted: bool
    skipped: bool            # guard was false; nothing executed
    reason_code: str         # ACCEPTED, BAD_ARGUMENT, ...
    message: str

class ScenarioActionPort(Protocol):
    async def execute(self, action: ScenarioAction, *, origin: Literal["RUNNER"],
                      guard: Callable[[], bool]) -> ControlResult: ...
```

The same `ScenarioAction` dataclasses are the command objects `ControlService` builds from WebSocket controls. Judge, Operator, and scenario actions therefore share one validation and one handler per action (D17 (e), 22.15).

Scenario predicates (`core_engine/scenarios/predicates.py`) are plain functions of a snapshot:

```python
def scenario_incident(s: WorldSnapshot) -> Incident | None:
    # Reset() clears the Incident map, so the earliest-created Incident after a run's reset
    # is the Scenario_Incident.
    return min(s.incidents.values(), key=lambda i: (i.created_at, i.incident_id), default=None)

def incident_is(s, *statuses) -> bool: i = scenario_incident(s); return i is not None and i.status in statuses
def unit_last_node_in(s, unit_id, nodes) -> bool: return s.units[unit_id].node in nodes
def unit_on_edge(s, unit_id, edge_id) -> bool: return s.units[unit_id].edge == edge_id
```

App preset modules may add predicates over their own extension state (for example App 2 `overwatch_established_with(s, unit_id, levels)`).

#### Class view

```mermaid
classDiagram
  direction LR
  class AppPlugin {
    <<protocol>>
    +demo_scenarios() list~DemoScenarioSpec~
  }
  class DemoScenarioSpec {
    <<frozen>>
    +id: str
    +title: str
    +description: str
    +steps: tuple~ScenarioStep~
  }
  class ScenarioStep {
    <<frozen>>
    +label: str
    +wait_for: predicate over WorldSnapshot or None
    +action: ScenarioAction or None
    +timeout_s: float = 30
  }
  class ScenarioAction {
    <<union>>
    +Reset
    +TriggerAlert(trigger)
    +PlaceObstacle(edge_id)
    +ClearObstacle(edge_id)
    +Kill(unit_id)
    +SetBattery(unit_id, level)
    +RestoreUnit(unit_id, node)
  }
  class ScenarioStatus {
    <<frozen>>
    +scenario_id
    +title
    +status: RunStatus
    +step_index: int
    +total_steps: int
    +step_label: str
    +error: str or None
  }
  class ScenarioActionPort {
    <<protocol>>
    +execute(action, origin, guard) ControlResult
  }
  class ControlService {
    -control_lock: asyncio.Lock
    +handle(control, session) ControlResult
    +execute(action, origin, guard) ControlResult
  }
  class DemoScenarioRunner {
    -catalogue: dict
    -generation: int
    -task: asyncio.Task or None
    -status: ScenarioStatus
    +catalogue() list~DemoScenarioSpec~
    +status() ScenarioStatus
    +start(scenario_id) ControlResult
    +cancel(reason) ScenarioStatus
    +subscribe_status() AsyncIterator~ScenarioStatus~
  }
  class WorldStateGraph {
    +current() WorldSnapshot
    +subscribe_changes() AsyncIterator~Change~
  }
  class Clock {
    <<protocol>>
    +now() float
    +sleep(seconds)
  }
  AppPlugin ..> DemoScenarioSpec : registers
  DemoScenarioSpec *-- ScenarioStep
  ScenarioStep --> ScenarioAction
  ControlService ..|> ScenarioActionPort
  DemoScenarioRunner --> ScenarioActionPort : only outbound call
  DemoScenarioRunner --> WorldStateGraph : read-only
  DemoScenarioRunner --> Clock
  DemoScenarioRunner --> ScenarioStatus
  ControlService --> DemoScenarioRunner : start / cancel under lock
```

`ControlService` lives in `core_engine/operator/controls.py`. It imports the simulator handlers, the World_State_Graph mutations for Clear_Obstacle and Restore_Unit, and the runner. The runner imports only `core_engine.scenarios.*`, `core_engine.world_state` (snapshot types and predicates), and `core_engine.clock`. The `RUNNER_ISOLATION` Boundary_Check rule enforces this (20.10).

The `Clock` protocol (`core_engine/clock.py`) provides `now()` and `async sleep(seconds)`. `SystemClock` uses `loop.time()` and `asyncio.sleep`; `boneyard_testkit.fake_clock.FakeClock` resolves sleepers when the test calls `advance()`.

#### Run state machine

```mermaid
stateDiagram-v2
  [*] --> IDLE: Core_Engine start (22.19)
  IDLE --> RUNNING: sim.run_scenario(registered id)
  COMPLETED --> RUNNING: sim.run_scenario
  CANCELLED --> RUNNING: sim.run_scenario
  FAILED --> RUNNING: sim.run_scenario
  state RUNNING {
    [*] --> Step1Reset
    Step1Reset --> StepN: reset accepted (origin RUNNER, no self-cancel)
    StepN --> Waiting: step has wait_for
    StepN --> Acting: no wait_for
    Waiting --> Acting: wait_for holds and step has action
    Waiting --> StepDone: wait_for holds, no action
    Acting --> StepDone: action accepted
    StepDone --> StepN: more steps
  }
  RUNNING --> COMPLETED: last step done (22.6)
  RUNNING --> FAILED: step timeout on Clock (22.7)
  RUNNING --> FAILED: action rejected (22.8)
  RUNNING --> FAILED: wait_for raised (22.9)
  RUNNING --> FAILED: Scenario_Incident NEEDS_OPERATOR, AGENT_TIMEOUT, or CANCELLED (22.10)
  RUNNING --> CANCELLED: sim.cancel_scenario / new sim.run_scenario / Judge reset (22.11)
  IDLE --> IDLE: sim.cancel_scenario (no-op, 22.12)
  COMPLETED --> COMPLETED: sim.cancel_scenario (no-op)
  CANCELLED --> CANCELLED: sim.cancel_scenario (no-op)
  FAILED --> FAILED: sim.cancel_scenario (no-op)
```

Fail-fast (22.10) is armed only after step 1 completes. Before the reset, an Incident left over from an earlier run could still be in `NEEDS_OPERATOR`.

#### Concurrency and cancellation

```python
async def _run(self, spec, gen):
    steps = (ScenarioStep("Resetting simulation", action=Reset()),) + spec.steps
    watcher = None
    try:
        for i, step in enumerate(steps, start=1):
            self._publish(gen, RUNNING, i, step.label)                  # 22.14
            deadline = self.clock.now() + step.timeout_s
            if step.wait_for is not None:
                # returns when wait_for holds; on timeout or predicate error it calls
                # _finish(gen, FAILED, ...), which cancels this task
                await self._wait(step, i, gen, deadline)
            if step.action is not None:
                r = await self.port.execute(step.action, origin="RUNNER",
                                            guard=lambda: self._generation == gen)
                if r.skipped:
                    return                                              # cancelled or finished meanwhile
                if not r.accepted:
                    return self._finish(gen, FAILED, f"Step {i} '{step.label}': {r.reason_code} {r.message}")
            if i == 1:
                watcher = asyncio.create_task(self._watch_incident(gen))  # fail-fast armed after reset
        self._finish(gen, COMPLETED)
    finally:
        if watcher is not None:
            watcher.cancel()
```

- **One task per run.** `start()` runs under the control lock. It cancels any `RUNNING` run (status `CANCELLED`), increments `generation`, sets the new status, and creates the run task. At most one run is `RUNNING` (22.16). In the hosted deployment every session talks to this one runner (22.17).
- **Event-driven waiting.** `_wait` subscribes to `subscribe_changes()` before it evaluates `wait_for` on `current()`, so no commit can fall between the check and the subscription. It then evaluates each `Change.snapshot` in commit order. A predicate exception ends the run `FAILED` naming the step (22.9). Waiting uses `asyncio.wait({next_change, clock.sleep(deadline − now)}, return_when=FIRST_COMPLETED)`. If the sleep finishes first, the run ends `FAILED` with `Step {i} '{label}': timed out after {timeout_s} s` (22.7). No step uses a fixed sleep (22.5, D17).
- **Action latency.** The action is dispatched in the same task right after the holding snapshot is evaluated, with no await other than the control lock. Judge actions hold the lock for a few milliseconds, so the 200 ms budget of 22.5 holds. A Judge reset can hold the lock for up to 2 s, but a Judge reset cancels the run anyway.
- **Zero actions after cancel.** Every terminal transition (`_finish`, `cancel`) increments `generation` before it does anything else, then calls `task.cancel()`. `ControlService.execute` acquires the control lock and evaluates `guard()` **inside** the lock immediately before calling the handler. If the guard is false it returns `skipped` and executes nothing. Cancellation requests (`sim.cancel_scenario`, a new run, a Judge reset) also run under the control lock. So once a cancellation has returned, no later `execute` call from the cancelled run can pass its guard, even if `task.cancel()` has not yet been delivered (22.11). Already executed actions stay in effect.
- **Fail-fast watcher.** `_watch_incident` iterates `subscribe_changes()`. If `scenario_incident(snapshot)` has status `NEEDS_OPERATOR`, `AGENT_TIMEOUT`, or `CANCELLED`, it calls `_finish(gen, FAILED, "Step {i} '{label}': Scenario_Incident entered {status}")`. It reacts on the commit itself, well inside 500 ms (22.10). `WAITING_FOR_UNIT` does not fail fast (D17 (b)). An Incident_Cancel by the Operator is the usual way a `CANCELLED` Scenario_Incident arises; the runner never invokes Incident_Retry, Incident_Cancel, E_Stop, Unit_Release, or Unit_Recover itself (D18 A), and `ScenarioAction` has no variant for them.
- **Fallback runs.** When `AgentMode = SCRIPTED_FALLBACK` (no LLM key or exhausted budget in SIM), the runner is unchanged: it still only injects triggers and faults, and the app's Scripted_Fallback_Policy makes the dispatch decisions through the gate. Each app's policy is required to complete every preset (26.14), which the 21.24 reruns check.
- **Status fan-out.** `_publish` and `_finish` set the status only if `gen == generation` (a stale task cannot overwrite a newer run). They then put the new `ScenarioStatus` on every `subscribe_status()` queue. `DashboardHub` turns each one into a `scenario_status` message for every session (22.14). A terminal status is kept until the next `start()` (22.19).
- **No retries, no substitutes.** Each step's action is executed at most once per run. The runner issues no action that is not in the spec (22.18).
- **SIM only.** In `HARDWARE` the runner is constructed with an empty port and is unreachable. `sim.run_scenario` and `sim.cancel_scenario` are rejected `SIM_DISABLED` before they reach it (11.5).

### App demo scenario presets

Defined in `yard_dispatcher/scenarios.py` and `drone_dfr_utm/scenarios.py`, returned by `demo_scenarios()` in the order below. Step 1 ("Resetting simulation") is added by the runner and is not part of the spec. Steps with a `wait_for` use a 120 s timeout. The final step of each App 2 preset uses `settings.OVERWATCH_DURATION_S + 120` (23.6). Steps without `wait_for` keep the default 30 s, which never elapses because they have no wait. `inc` below means `scenario_incident(s)`.

**App 1: `d2_obstacle_failover`, "D2 Heavy Manifest & Obstacle Failover"** (23.1). Description: "Long-press D2 alert creates a HEAVY manifest; an obstacle on B2_C2 faults Loco-01 and custody fails over to Loco-02."

| # | Label | wait_for | Action | Timeout |
|---|---|---|---|---|
| 2 | Trigger HEAVY manifest alert at D2 | none | `TriggerAlert("LONG")` | 30 s (unused) |
| 3 | Place obstacle on B2_C2 | `s.units.unit1.node == "B2" or s.units.unit1.edge == "B2_C2"` | `PlaceObstacle("B2_C2")` | 120 s |
| 4 | Wait for delivery to complete | `inc is not None and inc.status == COMPLETE` | none | 120 s |

**App 1: `lwt_power_loss`, "LWT Power-Loss Failover"** (23.2). Description: "Loco-01 loses power en route; its Last Will marks it OFFLINE and Loco-02 takes custody on a bypass route."

| # | Label | wait_for | Action | Timeout |
|---|---|---|---|---|
| 2 | Trigger STANDARD manifest alert at D2 | none | `TriggerAlert("SHORT")` | 30 s (unused) |
| 3 | Cut power to Loco-01 | `s.units.unit1.node in {"A2", "B2"}` | `Kill("unit1")` | 120 s |
| 4 | Wait for delivery to complete | `inc is not None and inc.status == COMPLETE` | none | 120 s |

**App 2: `d2_daa_failover`, "DFR Sortie & DAA Conflict Failover"** (23.3). Description: "CAD 911 call launches DFR-Scout-01 at FL150; a DAA conflict on B2_C2 forces a TFR and DFR-Relief-02 takes the station via FL300."

| # | Label | wait_for | Action | Timeout |
|---|---|---|---|---|
| 2 | Trigger CAD_911 alert at D2 | none | `TriggerAlert("SHORT")` | 30 s (unused) |
| 3 | Injecting DAA conflict on B2_C2 | `s.units.unit1.node == "B2" or s.units.unit1.edge == "B2_C2"` | `PlaceObstacle("B2_C2")` | 120 s |
| 4 | Wait for overwatch to complete | `inc is not None and inc.status == COMPLETE` | none | Overwatch_Duration + 120 s |

**App 2: `lwt_c2_failover`, "C2-Link Loss (LWT) Overwatch Failover"** (23.4). Description: "DFR-Scout-01 loses its C2 link on station; its Last Will triggers failover to DFR-Relief-02 at FL300."

| # | Label | wait_for | Action | Timeout |
|---|---|---|---|---|
| 2 | Trigger CAD_911 alert at D2 | none | `TriggerAlert("SHORT")` | 30 s (unused) |
| 3 | Cut C2 link to DFR-Scout-01 | `overwatch_established_with(s, "unit1", {150, 300})` for `inc` | `Kill("unit1")` | 120 s |
| 4 | Wait for overwatch to complete | `inc is not None and inc.status == COMPLETE` | none | Overwatch_Duration + 120 s |

**App 2: `bingo_fuel_relief`, "Bingo-Fuel Planned Relief"** (23.5). Description: "DFR-Scout-01 drops below bingo fuel on station; DFR-Relief-02 stacks at FL300, takes the station, and Scout-01 returns to base."

| # | Label | wait_for | Action | Timeout |
|---|---|---|---|---|
| 2 | Trigger CAD_911 alert at D2 | none | `TriggerAlert("SHORT")` | 30 s (unused) |
| 3 | Drop DFR-Scout-01 to bingo fuel | `overwatch_established_with(s, "unit1", {150})` for `inc` | `SetBattery("unit1", 34)` | 120 s |
| 4 | Wait for overwatch to complete | `inc is not None and inc.status == COMPLETE` | none | Overwatch_Duration + 120 s |

`overwatch_established_with(s, unit, levels)` holds when `inc` is not None, its Overwatch_Station's assigned Unit is `unit`, and Overwatch_Established holds with that Unit's Flight_Level in `levels`. With the runner acting within 200 ms, less than 1 s of overwatch has accumulated when step 3 acts, well under the 5 s test Overwatch_Duration (D17 (c)).

Expected agent behavior per preset (what the scripted model in the end-to-end tests does; a real LLM may differ and the run may then end `FAILED`, D17 (f)):

| Preset | Foreman sequence after step 3 |
|---|---|
| `d2_obstacle_failover` | `lock_corridor_edge(B2_C2)` (idempotent), `handoff_manifest(M, unit1, unit2)` → Route A4, A3, B3, C3, C2, D2; on `ROUTE_COMPLETE` `complete_dock_delivery(D2)` |
| `lwt_power_loss` | on `STATUS_OFFLINE` `handoff_manifest(M, unit1, unit2)` → A4, A3, B3, B2, C2, D2 (unit1 at A2 or on A2_B2) or A4, A3, B3, C3, C2, D2 (unit1 at B2); `complete_dock_delivery(D2)` |
| `d2_daa_failover` | `declare_tfr_airspace(B2_C2, ...)`, `handoff_overwatch_station(D2, unit1, unit2)`, `launch_dfr_sortie(unit2, 300, [A4, A3, B3, C3, C2, D2])`; on `ROUTE_COMPLETE` `launch_dfr_sortie(unit2, 150, [D2])` |
| `lwt_c2_failover` | `handoff_overwatch_station(D2, unit1, unit2)`, `launch_dfr_sortie(unit2, 300, [A4, A3, A2, B2, C2, D2])` |
| `bingo_fuel_relief` | on the 35% trigger `launch_dfr_sortie(unit2, 300, [A4, A3, A2, B2, C2, D2])`; on unit2 `ROUTE_COMPLETE`, if `inc` is not `COMPLETE`, `handoff_overwatch_station(D2, unit1, unit2)`; then `execute_bingo_fuel_rth(unit1, A1)` (Route D2, C2, B2, A2, A1 at FL150, `LAND`); on unit1 `ROUTE_COMPLETE`, `launch_dfr_sortie(unit2, 150, [D2])`, which may follow completion |

No preset uses `RestoreUnit` or `ClearObstacle`, so none depends on Open Item 1.

### Unit_Firmware

Target: ESP32 DevKit, dual motor driver (LEDC PWM), 3–5 IR line sensors, VL53L0X on I2C, hazard LEDs, battery ADC. One binary (`env:unit_esp32`); Unit ID and credentials in NVS (provisioned over serial).

```mermaid
stateDiagram-v2
  [*] --> IDLE: boot at provisioned Home_Node
  IDLE --> MOVING: valid ROUTE (starts at node, adjacent)
  IDLE --> IDLE: single-waypoint ROUTE (apply FL, ROUTE_COMPLETE)
  IDLE --> IDLE: AUX_ACTION supported → play → AUX_DONE
  MOVING --> IDLE: final node → ROUTE_COMPLETE (FL per end_action)
  MOVING --> FAULTED: ToF < 100 mm / ToF error > 50 ms / no line > 300 ms
  MOVING --> HOLD: MQTT lost > 2 s (discard waypoints)
  HOLD --> IDLE: any command after reconnect is processed from IDLE rules
  FAULTED --> MOVING: RECOVER (finish Edge, reflex active)
  MOVING --> IDLE: RECOVER leg reaches far node → RECOVERED
  IDLE --> IDLE: HALT (stop, keep FL, HALTED, 7.15)
  MOVING --> IDLE: HALT at a Node (discard waypoints, HALTED, 7.15)
  MOVING --> FAULTED: HALT on an Edge (hazard LEDs, keep FL, HALTED, no FAULT_OBSTACLE, 7.16)
  HOLD --> IDLE: HALT while held at a Node
  HOLD --> FAULTED: HALT while held mid-Edge
  FAULTED --> FAULTED: HALT (stay stopped, HALTED, 7.17)
```

`HOLD` is an internal sub-state reported as Unit_Status `IDLE` with the current Node and, if mid-Edge, the current Edge_ID. A `RECOVER` leg that is halted mid-Edge returns to `FAULTED` on the same Edge. Firmware tasks:

| FreeRTOS task | Core | Priority | Period | Duty |
|---|---|---|---|---|
| `reflex` | 1 | highest | 10 ms tick, VL53L0X continuous mode, 20 ms timing budget | Read ToF; on < 100 mm, read error, or 50 ms without a valid reading, set motor PWM to 0 directly and raise the fault flag (7.3, 7.9). Measured budget: ≤ 20 ms sample + ≤ 1 ms stop. |
| `motion` | 1 | high | 5 ms | Line following, intersection detection, turn selection, line-lost timer 300 ms (7.10) |
| `net` | 0 | normal | event-driven | esp-mqtt client, command parsing via `lib/contract`, telemetry 1 Hz, connection-loss timer 2 s (7.6) |

`unit_core` is pure C++17 with HAL interfaces (`IMotor`, `ITof`, `ILine`, `ILeds`, `IClock`, `IPublisher`). The reflex path does not depend on the `net` task: it writes the motor directly and only posts the event. `FAULT_OBSTACLE` is published with `esp_mqtt_client_enqueue` at QoS 1 so it is held in the outbox while disconnected (7.4); `CONFIG_MQTT_OUTBOX_EXPIRED_TIMEOUT_MS` is set to 10 minutes. Sequence numbers are one counter shared by telemetry and events (7.7). The Last Will is set in `esp_mqtt_client_config_t.session.last_will` with keepalive 5 s (2.10). MQTT buffer size is 4,096 bytes.

Flight_Level (7.12): on accepting a `ROUTE` with `flight_level_ft`, `reported_fl = flight_level_ft` while `MOVING`, `FAULTED`, and `IDLE` at the final Node with `HOLD`; `null` after reaching the final Node with `LAND`, or after completing a `ROUTE` with no `flight_level_ft`. UAV-proxy role is purely this reporting rule; the rover hardware drives the X/Y ground track (D6).

Commands while `FAULTED` other than `RECOVER` and `HALT` → `CMD_REJECTED UNIT_FAULTED` (7.5); `RECOVER` while not `FAULTED` → `CMD_REJECTED NOT_FAULTED` (10.5).

`HALT` (7.14–7.17) is accepted in every Unit_Status. The `net` task parses it and calls `unit_core.halt(command_id)`, which calls the same thread-safe `IMotor::stop()` the reflex uses and sets a `halt_requested` flag that the `motion` task reads on its next 5 ms tick to drop the Route. Budget: MQTT receive callback + parse ≤ 10 ms, stop ≤ 1 ms, well inside 50 ms. Then `unit_core` decides the status: at a Node → `IDLE`; on an Edge (including the `HOLD` sub-state mid-Edge and a `RECOVER` leg) → `FAULTED` halted on that Edge with hazard LEDs; already `FAULTED` → stays `FAULTED`. Flight_Level is kept. `HALTED` is enqueued at QoS 1 with `command_id`, last Node, current Edge_ID, and Flight_Level. A HALT-induced `FAULTED` publishes no `FAULT_OBSTACLE`; the firmware remembers the Edge's far Node so a later `RECOVER` finishes it.

### Wayside_Firmware

One binary (`env:wayside_esp32`). Provisioning in NVS: `role ∈ {sector_trigger, pad}`, `pad_node ∈ {A1, A4}`, Wi-Fi and broker credentials. Missing or invalid provisioning → no Wi-Fi/MQTT connect, ignore button, blink red at 1 Hz (8.12).

Sector Trigger role:

```mermaid
stateDiagram-v2
  [*] --> GREEN: boot (LED green before any press, 8.5)
  GREEN --> PRESSED: button down (debounced)
  PRESSED --> GREEN: released < 50 ms (no alert)
  PRESSED --> RED: released 50 ms..2 s and connected → publish SHORT
  PRESSED --> RED_HELD: held 2 s and connected → publish LONG
  PRESSED --> GREEN: qualifying moment while disconnected (no alert, no queue, 8.6)
  RED_HELD --> RED: release (no alert)
  RED --> RED: any press (ignored; press tracking marks it "began in red", 8.3)
  RED --> GREEN: valid COMPLETE on fleet/sectors/D2/cmd (≤ 100 ms)
  GREEN --> GREEN: valid COMPLETE (stay green)
```

A press that began while red is never counted, even if the LED turns green while it is held. Alerts are published with `esp_mqtt_client_publish` only when the firmware's `connected` flag (from `MQTT_EVENT_CONNECTED`/`DISCONNECTED`) is true; no enqueue.

Vertiport_Pad role: LED off at boot until the first valid `PAD_STATE` (8.11); `CLEAR → green`, `INBOUND → amber`, `OCCUPIED → red` within 100 ms (8.8); never publishes alerts. Invalid payloads or wrong command for role → discard, LED unchanged (8.7).

Core-side pad state (`core_engine/pads.py`, 8.9), a pure function of the snapshot:

```text
pad_state(node) = OCCUPIED  if some Unit has flight_level null and is stopped at node
                  INBOUND   elif some approved incomplete ROUTE has end_action LAND and final node = node
                  CLEAR     otherwise
```

The scheduler submits `__pad_state__` at startup and whenever the computed value changes.

### MAVLink_Bridge (optional)

Package `mavlink_bridge`, installed as the optional extra `boneyard-core[mavlink]`. One `UnitLink` per configured Unit: a pymavlink connection (`udpin:0.0.0.0:14540` for SITL instance 0, `14541` for instance 1) and one MQTT client with the Unit's credentials and Last Will.

| Concern | Design |
|---|---|
| Startup checks (9.16) | Exit non-zero, naming each failing condition, if Run_Mode ≠ `HARDWARE`, `BONEYARD_HOSTED=true`, Grid_Origin missing, Cell_Size ∉ [5, 500] m, Node_Tolerance ∉ (0, 0.5 × Cell_Size), Flight_Level_Quantum not an integer 1–150 dividing 150, Obstacle_Distance ∉ [0.5, 10] m. |
| Position (9.2) | Node (c, r) at `E = c·Cell_Size`, `N = (r−1)·Cell_Size` from Grid_Origin. Use LOCAL_POSITION_NED if received in the last 1 s; else GLOBAL_POSITION_INT: `dN = R·(φ−φ0)`, `dE = R·cos(φ0)·(λ−λ0)`, R = 6,371,008.8 m, radians. |
| Node/Edge match (9.3) | Within Node_Tolerance of a Node → that Node, Edge `""`. Else within Node_Tolerance perpendicular distance of a segment incident to the last Node (projection parameter in [0, 1]) → that Edge. Else unmatched. |
| Position loss (9.4) | Unmatched > 2 s or no position message > 2 s → hold mode, one `POSITION_LOST`, reject `ROUTE`/`RECOVER` with `CMD_REJECTED POSITION_LOST` until matched again. |
| Flight_Level (9.5) | `ft = alt_m × 3.28084`; `fl = floor(ft / q + 0.5) × q`; clamp 0–10,000; `null` while `MAV_LANDED_STATE_ON_GROUND`. |
| Battery (9.6) | BATTERY_STATUS `battery_remaining`, else SYS_STATUS; −1 keeps last; 0 until first valid. |
| Telemetry (9.7) | 1 Hz after first Node match; status `MOVING` during forwarded mission, `FAULTED` from obstacle hold or from a `HALT` on an Edge until accepted `RECOVER`, else `IDLE`. |
| ROUTE (9.8, 9.9) | Requires `flight_level_ft`, start = current Node, adjacency, not `FAULTED` (else `CMD_REJECTED`). Upload MISSION_COUNT + MISSION_ITEM_INT `MAV_CMD_NAV_WAYPOINT` per waypoint after the first (one item at the current Node for a single-waypoint Route), frame `MAV_FRAME_GLOBAL_RELATIVE_ALT_INT`, alt = `flight_level_ft × 0.3048` m; append `MAV_CMD_NAV_LAND` when `LAND`. If landed, arm with `MAV_CMD_COMPONENT_ARM_DISARM` (derived from the same `ROUTE`). Then `MAV_CMD_MISSION_START`. |
| ACK timeouts (9.18) | No MISSION_ACK accepted in 5 s or no COMMAND_ACK accepted for MISSION_START in 2 s → `CMD_REJECTED MAV_NACK`, keep prior status. |
| Progress (9.10) | MISSION_ITEM_REACHED → `NODE_REACHED`; final waypoint (or landed after `LAND`) → `ROUTE_COMPLETE`. |
| Obstacle (9.11) | COLLISION, or DISTANCE_SENSOR < Obstacle_Distance while `MOVING` → hold within 100 ms, `FAULTED`, `FAULT_OBSTACLE`. `HALT` → hold within 100 ms (row HALT). Hold = `MAV_CMD_DO_SET_MODE(1, 4, 3)`, resent every 200 ms until COMMAND_ACK `MAV_RESULT_ACCEPTED`. |
| RECOVER (9.12) | Mission to the far Node at held FL; on reach → `RECOVERED`. |
| HALT (9.11, 9.20) | Accepted in every Unit_Status. Hold within 100 ms (provenance `hold:halt`, same 200 ms resend), mark the current mission abandoned so later MISSION_ITEM_REACHED messages produce no `NODE_REACHED`/`ROUTE_COMPLETE`, publish `HALTED` (command id, last Node, current Edge_ID, Flight_Level). Position matched to a Node under 9.3 → stopped at that Node → `IDLE` (7.15); any other position → on the current Edge → `FAULTED` halted there, no `FAULT_OBSTACLE` (7.16); already `FAULTED` → stays `FAULTED` (7.17). A later `RECOVER` flies to the far Node. |
| Heartbeat loss (9.13) | No HEARTBEAT > 3 s → one `STATUS_OFFLINE` (`lwt:false`), stop telemetry until HEARTBEAT resumes. |
| MQTT loss (9.19) | MQTT down > 2 s while `MOVING` → hold, do not resume; hold until a command after reconnect. |
| Codec failure (9.14) | Log and drop; no MAVLink command for a dropped `cmd`. |

All MQTT publishing goes through `BridgeTelemetryEventPublisher` (one module, two methods, topic built only from `telemetry` or `event`). Every outgoing MAVLink command is created by `MavCommandFactory` with a `provenance` tag (`cmd:<command_id>` or `hold:<position_lost|obstacle|halt|mqtt_lost>`), which the property test for 9.15 checks.

### Boundary_Check

`core_engine/boundary/check.py` exposes `run_boundary_check(repo_root) -> list[Violation]`. Each app suite has `tests/test_boundary.py` that calls it and fails with every violation listed (20.5). It uses only the standard-library `ast` module.

Scan: every `*.py` under `/skeleton-core`, `/app1-yard-dispatcher`, `/app2-drone-dfr-utm` (excluding `.venv`, `build`, `node_modules`). A `SyntaxError` is a violation with the path (20.8).

| Rule | Scope | Detection | Req |
|---|---|---|---|
| `APP_MQTT` | app modules | `Import`/`ImportFrom` of `paho`, `aiomqtt`, `asyncio_mqtt`, `gmqtt`, `amqtt`, `hbmqtt`, `mqtt5`, or `core_engine.mqtt`; any `Call` whose function is an attribute `publish`, `publish_single`, `single`, or `multiple` on a name bound from those imports; `Constant` str matching `^fleet/(units\|sectors)/.*/cmd$`; `JoinedStr` whose first literal part starts with `fleet/units/` or `fleet/sectors/` and whose last literal part ends with `/cmd` | 20.2 |
| `CORE_IMPORTS_APP` | `/skeleton-core` | import of `yard_dispatcher` or `drone_dfr_utm` (any depth, including `importlib.import_module` with a literal) | 20.3 |
| `GATE_OVERRIDE` | app modules | Build a class index over all scanned modules with import-alias resolution; compute the transitive subclasses of `core_engine.gate.base_policy_gate.BasePolicyGate`; flag any `FunctionDef`, `AsyncFunctionDef`, or class-level assignment named `validate_action`, `_result`, or a core-rule name. Core-rule names are read by parsing `base_policy_gate.py` for methods decorated `@core_rule` or `@final` | 20.4 |
| `APP_CROSS_IMPORT` | app modules | app1 importing `drone_dfr_utm` or app2 importing `yard_dispatcher` | 20.6 |
| `PUBLISHER_PRIVATE` | app modules | `from core_engine.publishing.command_publisher import _x`, attribute access `command_publisher._x`, or import of a `command_publisher._…` submodule | 20.7 |
| `BRIDGE_PUBLISH` | `edge_nodes/mavlink_bridge` | any `publish` call outside `publisher.py`'s `BridgeTelemetryEventPublisher`; any publish whose topic literal or f-string ends in `/cmd` | 20.9 |
| `RUNNER_ISOLATION` | `core_engine/scenarios/` (every module of the Demo_Scenario_Runner) | import of an MQTT client library (same list as `APP_MQTT`) or `core_engine.mqtt`; any `publish`, `publish_single`, `single`, or `multiple` call; import of `core_engine.publishing` (the Command_Publisher module), `core_engine.agent` (Foreman graph and tool execution), or `core_engine.actions` (ActionResolver and tool registry), including `importlib.import_module` with a literal | 20.10 |

Violation record: `Violation(rule, path, line, detail)`; for `GATE_OVERRIDE`, `detail` names the subclass and method.

### Steering file plan

`/.kiro/steering/boneyard-architecture.md`, front matter `inclusion: always`:

1. Apps never publish to `fleet/units/{id}/cmd` or `fleet/sectors/{zone}/cmd`; every command goes through a `BasePolicyGate` subclass and the `CommandPublisher`.
2. Skeleton_Core never imports from `/app1-yard-dispatcher` or `/app2-drone-dfr-utm`.
3. Apps never import from each other.
4. `BasePolicyGate` subclasses never override `validate_action` or core rules; they add rejections only in `check_domain_rules`.
5. The MAVLink_Bridge only forwards already-gated `cmd` messages and never originates them.
6. The Demo_Scenario_Runner only invokes Scenario_Actions through the `ScenarioActionPort`; it never publishes MQTT messages, never submits Tool_Calls, and never imports the Command_Publisher or the Foreman tool-execution path.

Each rule is followed by the reason, the allowed pattern (e.g. "return derived commands from `ToolSpec.derive_commands`"), and the Boundary_Check rule ID that enforces it. `/.kiro/steering/boneyard-testing.md` (`inclusion: always`) states the PBT tag format, the 100-example minimum, the no-LLM/no-network rule for app suites, and that boundary fixtures must not be `.py` files.

### Test_Hook plan

File `/.kiro/hooks/core-change-app-suites.json` (v2 hook format), one hook per trigger:

```json
{
  "version": "v1",
  "hooks": [
    {"name": "Core saved: run App 1 + App 2 suites", "trigger": "PostFileSave",
     "matcher": "(^|/)skeleton-core/",
     "action": {"type": "command", "command": ".venv/bin/python scripts/run_app_suites.py --trigger save"}},
    {"name": "Core created: run App 1 + App 2 suites", "trigger": "PostFileCreate",
     "matcher": "(^|/)skeleton-core/",
     "action": {"type": "command", "command": ".venv/bin/python scripts/run_app_suites.py --trigger create"}},
    {"name": "Core deleted: run App 1 + App 2 suites", "trigger": "PostFileDelete",
     "matcher": "(^|/)skeleton-core/",
     "action": {"type": "command", "command": ".venv/bin/python scripts/run_app_suites.py --trigger delete"}}
  ]
}
```

The hook is created with a 900 s timeout. `scripts/run_app_suites.py`:

1. Takes a lock file (`.kiro/hooks/.run.lock`); a newer trigger cancels a running run and restarts, so bursts of saves produce one report.
2. Runs `pytest app1-yard-dispatcher/tests -m "not scenario_slow" --junitxml=… -p no:cacheprovider --hypothesis-profile=hook --hypothesis-show-statistics` as a subprocess, then the same for App 2, regardless of the first result (21.9).
3. Parses each JUnit XML: pass/fail/error counts and failing test names (21.10). For a failing `hypothesis` test, extracts the "Falsifying example" block and the `@reproduce_failure(...)` blob (profile sets `print_blob=True`) plus the `--hypothesis-seed` used (21.11).
4. If a suite exits with code 2–5, produces no XML, or fails collection, reports it as **failed** with captured stderr (21.12).
5. Prints the report to stdout and writes `test-reports/core-change-latest.md`; exit code 0 only if both suites pass.

Because command-hook stdout is not forwarded to the agent for file triggers, the report file is the durable result.

### Configuration

`BoneyardSettings` (pydantic-settings, environment prefix `BONEYARD_`):

| Setting | Values | Default | Validated |
|---|---|---|---|
| `RUN_MODE` | `SIM`, `HARDWARE` | none (required) | 11.2 |
| `APP` | `app1`, `app2` | none (required) | 11.2 |
| `HOSTED` | bool | false | 11.3 |
| `OPERATOR_TOKEN` | secret str ≥ 32 chars | none; required in HARDWARE | 11.2 |
| `VERTICAL_CONFLICT_BAND_FT` | int 0–1,000 | 0 | 11.2 |
| `SIM_STEP_INTERVAL_S` | 0.5–10 | 2.0 | 12.9 |
| `SIM_AIRBORNE_DRAIN` | int 0–10 | 1 | 12.9 |
| `OVERWATCH_DURATION_S` | number 5–3,600 | 120 | 18.9 |
| `RECOVERY_WAIT_TIMEOUT_S` | number 10–600 | 60 | 10.14 |
| `CYCLE_TOKEN_CAP` | positive int | 8,000 | 26.1, 26.2 |
| `CYCLE_RATE_LIMIT` | positive int (LLM_Driven_Cycles per 60 s) | 12 | 26.1, 26.2 |
| `RUN_TOKEN_BUDGET` | positive int ≥ `CYCLE_TOKEN_CAP` | 2,000,000 | 26.1, 26.2 |
| `CONTROL_RATE_LIMIT` | int 1–100 (per session per 1 s) | 10 | 26.1, 26.2 |
| `LLM_MAX_OUTPUT_TOKENS` | positive int < `CYCLE_TOKEN_CAP` (design setting, Open Item 16) | 1,024 | design |
| `VERTIPORT_PADS` | subset of {A1, A4} | empty | — |
| `BROKER_MODE` | `external`, `embedded` | `external` | 27.1, 27.2 (`embedded` only in SIM) |
| `BROKER_URL`, `BROKER_USER`, `BROKER_PASSWORD` | — | `mqtt://127.0.0.1:1883` | secrets from env / excluded file; ignored when `BROKER_MODE=embedded` |
| `LLM_PROVIDER`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_TIMEOUT_S` | provider `anthropic`, `openai`, `bedrock`, `openai-compatible`; key `SecretStr` | provider-specific; timeout fixed at 15; absent provider or key = "no LLM configured" (26.6, 26.7) | `LLM_MODEL` required when provider and key are set (D20 (j)); missing provider package is a startup error; `openai-compatible` also requires `LLM_BASE_URL` and `langchain-openai` (38.2–38.5) |
| `LLM_BASE_URL` | HTTP or HTTPS URL for an OpenAI-compatible endpoint | none; required only when `LLM_PROVIDER=openai-compatible` | parsed as a URL with no embedded credentials; named in the startup error when missing or malformed (38.3). It is never logged or sent to the browser (38.6) |

Settings are read once (including `BROKER_MODE`); the frozen object is passed by reference, so later environment changes have no effect (11.1). Startup validation collects every failing setting into one error message before any Broker or Dashboard connection; a missing Scripted_Fallback_Policy is reported with the Active_App name (26.8).

### Lean release scope and implementation-time changes (D19, D20)

The lean release ships Skeleton_Core without physical devices, both apps, the Dashboard, the presets, and the Test_Hook. The ESP32 firmware wiring, the wayside firmware, the host drivers, the three-adapter conformance suite, and the MAVLink_Bridge are deferred (D19). Their design sections above stay valid for a later release.

These changes were made while the lean release was built. The rest of this document already reflects them where noted.

| Change | Where | Requirement |
|---|---|---|
| `AppPlugin.create_gate(settings, clock, registry)`: the gate gets the same `ToolRegistry` the World_State_Graph uses | `core_engine/plugin.py`, `container.py`, both `plugin.py` | 4.2, 5.6 |
| `DashboardExtension.control_labels` → `hello.control_labels`; App 2 relabels `sim.place_obstacle` "Inject DAA conflict" | `core_engine/plugin.py`, `ui_components/protocol.py`, `by-judge-bar.ts` | 12.4 |
| Optional plugin attribute `holding_unit(snapshot, incident_id) -> UnitId or None`, used by the Foreman (4.7), the hub (Incident rows), and ControlService (24.1) | `container.py` (`getattr(plugin, "holding_unit", None)`) | 4.7, 24.1 |
| WorldStateExtension hooks `on_tick(draft, now)`, `on_obstacle_cleared(draft, edge_id, session)`, `on_route_approved(draft, command_id, command)`, `on_route_compensated(draft, command_id, command, compensation)`. A `Compensation` record carries `cause ∈ {PUBLISH_FAILED, CMD_REJECTED, HALT_LATCHED}` and the `before`/`after` values | `core_engine/world_state/models.py`, `graph.py` | 6.8, 15.10, 16.13, 16.14, 17.5, 18.7 |
| Trigger kind `SECTOR_COMPLETE {sector, incident_id}` emitted by an app transaction that completes an Incident. The SystemActionScheduler answers it with a gated `__sector_complete__`. Incident_Cancel keeps its direct submit. Both check that the Incident is terminal and that no `COMPLETE` was already sent for it, so it is never sent twice | `core_engine/system_actions.py` | 14.7, 18.8, 24.6 |
| The CycleRunner submits `CompensateCmdRejected` for a `CMD_REJECTED` of an approved command. A cycle sends at most `ROUND_LIMIT = 16` model requests. Cycle outcomes `POLICY_ERROR` (fallback policy raised; logged, Incident unchanged) and `FALLBACK_SWITCH` (26.6) were added | `core_engine/agent/cycle_runner.py`, `foreman.py` | 4.5, 15.10, 16.14, 26.6 |
| `FAULT_OBSTACLE.edge_id` accepts any string in the event schema | `contracts/schemas/event.v1.json` | 1.10 |
| `WorldSnapshot.to_json` sorts set members | `core_engine/world_state/models.py` | 2.9 |
| WebSocket server: E_Stop controls run on their own task; a handler exception returns `control_result` `GATE_ERROR`; scenario `control_result`s carry `scenario_status` | `ui_components/server.py` | 13.9, 22.12, 25.1 |
| `BONEYARD_LLM_MODEL` required with a provider and key; key in `BONEYARD_LLM_API_KEY` (`SecretStr`) | `core_engine/settings.py`, `llm.py` | 26.1, 30.2 |
| Panel modules export `panels = [{tag, slot}]`, slot `left`, `right`, or `header` | app `ui/src/panels.ts`, core shell | 13.5 |
| App 2 approval effects under `app2.approval_effects`; Flight_Plan set in `on_route_approved`; a rollback applies only while the effect is the Unit's latest | `drone_dfr_utm/state.py` | 16.10, 16.14 |
| Each Scripted_Fallback_Policy proposes one batch per cycle; App 2 failover relief may take off from the ground at FL300 | `yard_dispatcher/fallback.py`, `drone_dfr_utm/fallback.py` | 26.9, 26.14 |
| App 1 `tickers()` returns none; the hub's 1 Hz `tick` rebuilds the SLA view | `yard_dispatcher/plugin.py`, `ui_components/hub.py` | 15.7 |
| Python 3.14 in `.venv`; Test_Hook command `.venv/bin/python scripts/run_app_suites.py` | `.kiro/hooks/core-change-app-suites.json` | 21.9 |

Accepted behaviour: the App 2 overwatch ticker commits every 250 ms because it writes `last_tick_at` (D21 (h)). The hub diffs view models, so sessions receive a delta only when a displayed value changes (at most once per second for the `MM:SS` overwatch time). No throttle is added.

### Demo readiness (Requirements 27–34)

```mermaid
flowchart LR
  L[scripts/demo.py --app app1] -->|starts python -m core_engine<br/>env: SIM, APP, BROKER_MODE=embedded| P
  subgraph P[Core_Engine process]
    EB[(EmbeddedBroker<br/>no listener)]
    CP[CommandPublisher<br/>client boneyard-core] --> EB
    VHS[Virtual_Hardware_Simulator<br/>device clients] <--> EB
    EB --> IN[MqttIngress] --> WSG[WorldStateGraph]
    DS[Dashboard server :8000 loopback]
  end
  L -->|GET / until 200| DS
  B[Browser] <-->|HTTP + /ws| DS
```

#### Embedded_Broker (Requirement 27)

Decision: promote the existing in-memory broker into the core instead of adding a pure-Python TCP broker.

| Option | For | Against |
|---|---|---|
| In-process broker in `core_engine.mqtt` (chosen) | Code already exists and is exercised by every scenario test; no socket, so nothing to secure; no new dependency | External MQTT tools cannot watch traffic; SIM only |
| Pure-Python TCP broker (for example `amqtt`) | Real sockets, `mosquitto_sub` works | Extra dependency with uncertain maintenance; opens a port; needs its own ACL |
| Require Mosquitto | Closest to HARDWARE | Install step on every demo laptop |

- New module `core_engine/mqtt/embedded.py` holds `EmbeddedBroker`, `EmbeddedTransport`, `topic_matches`, and `PublishedRecord`, moved from `boneyard_testkit/broker.py`. Behaviour is unchanged: QoS handling, wildcards, session takeover, and Last Will on `abort()`.
- Two constructor options: `cmd_publisher_client_id: str | None` (when set, `_route` drops a publish to `fleet/units/+/cmd` or `fleet/sectors/+/cmd` from any other client and logs `embedded_broker_cmd_refused` with the client id and topic; 27.5) and `record: bool` (keep the `published` list; tests only, so a long demo does not grow memory).
- `boneyard_testkit/broker.py` keeps the names `InMemoryBroker` and `InMemoryTransport` as thin subclasses (`record=True`, no cmd ACL), so every existing test keeps working.
- `BoneyardSettings.BROKER_MODE: BrokerMode = EXTERNAL`. Load validation adds `BONEYARD_BROKER_MODE: embedded is only allowed with BONEYARD_RUN_MODE=SIM` (27.2).
- `main.make_transport_factories`: for `EMBEDDED`, create one `EmbeddedBroker(cmd_publisher_client_id=CORE_CLIENT_ID)` and return `(broker.client, broker.client)`. No `ReconnectingTransport` is needed, because the broker never goes down. `_deployment_errors` skips `check_hosted_broker_conf` and `check_hosted_broker_url` when embedded (27.6). `run()` logs `broker_mode` (27.8).
- Boundary rules are unchanged. `core_engine.mqtt` is already forbidden to apps (`APP_MQTT`) and to the runner (`RUNNER_ISOLATION`). Inside the core, only the CommandPublisher holds a publishing handle on the core client, as before. The embedded ACL is the second line of defense that Mosquitto's ACL gives in HARDWARE.

#### Demo_Launcher (Requirement 28)

`scripts/demo.py`, standard library only, plus `websockets` when present for printing preset titles:

| Function | Behaviour |
|---|---|
| `parse_args(argv)` | `--app {app1,app2}` (required), `--port 8000`, `--build`, `--broker-url URL`, `--fast`, `--open {ask,yes,no}` (default `ask`), `--doctor` |
| `required_builds(repo_root, app)` | `[(dir, files, command)]`: `skeleton-core/ui_components/web/dist` with `index.html`, `boneyard-ui.js`, command `npm --prefix skeleton-core/ui_components/web run build`; `<app>/ui/dist` with `panels.js`, `theme.css`, command `npm --prefix <app folder>/ui run build` |
| `missing_builds(...)` | builds with at least one missing file |
| `child_env(base, app, broker_url, fast=False)` | copy of `base` with `BONEYARD_RUN_MODE=SIM`, `BONEYARD_APP`, and either `BONEYARD_BROKER_MODE=embedded` or `external` + `BONEYARD_BROKER_URL`; when `fast` is true it sets `BONEYARD_SIM_STEP_INTERVAL_S=0.5` and `BONEYARD_OVERWATCH_DURATION_S=5` only when absent from `base`; every `BONEYARD_LLM_*` passes through |
| `wait_ready(url, proc, timeout=30)` | polls `GET /` every 0.25 s; fails when `proc` exits |
| `main(argv)` | checks or builds UIs, starts `[sys.executable, "-m", "core_engine", "--host", "127.0.0.1", "--port", port]` with `cwd=repo_root`, echoes child output and keeps the last 40 lines, prints `Dashboard: http://127.0.0.1:<port>/` and the preset titles from `hello`, then waits. On SIGINT or SIGTERM it sends SIGINT to the child, waits 10 s, then kills it |

#### Live smoke test (Requirement 29)

`boneyard_testkit/live.py` provides `LiveServer(app, env_overrides)`, a context manager. It picks a free port, starts `python -m core_engine` with the embedded broker and `BONEYARD_SIM_STEP_INTERVAL_S=0.5` (App 2 also `BONEYARD_OVERWATCH_DURATION_S=5`), waits for `GET /`, and always terminates the process on exit. It also provides `ws_messages(url)` built on `websockets.sync.client`, and `run_first_preset(ws, timeout=90)`. The helper only sets `BONEYARD_APP`; it never imports an app. `app1-yard-dispatcher/tests/test_live_smoke.py` and `app2-drone-dfr-utm/tests/test_live_smoke.py` use it, marked `scenario_slow`. `websockets` is added to the skeleton-core dev dependency group.

The launcher prints no environment values.

#### Optional LLM demo path (Requirements 30, 38)

- Extra `llm-anthropic = ["langchain-anthropic>=0.3"]` in `skeleton-core/pyproject.toml`. `core_engine/llm.py` maps the named providers (`anthropic`, `openai`, `bedrock`) and adds `openai-compatible` with `BONEYARD_LLM_BASE_URL` passed as `base_url` to `ChatOpenAI` (38.1, 38.2).
- `EngineStatus` and `EngineStatusPayload` carry `llm_provider: str | None` and `llm_model: str | None`, filled only in `LLM` mode. `by-banner.ts` shows `Agent: LLM (provider, model)` in `LLM` mode and keeps "Scripted fallback active" otherwise. Neither the key nor the base URL is sent to the browser (38.6).
- The key is only read from `BONEYARD_LLM_API_KEY` in the environment or an env file. Tests assert that the key string appears in no captured log line, WebSocket message, or error message (30.5, 38.5, 38.6).
- A missing `BONEYARD_LLM_BASE_URL`, model, or key for `openai-compatible`, or a missing `langchain-openai` package, is a startup error naming the setting or package (38.3–38.5). `scripts/demo.py` adds no secret-printing flag; the env file stays the documented route (38.7).

#### Demo_Runbook (Requirements 31, 35–40)

`README.md` sections: What it is (with the simulation disclaimer), Prerequisites, Install (A: `uv sync`; B: `python3 -m venv .venv`, `.venv/bin/python -m ensurepip`, `.venv/bin/python -m pip install -e ./skeleton-core -e ./app1-yard-dispatcher -e ./app2-drone-dfr-utm`), Build the UIs (three `npm ci` + `npm run build` pairs), Run the demo (`.venv/bin/python scripts/demo.py --app app1` / `app2`), What to click (App 1 "D2 Heavy Manifest & Obstacle Failover"; App 2 "DFR Sortie & DAA Conflict Failover"), What you should see, Optional LLM, Optional Mosquitto (`mosquitto -c skeleton-core/broker/mosquitto.sim.conf` and `--broker-url mqtt://127.0.0.1:1883`), Run the tests, Troubleshooting.

The runbook also documents:

- **Speed (31.8).** `--fast` is opt-in with precedence explicit environment, then `--fast`, then production defaults (`BONEYARD_SIM_STEP_INTERVAL_S=2`, `BONEYARD_OVERWATCH_DURATION_S=120`). It states that App 2 uses 120 s of overwatch per preset without `--fast`. Expected durations: with `--fast`, about 15–30 s per App 1 preset and 20–40 s per App 2 preset; without it, about 30–60 s for App 1 and 2–4 minutes for App 2.
- **Browser (31.9).** `--open ask|yes|no`: `yes` for a presentation, `no` for headless or test use; `ask` prompts only on a tty and defaults to yes on empty input.
- **Preflight and doctor (36).** `--doctor`, `--port auto`, `node_modules`/`npm ci` behaviour, the port-in-use message, and the `boneyard.apps` entry-point check.
- **Two-terminal presentation (31.11).** App 1 on 8000 and App 2 on 8001 in separate terminals, for example `.venv/bin/python scripts/demo.py --app app1 --fast --open yes --port 8000` and the same for app2 with `--port 8001`.
- **LLM (31.10, 38).** The scripted fallback is the recommended main path. The backup path documents the named providers and the `openai-compatible` provider with `BONEYARD_LLM_BASE_URL`, `BONEYARD_LLM_MODEL`, and `BONEYARD_LLM_API_KEY`; an Azure or custom endpoint is a base URL plus a deployment name. `scripts/rehearse_llm.py` is the manual check (38.8).
- **End-to-end flow (31.11).** The "Complete demo flow" section below: launcher preflight and child start, Core_Engine settings/plugin/broker/container startup, static mounts and `/ws`, `hello`/`snapshot`, Start here launch, runner reset/alert/fault, Foreman trigger and cycle, tool resolution, Policy_Gate, transaction, CommandPublisher, embedded broker ACL, simulated device response, World_State_Graph reducer, view model and delta, and `scenario_status COMPLETED`.

Expected on-screen result for App 1: the D2 alert creates a HEAVY Manifest, Loco-01 moves A1→A2→B2, the obstacle on B2_C2 turns that Edge red, the trace shows `lock_corridor_edge` and `handoff_manifest` approved, Loco-02 drives A4→A3→B3→C3→C2→D2, and the SLA row and the scenario chip end `COMPLETED`. For App 2: DFR-Scout-01 climbs to FL150, the DAA conflict draws a red TFR polygon on B2_C2, DFR-Relief-02 flies at FL300 and then descends to FL150 over D2, the overwatch time reaches 02:00 (default Overwatch_Duration), and the chip ends `COMPLETED`.

#### Wayside COMPLETE retry (Requirement 32)

- `CommandPublisher` gains an optional callback `on_publish_failed(action)`. It is called after a `PUBLISH_FAILED` discard. The container wires it to `SystemActionScheduler.note_publish_failed`, which records a `PendingWaysideComplete(sector, incident_id, created_at)` when the action has a `SectorCommand` `COMPLETE`. This covers `complete_dock_delivery` (a Tool_Call), App 2 completion, and Incident_Cancel.
- Decision for App 1: the Incident stays `COMPLETE` and is not rolled back. The delivery is a physical fact (ROUTE_COMPLETE at D2), so marking it not delivered would falsify the record (D18 A). Only the light is late.
- A scheduler loop runs every 0.5 s on the Clock. When the core transport is connected and the record's last attempt was more than 2 s ago, or the transport has just reconnected, it submits a new `__sector_complete__(sector)` (new action id, so no `UNGATED_ACTION` replay). It removes the record when the publish succeeds, when `snapshot` has an Open_Incident for the Sector, after a reset (the World_State_Graph `reset_count` changed), or after 300 s, logging `wayside_complete_retry_done` with the reason.
- At most one record per Sector; a new failure for the same Sector replaces it.

#### Reset isolation (Requirement 33)

Decision: a per-Unit sequence floor plus an ingress drain, instead of a new epoch field in the contract (which would change every schema and the firmware contract).

New order of `ControlService._reset`:

1. `cycle_runner.cancel_all("reset")` (unchanged).
2. `floors = await sim.quiesce()`: every SimUnit and the wayside stop their publish loops; returns `{unit_id: last_published_seq}`.
3. If the core transport exposes `pending_count()` (the `EmbeddedTransport`, so the embedded broker and the test broker): `await ingress.drain(timeout=0.5)`, which returns once `pending_count() == 0` and the last received message has been applied. The container hands ControlService `ingress.drain` in that case and `None` otherwise (external Broker).
4. `await sim.reset()` (does not publish while quiesced).
5. `world.submit(wsg.Reset(seq_floor=floors))`: the reducer state sets each Unit's `last_seq` to its floor, so any late message from before the reset is discarded under 1.3.
6. `sim.resume()`: Units continue their sequence counters (floor + 1 onward) and publish fresh telemetry.
7. `cycle_runner.cancel_all("reset")` (unchanged).

`Reset()` with no floor keeps today's behaviour (`last_seq = None`), so existing callers and tests that submit `Reset()` directly are unaffected. Residual risk with an external Broker: a Last Will or a sector alert has no sequence number, so one in flight at the reset can still apply (Open Item 22).

#### Reconnect a killed simulated Unit (Requirement 34)

- Control `sim.reconnect_unit {unit_id}` in `ui_components/protocol.py` and the SIM allow-list. It is a simulator control (`SIM_DISABLED` in HARDWARE) and is not a Scenario_Action.
- `ControlService._reconnect`: `BAD_ARGUMENT` for an unknown Unit or one that is not killed; otherwise `await sim.reconnect(unit_id)` (last Node). The reducer's existing `OFFLINE → AWAITING_RESTORE` rule (10.6) then applies on the first telemetry.
- `ControlService._restore_unit`, after a successful `RestoreUnit` commit in SIM, calls the new `sim.place_unit(unit_id, node)`, so the device reports the confirmed Node (34.5).
- `by-judge-bar.ts` renders a Reconnect button for each Unit whose view model marks it killed. The view model gets a `sim_killed` flag from `sim.is_killed` through the hub.
- Restore_Unit's rule in 10.8 is unchanged, which resolves Open Item 1.

### Launcher options (Requirements 28.10, 28.11, 35)

`scripts/demo.py` keeps the existing options and adds presenter-flow options. All of them stay standard-library only.

| Option | Behaviour |
|---|---|
| `--fast` | Opt-in. Sets `BONEYARD_SIM_STEP_INTERVAL_S=0.5` and `BONEYARD_OVERWATCH_DURATION_S=5` in the child environment only when the caller's environment does not already define each variable. Without `--fast`, both variables are left unchanged, so the Core_Engine defaults stay 2 s per Edge and 120 s of overwatch. Precedence: explicit environment, then `--fast`, then production defaults (28.10). |
| `--open ask` (default) | After the Dashboard answers HTTP 200, prints `Open the Dashboard in your browser? [Y/n] ` and reads one line only when `sys.stdin.isatty()`. Empty input and `y`/`yes` open the default browser; any other answer does not. Without a tty it opens nothing and reads nothing (35.5, 35.6). |
| `--open yes` | Opens the Dashboard URL with `webbrowser.open` after the Dashboard answers. |
| `--open no` | Never opens a browser. Used by headless runs and the launcher end-to-end tests. |
| `--doctor` | Runs the preflight report, prints it, starts no server, exits 0 when every required item is present and 1 otherwise (36.7). |
| `--port auto` | Chooses a free 127.0.0.1 port and uses it for the child and the printed URL. A fixed port that is already in use exits 1 with a message naming the port and `--port auto` (36.4, 36.5). |

The Dashboard URL is always printed after readiness, whichever `--open` mode is chosen. The help text states that without `--fast` the App 2 default Overwatch_Duration is 120 s per preset (28.11). No option prints a secret, and `BONEYARD_LLM_*` variables pass through unchanged (28.9, 38.7).

### Preflight and doctor (Requirement 36)

`scripts/demo.py` gains a `preflight()` report that `main()` runs before it starts the child and that `--doctor` prints without starting anything.

| Check | Source | Failure text |
|---|---|---|
| `boneyard.apps` entry points | `importlib.metadata.entry_points(group="boneyard.apps")` names `app1` and `app2` | `no entry point 'app1'` or `'app2'`; fix command is the editable install of Requirement 31.6 |
| UI build files | `required_builds(repo_root, app)` for the core web build and the selected app UI | the missing files and the `npm --prefix <dir> run build` command of Requirement 28.4 |
| `node_modules` | `<ui folder>/node_modules` for each UI folder | `npm --prefix <dir> ci`; with `--build` the launcher runs `npm ci` before the build (36.3) |
| Port | a loopback TCP bind probe; `--port auto` uses a free port instead | `port <N> is already in use; retry with --port auto` |
| Broker_Mode | the selected `BONEYARD_BROKER_MODE` value and whether `--broker-url` was given | report only |
| LLM presence | booleans `llm_provider_present`, `llm_model_present`, `llm_key_present`, `llm_base_url_present` | report only; values are never printed (36.6, 38.6) |

`--doctor` prints the report and exits 0 when every required item is present, 1 otherwise (36.7). `main()` runs the same checks before it builds or starts anything, so a missing entry point, build, `node_modules`, or busy fixed port exits non-zero and starts no Core_Engine process (36.2, 36.4). Existing Requirement 28.8 no-secrets behaviour is unchanged: the launcher prints no environment values.

### Start here guidance (Requirement 37)

The Dashboard already receives the registered catalogue in `hello` and `snapshot` (`demo_scenarios`, registration order, 22.13) and the current `scenario_status`. No new server field is needed: the first catalogue entry is the Recommended preset (37.3, 37.5).

- `by-judge-bar.ts` renders a `Recommended` badge on the first entry of the Demo Scenarios area, and a `Start here` card above the catalogue while `scenarioStatus.status` is `IDLE` and the component has not observed a run in this session. The card names the first entry's title and description and has one launch button.
- Both launch controls send `sim.run_scenario` with the entry's id, exactly like the catalogue controls (37.4). The card hides on the first transition out of `IDLE` and stays hidden for that component instance, so a reconnect in the same page does not show it again (37.1, 37.2).
- Both controls are disabled while disconnected, like the other scenario controls (37.4). The component holds no app-specific ids or labels; it uses only the server catalogue (37.5).
- The card and badge are Vitest-tested with fixture catalogues, including an empty catalogue and a first run that starts while the card is shown (37.1–37.4).

### LLM provider configuration (Requirement 38)

`core_engine/llm.py` keeps the named providers and adds one generic OpenAI-compatible path. `LlmProvider` gains `OPENAI_COMPATIBLE = "openai-compatible"`.

| Provider | Package | Class | Endpoint | Key |
|---|---|---|---|---|
| `anthropic` | `langchain-anthropic` | `ChatAnthropic` | provider default | `BONEYARD_LLM_API_KEY` as `SecretStr` |
| `openai` | `langchain-openai` | `ChatOpenAI` | provider default | `BONEYARD_LLM_API_KEY` as `SecretStr` |
| `bedrock` | `langchain-aws` | `ChatBedrockConverse` | AWS region chain | `BONEYARD_LLM_API_KEY` marks the LLM configured; AWS credential chain authenticates |
| `openai-compatible` | `langchain-openai` | `ChatOpenAI` | `BONEYARD_LLM_BASE_URL` passed as `base_url` | `BONEYARD_LLM_API_KEY` as `SecretStr` |

Settings and validation:

- `BONEYARD_LLM_BASE_URL` is a new optional setting. It is read as a string and validated with the same URL discipline as `BONEYARD_BROKER_URL`: scheme `http` or `https`, a host present, no embedded `user:password`, and no secret value echoed in an error (38.3).
- `llm_setting_errors` adds the `openai-compatible` cases: missing base URL, missing model, and missing key each name their setting (38.3, 38.4). The provider is counted as configured only when a key is present, matching `llm_configured`; when the base URL or model is missing the startup report names the setting (38.2–38.4).
- `build_chat_model` passes `base_url=settings.LLM_BASE_URL` to `ChatOpenAI` for this provider. A missing `langchain-openai` reports `BONEYARD_LLM_PROVIDER=openai-compatible: the provider package 'langchain-openai' is not installed` (38.5). Constructor errors report only the exception type, as for the named providers.
- No key or credential-bearing base URL is logged, traced, or sent to the browser. `EngineStatusPayload` keeps only `agent_mode`, `reason`, `llm_provider`, and `llm_model`, so the Dashboard shows `Agent: LLM (openai-compatible, <model>)` (38.6). `scripts/demo.py` adds no secret-printing flag; the environment or an env file remains the route (38.7).
- Azure and other custom endpoints use the same provider: set `BONEYARD_LLM_BASE_URL` to the deployment's OpenAI-compatible endpoint and `BONEYARD_LLM_MODEL` to the deployment name. This is runbook documentation, not a separate provider.
- Scripted fallback stays the recommended main demo path. A real LLM is the backup operational path (31.10).

`scripts/rehearse_llm.py` (38.8, 38.9) is a manual, standard-library script. It loads `BoneyardSettings` and `core_engine.llm.build_chat_model`, sends one minimal prompt (for example `Reply with OK`), prints `OK` or a clean error plus elapsed seconds, never prints the key, and exits 0 on success and 1 on any failure. It lives outside the pytest suites and is not imported by the Test_Hook.

### Browser and launcher end-to-end tests (Requirement 39)

| Layer | Location | Run command | Exclusion |
|---|---|---|---|
| Playwright browser smoke | `skeleton-core/ui_components/web/e2e/` with `playwright.config.ts`; one spec per app that starts the real server through `boneyard_testkit.live.LiveServer` semantics (or a small Node-launched helper), loads `/`, asserts the Simulation banner and app panels, launches the first preset, waits for the `COMPLETED` chip, checks key evidence, and saves a screenshot on failure | `npm --prefix skeleton-core/ui_components/web run e2e` | separate from `npm test`; not part of pytest or the save hook (39.3) |
| Launcher end-to-end | `skeleton-core/tests/test_launcher_e2e.py`, starting `scripts/demo.py` with `subprocess`, a free port, `--open=no`, reading the printed URL, connecting to `/ws`, running the first preset to `COMPLETED`, and asserting clean SIGINT shutdown; covers `--fast`, environment precedence over `--fast`, and a dummy `BONEYARD_LLM_API_KEY` passthrough that is never printed | `.venv/bin/python -m pytest skeleton-core/tests/test_launcher_e2e.py -q -m scenario_slow` | marked `scenario_slow` (39.6) |

The Playwright suite gets `scenario_slow` treatment through a separate npm script: `npm test` remains Vitest only (39.3). Both suites use only loopback connections and no real LLM key (39.5, 30.3).

### Cache headers (Requirement 40)

`ui_components/server.py` wraps the static mounts with a small middleware or a custom `StaticFiles` subclass that sets `Cache-Control: no-store` on responses whose path is `/`, `/index.html`, `/boneyard-ui.js`, `/app/panels.js`, or ends in `.css`. Other assets keep the Starlette default, because production caching is out of scope (40.2). The live smoke and launcher tests assert the header on `/` and `/boneyard-ui.js`.

### Complete demo flow

This section is the end-to-end reference for the runbook's "End-to-end flow" section (31.11). It names the real code path as it exists in the lean release.

#### Startup and browser connection

```mermaid
sequenceDiagram
  autonumber
  participant P as scripts/demo.py
  participant CE as core_engine.main
  participant PL as AppPlugin (entry point)
  participant EB as EmbeddedBroker
  participant CT as Container (WorldStateGraph, gate, publisher, hub)
  participant UV as uvicorn + FastAPI
  participant B as Browser (by-dashboard)
  P->>P: preflight (36): entry points, UI builds, node_modules, port, --doctor
  P->>CE: python -m core_engine --host 127.0.0.1 --port N (SIM, APP, BROKER_MODE=embedded, --fast env)
  CE->>CE: BoneyardSettings.load() (11.1, 11.2, 26.1, 27.1, 38)
  CE->>PL: load_plugin(BONEYARD_APP) via boneyard.apps
  CE->>PL: validate_settings(), demo_scenarios(), scripted_fallback_policy()
  CE->>CE: validate_catalogue (22.2), llm_setting_errors (38)
  CE->>EB: make_transport_factories: EmbeddedBroker(cmd_publisher_client_id=boneyard-core) (27.3)
  CE->>CT: build_engine: registry, extensions, gate, Foreman, CycleRunner, ControlService, scheduler, simulator, hub
  CE->>UV: create_dashboard_app: /ws, /app static, / static (40 no-store)
  P->>UV: poll GET / until 200
  P->>B: print Dashboard URL, optional open (35)
  B->>UV: GET /, /boneyard-ui.js, /app/panels.js, /app/theme.css
  B->>UV: WebSocket /ws
  UV->>B: hello (app, run_mode, aliases, panels, control_labels, demo_scenarios, scenario_status, engine_status)
  UV->>B: snapshot (view, demo_scenarios, scenario_status, engine_status)
  Note over B: Start here card + Recommended badge from first catalogue entry (37)
```

#### One preset run: App 1 `d2_obstacle_failover`

```mermaid
sequenceDiagram
  autonumber
  participant B as Browser (by-judge-bar)
  participant SV as ControlPipeline + ControlService
  participant R as DemoScenarioRunner
  participant VHS as Virtual_Hardware_Simulator
  participant EB as EmbeddedBroker
  participant WSG as WorldStateGraph
  participant FA as Foreman / ScriptedFallbackPolicy
  participant G as PTC_Gate (BasePolicyGate)
  participant CP as CommandPublisher
  B->>SV: sim.run_scenario {scenario_id: d2_obstacle_failover}
  SV->>R: start(spec) (cancels any RUNNING run)
  R->>SV: step 1 Reset (origin RUNNER, guard) under control lock
  SV->>VHS: reset: quiesce, sim reset, Reset(seq_floor), resume
  R->>SV: step 2 TriggerAlert LONG
  SV->>VHS: trigger_alert
  VHS->>EB: fleet/sectors/D2/alert LONG
  EB->>WSG: alert -> Incident OPEN + Manifest HEAVY
  WSG-->>FA: trigger NEW_INCIDENT
  FA->>G: assign_manifest, dispatch_unit (LLM or scripted fallback)
  G-->>CP: APPROVED (core rules + PTC domain rules)
  CP->>EB: fleet/units/unit1/cmd ROUTE (only cmd publisher, embedded ACL)
  EB->>VHS: ROUTE
  VHS->>EB: NODE_REACHED A2, B2; telemetry
  EB->>WSG: reducer commits unit position
  WSG-->>R: change: wait_for unit1 at B2 holds
  R->>SV: step 3 PlaceObstacle B2_C2
  SV->>VHS: place_obstacle
  VHS->>EB: FAULT_OBSTACLE B2_C2 (QoS 1)
  EB->>WSG: FAULTED, lock B2_C2, release reservations
  WSG-->>FA: trigger FAULT_OBSTACLE
  FA->>G: lock_corridor_edge, handoff_manifest, dispatch unit2
  G-->>CP: APPROVED; custody moves, Manifest_Route_Command set
  CP->>EB: ROUTE unit2 A4,A3,B3,C3,C2,D2
  VHS->>EB: NODE_REACHED ... ROUTE_COMPLETE D2
  EB->>WSG: unit2 IDLE D2, reservations released
  WSG-->>FA: trigger ROUTE_COMPLETE
  FA->>G: complete_dock_delivery(D2)
  G-->>CP: APPROVED; Incident COMPLETE; SECTOR_COMPLETE trigger
  CP->>EB: fleet/sectors/D2/cmd COMPLETE; sim LED green
  WSG-->>R: change: Scenario_Incident COMPLETE
  R-->>B: scenario_status COMPLETED
  WSG-->>B: delta/view-model updates throughout (map, trace, SLA, badges)
```

The same pipeline runs every preset. Only the injected triggers and faults differ, and only the app's domain tools, gate rules, and extensions change. For App 2 the gate is `UTMAirspacePolicyGate`, the commands carry `flight_level_ft` and `end_action`, and completion comes from the overwatch ticker (18.8) rather than `complete_dock_delivery`.

#### Agent branch: Scripted fallback versus LLM

| Step | `SCRIPTED_FALLBACK` (recommended main path) | `LLM` (backup operational path) |
|---|---|---|
| Startup | No provider or key configured in SIM (26.6), or `RUN_TOKEN_BUDGET` exhausted (26.6) | Provider and key configured, optional package installed, and (for `openai-compatible`) base URL and model set (38) |
| Proposal | `ScriptedFallbackPolicy.propose(trigger, snapshot, results)`; no LLM request, no tokens (26.9) | `model.ainvoke(messages)` with `TokenBudget.reserve`, 15 s timeout, provider token counts settled (26.3–26.5) |
| Gate path | Same `resolve → ApplyApprovedAction → gate → publish` transaction as LLM Tool_Calls | Same |
| Dashboard | `engine_status.agent_mode = SCRIPTED_FALLBACK`; "Scripted fallback active" banner (26.11) | `Agent: LLM (provider, model)` banner; `engine_status` carries provider and model only, never a key or base URL (30.4, 38.6) |

#### Control path: Judge and Operator controls

All controls arrive on `/ws` and pass `ControlPipeline` stage 0 (rate limit, E-Stop exempt), stage 1 (allow-list, `SIM_DISABLED`, operator-token authentication), and stage 2 (Pydantic argument parsing). `ControlService` then validates the state-dependent arguments and executes under one control lock, except `unit.halt` and `fleet.halt_all`, which take the E-Stop fast path (25.1). Judge controls call the Virtual_Hardware_Simulator, `Reset`, or the runner. Operator controls submit system actions (`__halt__`, `__recover__`, `__sector_complete__`) through the Policy_Gate and Command_Publisher, or commit `ClearObstacle`, `RestoreUnit`, `IncidentRetry`, `IncidentCancel`, `SetHaltLatch`, and `ReleaseHaltLatch`. `Demo_Scenario_Runner` uses the same handlers through `ScenarioActionPort.execute` and never publishes or submits a Tool_Call (22.15). Every result is a `control_result` to the sending session (13.9).

#### Preset step tables

The runner adds step 1 "Resetting simulation" to each spec. The tables below are the steps as registered by `app1-yard-dispatcher/yard_dispatcher/scenarios.py` and `app2-drone-dfr-utm/drone_dfr_utm/scenarios.py` (Requirement 23). Every step with a `wait_for` has a 120 s timeout; App 2 final steps use `OVERWATCH_DURATION_S + 120` (23.6).

**App 1 `d2_obstacle_failover`, "D2 Heavy Manifest & Obstacle Failover"** (23.1)

| # | Label | wait_for | Action |
|---|---|---|---|
| 2 | Trigger HEAVY manifest alert at D2 | none | `TriggerAlert("LONG")` |
| 3 | Place obstacle on B2_C2 | `unit1.node == "B2" or unit1.edge == "B2_C2"` | `PlaceObstacle("B2_C2")` |
| 4 | Wait for delivery to complete | Scenario_Incident `COMPLETE` | none |

**App 1 `lwt_power_loss`, "LWT Power-Loss Failover"** (23.2)

| # | Label | wait_for | Action |
|---|---|---|---|
| 2 | Trigger STANDARD manifest alert at D2 | none | `TriggerAlert("SHORT")` |
| 3 | Cut power to Loco-01 | `unit1.node in {A2, B2}` | `Kill("unit1")` |
| 4 | Wait for delivery to complete | Scenario_Incident `COMPLETE` | none |

**App 2 `d2_daa_failover`, "DFR Sortie & DAA Conflict Failover"** (23.3)

| # | Label | wait_for | Action |
|---|---|---|---|
| 2 | Trigger CAD_911 alert at D2 | none | `TriggerAlert("SHORT")` |
| 3 | Injecting DAA conflict on B2_C2 | `unit1.node == "B2" or unit1.edge == "B2_C2"` | `PlaceObstacle("B2_C2")` |
| 4 | Wait for overwatch to complete | Scenario_Incident `COMPLETE` | none |

**App 2 `lwt_c2_failover`, "C2-Link Loss (LWT) Overwatch Failover"** (23.4)

| # | Label | wait_for | Action |
|---|---|---|---|
| 2 | Trigger CAD_911 alert at D2 | none | `TriggerAlert("SHORT")` |
| 3 | Cut C2 link to DFR-Scout-01 | station assigned to `unit1` and Overwatch_Established at FL150 or FL300 | `Kill("unit1")` |
| 4 | Wait for overwatch to complete | Scenario_Incident `COMPLETE` | none |

**App 2 `bingo_fuel_relief`, "Bingo-Fuel Planned Relief"** (23.5)

| # | Label | wait_for | Action |
|---|---|---|---|
| 2 | Trigger CAD_911 alert at D2 | none | `TriggerAlert("SHORT")` |
| 3 | Drop DFR-Scout-01 to bingo fuel | station assigned to `unit1` and Overwatch_Established at FL150 | `SetBattery("unit1", 34)` |
| 4 | Wait for overwatch to complete | Scenario_Incident `COMPLETE` | none |

## Data Models

All core models are frozen Pydantic v2 models (or frozen dataclasses with Pydantic adapters) so a `WorldSnapshot` can be shared across tasks without copying and serialized for round-trip tests.

### Grid

```python
COLUMNS = "ABCD"            # x = 0..3, increasing East
ROWS = "1234"               # y = 0..3, increasing North
NodeName = Literal["A1", ..., "D4"]                                 # 16 values
def edge_id(a: NodeName, b: NodeName) -> EdgeId: return "_".join(sorted((a, b)))
EDGES: frozenset[EdgeId]    # 12 horizontal (A1_B1 … C4_D4) + 12 vertical (A1_A2 … D3_D4) = 24
ADJ: dict[NodeName, tuple[NodeName, ...]]   # neighbors sorted lexicographically
BASE_NODES = frozenset({"A1", "A4"})
HOME = {"unit1": "A1", "unit2": "A4"}
SECTOR_NODES = frozenset({"D2"})
```

```mermaid
flowchart BT
  A1---B1---C1---D1
  A2---B2---C2---D2
  A3---B3---C3---D3
  A4---B4---C4---D4
  A1---A2---A3---A4
  B1---B2---B3---B4
  C1---C2---C3---C4
  D1---D2---D3---D4
```

A1 (Unit 1 home, depot/Vertiport), A4 (Unit 2 home), D2 (Sector and Dock). Demo Routes: A1→A2→B2→C2→D2; bypass A4→A3→B3→C3→C2→D2 with B2_C2 locked.

### Locked_Edges

```python
class LockReason(StrEnum): FAULT_OBSTACLE = "FAULT_OBSTACLE"; LOCK_CORRIDOR = "lock_corridor_edge"; TFR = "TFR"
locked_edges: Mapping[EdgeId, LockReason]     # first reason wins; only ClearObstacle removes
```

### Units and occupancy

```python
class UnitStatus(StrEnum): IDLE; MOVING; FAULTED; OFFLINE; AWAITING_RESTORE

class UnitState(BaseModel, frozen=True):
    unit_id: Literal["unit1", "unit2"]
    node: NodeName                     # last Node reached
    edge: EdgeId | None                # current Edge (None when stopped at a Node)
    status: UnitStatus
    stale: bool
    battery_pct: int                   # 0..100
    flight_level_ft: int | None        # 0..10000 or None
    last_seq: int | None
    last_telemetry_at: float | None    # Core Clock seconds
    halted_edge: EdgeId | None         # set by FAULT_OBSTACLE or by HALTED on an Edge
    far_node: NodeName | None          # endpoint of halted_edge other than node
    last_route_complete: RouteCompletion | None   # (command_id, node)
    active_route: ActiveRoute | None   # approved, published, not complete: (command_id, waypoints, fl, end_action)
    halt_latch: bool                   # set by E-Stop, cleared only by Unit_Release or reset (1.14, 25.17)
    recovery_pending: RecoveryPending | None
    last_recover_rejection: str | None # command_id of a RECOVER answered with CMD_REJECTED (10.13)

class RecoveryCause(StrEnum): BLOCKED_FAR_NODE; HALT_LATCHED
class RecoveryPending(BaseModel, frozen=True):
    far_node: NodeName
    blocking_unit: UnitId | None       # None when only HALT_LATCHED applies
    blocking_status: UnitStatus | None # kept equal to the blocker's current Unit_Status (10.10)
    causes: frozenset[RecoveryCause]
    since: float                       # Clock time of the Clear_Obstacle
    timed_out: bool                    # RECOVERY_TIMEOUT after Recovery_Wait_Timeout (10.11)
```

Derived predicates (in `world_state/predicates.py`, shared by gate and view models):

```python
def available(u) -> bool:  return u.status in {IDLE, MOVING} and not u.stale and not u.halt_latch
def airborne(u) -> bool:   return u.flight_level_ft is not None
def occupied(u) -> set[NodeName | EdgeId]:
    return {u.edge} if u.edge is not None else {u.node}     # last known position for all statuses
def vertical_conflict(a: int | None, b: int | None, band: int) -> bool:
    return a is None or b is None or abs(a - b) <= band
def route_elements(route) -> set[NodeName | EdgeId]:
    return set(route) | {edge_id(x, y) for x, y in zip(route, route[1:])}
def edge_conflict(cmd_unit, route, fl, snapshot, band) -> bool:
    return any(route_elements(route) & occupied(o) and vertical_conflict(fl, o.flight_level_ft, band)
               for o in snapshot.units.values() if o.unit_id != cmd_unit)
```

A Unit on an Edge occupies only that Edge, not its endpoints. This lets the bypass Route pass through C2 while Unit 1 is halted on B2_C2. With every Flight_Level null, `vertical_conflict` is always true, which is exactly the strict 2D rule (5.12).

### Incidents

```python
class IncidentStatus(StrEnum): OPEN; IN_PROGRESS; WAITING_FOR_UNIT; NEEDS_OPERATOR; AGENT_TIMEOUT; COMPLETE; CANCELLED
TERMINAL = {COMPLETE, CANCELLED}
class AgentTimeoutCause(StrEnum): LLM_ERROR; LLM_TIMEOUT; TOKEN_CAP; BUDGET_EXHAUSTED; NO_LLM_CONFIGURED

class StreakEntry(BaseModel, frozen=True):
    kind: Literal["APPROVAL", "REJECTION", "RETRY"]
    action_id: str | None
    answered: bool = False    # APPROVAL whose command got CMD_REJECTED
    at: float

class Cancellation(BaseModel, frozen=True): reason: str; session: str; at: float

class Incident(BaseModel, frozen=True):
    incident_id: str          # "INC-{run_id}-{n}"
    sector: Literal["D2"]
    trigger: Literal["SHORT", "LONG"]
    created_at: float         # Core Clock receipt time
    status: IncidentStatus
    timeout_cause: AgentTimeoutCause | None   # set with AGENT_TIMEOUT in the same update (4.12)
    streak_log: tuple[StreakEntry, ...]       # pruned before the latest RETRY
    cancellation: Cancellation | None         # 24.3

def is_open(i) -> bool: return i.status not in TERMINAL
def rejection_streak(i) -> int:               # 4.5, glossary Rejection_Streak
    anchor = max((k for k, e in enumerate(i.streak_log)
                  if e.kind == "RETRY" or (e.kind == "APPROVAL" and not e.answered)), default=-1)
    return sum(1 for e in i.streak_log[anchor + 1:] if e.kind == "REJECTION")
```

The streak lives in the snapshot so a property test can compare it with an independent count, and so it survives a cycle boundary (a `CMD_REJECTED` can arrive between cycles). Token totals are not in the snapshot: `TokenBudget` holds `run_used` and the current cycle's `cycle_used`, logged on every settle, and the `AgentMode` sits next to it in the CycleRunner.

`Reset()` empties `incidents` (and the App 1 Manifests and App 2 Overwatch_Stations). The Scenario_Incident is therefore `scenario_incident(s)`, the earliest-created Incident in the snapshot (Demo_Scenario_Runner section).

### Scenario models

`DemoScenarioSpec`, `ScenarioStep`, `ScenarioAction`, `ScenarioStatus`, and `ControlResult` are frozen dataclasses defined in the Demo_Scenario_Runner section. They are not part of `WorldSnapshot`: the runner state is held by the runner and broadcast separately as `scenario_status`. A Judge reset therefore does not touch it, apart from cancelling a running run.

### WorldSnapshot

```python
class WorldSnapshot(BaseModel, frozen=True):
    version: int                               # increments on every commit
    units: Mapping[UnitId, UnitState]
    locked_edges: Mapping[EdgeId, LockReason]
    incidents: Mapping[str, Incident]
    ext: Mapping[str, BaseModel]               # app extensions, keyed "app1.*" / "app2.*"
```

Initial state (1.1): Units at A1 and A4, `IDLE`, not Stale, battery 100 (until first telemetry), Flight_Levels null, no locks, no Incidents, extension `initial()` values.

### App 1 extensions

```python
class Manifest(BaseModel, frozen=True):
    manifest_id: str             # "MAN-{n}"
    incident_id: str
    dock: Literal["D2"]
    cls: Literal["STANDARD", "HEAVY"]       # LONG → HEAVY (14.1)
    sla_target_s: int = 120
    custody_unit: UnitId | None
    manifest_route_command: str | None      # Manifest_Route_Command (14.10, 14.11)
    delivered: bool
    cancelled: bool                         # Incident_Cancel (24.4); custody and route command cleared
    elapsed_s: float | None
    sla_result: Literal["MET", "MISSED"] | None

class ManifestsState(BaseModel, frozen=True):  manifests: Mapping[str, Manifest]
class ReservedEdgesState(BaseModel, frozen=True):
    by_unit: Mapping[UnitId, frozenset[EdgeId]]
    last_route_command: Mapping[UnitId, str]   # to match CMD_REJECTED against the last ROUTE (15.10)
class HandoffLog(BaseModel): manifest_id; from_unit; to_unit; cause: Literal["FAULT_OBSTACLE","STATUS_OFFLINE","STALE","HALT_LATCHED"]; at: float
```

### App 2 extensions

```python
class FlightPlan(BaseModel, frozen=True):
    nodes: tuple[NodeName, ...]      # not yet finished, in order
    edges: frozenset[EdgeId]
    flight_level_ft: int
    command_id: str | None

class FlightPlansState(BaseModel, frozen=True): by_unit: Mapping[UnitId, FlightPlan]

class Tfr(BaseModel, frozen=True): edge_id: EdgeId; reason: str; declared_at: float
class TfrState(BaseModel, frozen=True): active: Mapping[EdgeId, Tfr]

class IncidentClass(StrEnum): CAD_911 = "CAD_911"; THERMAL_ANOMALY = "THERMAL_ANOMALY"
class OverwatchStation(BaseModel, frozen=True):
    incident_id: str
    sector: Literal["D2"]
    incident_class: IncidentClass
    assigned_unit: UnitId | None
    accumulated_s: float
    first_established_at: float | None     # freezes the response stopwatch (19.5)
    stopped_at: float | None               # cancellation time when never established (19.9)
    accumulating: bool                     # false after completion or cancel (18.8, 24.5)
    last_tick_at: float | None
class OverwatchState(BaseModel, frozen=True): stations: Mapping[str, OverwatchStation]   # by incident_id

class ApprovalEffect(BaseModel, frozen=True):          # for 16.13 / 16.14 rollback
    action_id: str
    command_id: str
    unit_id: UnitId
    incident_id: str | None
    before: tuple[FlightPlan | None, UnitId | None, IncidentStatus | None]   # plan, assignment, status
    after: tuple[UnitId | None, IncidentStatus | None]                       # values the approval set
class ApprovalEffectsState(BaseModel, frozen=True): by_command: Mapping[str, ApprovalEffect]
```

Rollback on `CMD_REJECTED` (16.14): look up `by_command[command_id]`. Clear the Unit's Flight_Plan. If the Incident is open and the station's assignment and the Incident status still equal `after`, restore `before`'s assignment and status in the same update; otherwise leave them. Accumulated overwatch time is never touched. The 16.13 publish-failure rollback restores all three `before` values. Entries are dropped when the Unit's `ROUTE_COMPLETE`, `HALTED`, or a newer approved `ROUTE` supersedes them.

`Overwatch_Established(station, snapshot) = u is assigned ∧ u.status == IDLE ∧ airborne(u) ∧ u.node == sector ∧ u.edge is None ∧ u.flight_level_ft ∈ {150, 300}`.

### Actions and results

```python
class ToolCall(BaseModel, frozen=True):
    call_id: str; tool: str; args: Mapping[str, JsonValue]; origin: Literal["AGENT", "SYSTEM"]

class RouteCommand(BaseModel, frozen=True):
    unit_id: UnitId; waypoints: tuple[NodeName, ...]; flight_level_ft: int | None; end_action: Literal["HOLD", "LAND"]
class RecoverCommand(BaseModel, frozen=True): unit_id: UnitId
class HaltCommand(BaseModel, frozen=True): unit_id: UnitId
class AuxCommand(BaseModel, frozen=True): unit_id: UnitId; pattern: str
class SectorCommand(BaseModel, frozen=True): sector: Literal["D2","A1","A4"]; cmd: Literal["COMPLETE","PAD_STATE"]; state: str | None
Command = RouteCommand | RecoverCommand | HaltCommand | AuxCommand | SectorCommand

class ProposedAction(BaseModel, frozen=True):
    action_id: str              # uuid4 hex
    tool: str
    args: Mapping[str, JsonValue]
    parsed_args: BaseModel | None   # None when args fail the tool schema
    commands: tuple[Command, ...]
    command_ids: tuple[str, ...]    # allocated by the ActionResolver, one per command (6.4, 14.10)
    origin: Literal["AGENT", "SYSTEM"]
    incident_id: str | None         # Concerned_Incident, for streak and CMD_REJECTED mapping
    session: str | None             # Operator session for E-Stop, Unit_Recover, cancel COMPLETE
    def digest(self) -> str: ...   # sha256 over canonical JSON of (tool, args, commands, command_ids)

class ValidationResult(BaseModel, frozen=True):
    approved: bool; reason_code: ReasonCode; message: str; action_id: str; action_digest: str
```

`ProposedAction` is what the requirements call the validated Tool_Call; the `tool_call` parameter of `validate_action` receives it.

### Reason codes

| Code | Origin |
|---|---|
| `APPROVED` | gate |
| `INVALID_ACTION`, `HALT_LATCHED`, `UNIT_UNAVAILABLE`, `BATTERY_LOW`, `EDGE_LOCKED`, `EDGE_CONFLICT`, `GATE_ERROR` | core gate (5) |
| `HALT_LATCHED` | also CommandPublisher refusal (6.8) |
| `NO_ROUTE` | Core_Engine resolver (3.4) |
| `ALREADY_ASSIGNED`, `HANDOFF_NOT_PERMITTED`, `NOT_AT_DOCK`, `BLOCK_RESERVED`, `BATTERY_HEAVY_MIN` | PTC_Gate (14, 15) |
| `ROUTE_INVALID`, `FLIGHT_PLAN_REQUIRED`, `ALTITUDE_CONFLICT`, `TFR_ACTIVE`, `BINGO_FUEL`, `RELIEF_NOT_ON_STATION` (and reused `INVALID_ACTION`, `HANDOFF_NOT_PERMITTED`, `UNIT_UNAVAILABLE`) | UTM_Gate (16–18) |
| `UNGATED_ACTION`, `PUBLISH_FAILED` | CommandPublisher (6) |
| `SIM_DISABLED`, `UNAUTHORIZED`, `NOT_ALLOWED`, `BAD_ARGUMENT`, `RATE_LIMITED`, `ACCEPTED` | Dashboard control handling and `ControlService` (10, 11, 12, 13, 22, 24, 25, 26); `BAD_ARGUMENT` covers every invalid control argument, including `scenario_id`, `incident_id`, cancel `reason`, and `unit.release` of an unlatched Unit (12.8, 22.4, 24.2, 24.7, 25.3, 25.12) |
| `LLM_ERROR`, `LLM_TIMEOUT`, `TOKEN_CAP`, `BUDGET_EXHAUSTED`, `NO_LLM_CONFIGURED` | Agent_Timeout_Cause recorded with `AGENT_TIMEOUT` (4.6, 4.12, 26.4, 26.7) |
| `RECOVERY_BLOCKED`, `RECOVERY_TIMEOUT`, `UNIT_RELEASED` | RecoveryCoordinator trigger, Recovery_Pending marker, release trigger (10.9, 10.11, 25.10) |

### Logs and trace

Structured JSON logs (`structlog`) with `event`, `reason_code`, `action_id`, `unit_id`, `incident_id`, Clock timestamp. Trace items for the Dashboard are a separate in-memory ring buffer (last 500 items) that is also replayed to new sessions.

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system-essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

PBT fits this feature well: the gates, planner, codec, reducer, and app state extensions are pure functions or deterministic state machines over a finite but combinatorially large input space (16 Nodes, 24 Edges, 5 statuses × Stale, battery 0–100, Flight_Levels, lock subsets). Hardware timing, broker wiring, and UI rendering use example, integration, and smoke tests instead (see Testing Strategy).

The reflection step merged overlapping criteria: all core-rule criteria (5.2–5.6, 5.10, 3.5) become one model-based property; all PTC and all UTM rule criteria each become one model-based property (21.2); reducer criteria become one reference-model property; FL and battery conversion in the bridge share one property; wayside button and payload handling share one state-machine property. For the Demo_Scenario_Runner, step progression criteria (22.3, 22.5, 22.6, 22.12, 22.18, 22.19) form one reference-model property, the cancellation criteria (22.11, 22.16, 22.17) one property, and the four failure paths (22.7–22.10) one property. The occupancy-aware planner (3.2–3.6) keeps one model property (7) plus one planner/gate agreement property (51). Preset behavior (23) and the Judge bar UI (13.10–13.12) are covered by end-to-end and Vitest example tests, not properties.

**Contract and state representation**

### Property 1: Message round trip

*For any* valid typed message on any of the five topic kinds, `serialize` produces JSON that validates against the topic's JSON Schema and declares that schema's version, and `parse(topic, serialize(topic, m))` returns a message equal to `m`.

**Validates: Requirements 2.2, 2.6, 2.8, 2.11**

### Property 2: Invalid payloads produce errors, never messages

*For any* payload derived from a valid payload by exceeding 4,096 bytes, corrupting the JSON, changing the declared schema version to an unsupported one, violating a schema constraint, or making the topic segment and payload identifier disagree (including unit IDs other than unit1/unit2 and zones outside the allowed set), `parse` returns a `CodecError` naming the topic and the failing field (or failure type) and returns no typed message; and *for any* typed message constructed in violation of its schema, `serialize` returns an error and no payload.

**Validates: Requirements 2.3, 2.4, 2.7**

### Property 3: Snapshot round trip

*For any* valid `WorldSnapshot`, including App 1 and App 2 extension state, `WorldSnapshot.from_json(s.to_json())` equals `s`.

**Validates: Requirements 2.9**

### Property 4: World-state reducer matches the reference model

*For any* sequence of parsed and unparseable unit messages and sector alerts (including duplicate and decreasing sequence numbers, `STATUS_OFFLINE`, `FAULT_OBSTACLE` with valid, empty, or undefined Edge_IDs, `POSITION_LOST`, `HALTED` at a Node, on an Edge, while `FAULTED`, and while `OFFLINE` or `AWAITING_RESTORE`, telemetry after `OFFLINE`, and unknown Unit/Node/Edge identifiers), the World_State_Graph state after processing the sequence equals the state computed by an independent reference fold, every Unit's Halt_Latch is unchanged by the sequence, and each processed message advances the snapshot version by at most one commit (no partially applied message is observable).

**Validates: Requirements 1.2, 1.3, 1.5, 1.6, 1.10, 1.11, 1.12, 1.14, 2.5, 10.6**

### Property 5: One open Incident per Sector

*For any* sequence of sector alerts, Incident completions, and Incident cancellations, every Sector has at most one Open_Incident (status neither `COMPLETE` nor `CANCELLED`); an alert creates a new Incident (status `OPEN`, unique id, trigger, receipt time) exactly when no Open_Incident exists for its Sector, and otherwise leaves the Incident set and the existing Incident's status unchanged.

**Validates: Requirements 1.7, 1.8**

### Property 6: Staleness follows the 3 s rule

*For any* sequence of telemetry arrival times and observation times on a fake Clock, a Unit is never Stale while 3 s or less have elapsed since its last applied telemetry, is always Stale once more than 3.5 s have elapsed, keeps its Unit_Status unchanged when it becomes Stale, and stops being Stale when the next telemetry is applied.

**Validates: Requirements 1.4, 1.9**

**Planning and tools**

### Property 7: Path_Planner returns the lexicographically first shortest Route that avoids the exclusions

*For any* set of Locked_Edges, any position, Unit_Status, Stale flag, and Flight_Level of the other Unit, any commanded Flight_Level, any Vertical_Conflict_Band, and any start and destination Nodes, let X be the Locked_Edges plus every Node other than the start and every Edge that rule 5.3 treats as Occupied by the other Unit when it is in Vertical_Conflict with the commanded Flight_Level. Then `plan` returns `None` exactly when the destination is unreachable in the Grid with X removed. Otherwise the Route starts at the start Node and ends at the destination, has only adjacent consecutive Nodes, contains no element of X, and has an Edge count equal to the BFS distance in the reduced Grid (one Node when start equals destination). It also equals the lexicographically first of all shortest Routes in the reduced Grid found by brute-force enumeration, and is identical across repeated calls. When `plan` returns `None`, the Core_Engine returns `NO_ROUTE` naming both Nodes, publishes nothing, and leaves the snapshot unchanged.

**Validates: Requirements 3.2, 3.3, 3.4, 3.6**

### Property 8: Locking is idempotent and keeps the first reason

*For any* snapshot and Edge, applying any sequence of lock operations (`FAULT_OBSTACLE` event, approved `lock_corridor_edge`, approved `declare_tfr_airspace`) adds the Edge to the Locked_Edges with the reason of the first operation that found it unlocked; repeating any operation leaves the Locked_Edges and the active TFR (reason text and timestamp) unchanged.

**Validates: Requirements 1.6, 3.7, 3.8, 17.2, 17.3**

### Property 9: get_world_state is read-only

*For any* snapshot, an approved `get_world_state` returns JSON equal to the current snapshot and leaves the snapshot unchanged.

**Validates: Requirements 3.1**

**Foreman reasoning cycle**

### Property 10: Battery triggers fire only on downward crossings

*For any* sequence of battery readings for a Unit and any set of registered thresholds, a battery trigger is emitted for threshold `T` exactly when a reading moves from `≥ T` to `< T`.

**Validates: Requirements 4.1**

### Property 11: Rejection_Streak escalates at three

*For any* sequence, for one Incident, of approved Tool_Calls (with and without commands), Policy_Gate rejections, `CMD_REJECTED` events for commands of earlier approved Tool_Calls, and Incident_Retry actions, delivered inside and between cycles, `rejection_streak` equals an independent count of rejections since the later of the latest retry and the latest approved Tool_Call whose command has not been answered with `CMD_REJECTED`; the Incident becomes `NEEDS_OPERATOR`, and any cycle for it ends, exactly when that count reaches 3; and no other sequence sets `NEEDS_OPERATOR`.

**Validates: Requirements 4.5, 24.1**

### Property 12: At most one reasoning cycle, in arrival order

*For any* sequence of trigger arrival times and cycle durations on a fake Clock, no two reasoning cycles overlap, cycles start in trigger arrival order, and each queued trigger's cycle starts within 1 s of the previous cycle's end.

**Validates: Requirements 4.9**

**Policy_Gate**

### Property 13: Gate results are well formed, deterministic, and pure

*For any* gate (base, PTC_Gate, UTM_Gate), ProposedAction, snapshot, and Clock value, `validate_action` returns exactly one Validation_Result with a single reason code that is `APPROVED` if and only if `approved` is true, a non-empty message, and the action's identifier; calling it twice on equal inputs returns equal results, and the snapshot is equal before and after.

**Validates: Requirements 5.1, 5.9**

### Property 14: Core rules match the reference predicate and order

*For any* generated snapshot (any Unit Nodes, Edges, statuses with and without Stale, batteries 0–100, Flight_Levels null/150/300/other, any Locked_Edges subset, any Vertical_Conflict_Band 0–1,000) and any ProposedAction (including unregistered tools, schema-invalid arguments, unknown identifiers, Routes of 1–8 waypoints with non-adjacent and non-Grid entries, `RECOVER`, and failed-party exemptions), the base gate's core result for every action other than `HALT` (including any set and clear Halt_Latches) is `APPROVED` exactly when the independent core reference predicate reports no violation, and otherwise its reason code is the first violated code in the order `INVALID_ACTION`, `HALT_LATCHED`, `UNIT_UNAVAILABLE`, `BATTERY_LOW`, `EDGE_LOCKED`, `EDGE_CONFLICT`, with the failed-party exemption for `from_unit` and `outgoing_unit`.

**Validates: Requirements 3.5, 5.2, 5.3, 5.4, 5.5, 5.6, 5.10, 5.15**

### Property 15: Subclasses cannot weaken the core rules

*For any* gate subclass (PTC_Gate, UTM_Gate), ProposedAction other than `HALT`, and snapshot, if the core rules reject the action then the subclass rejects it with the same reason code and its domain hook is not invoked; and the subclass approves only if both the core rules and the domain hook approve. (`HALT` is covered by Property 60.)

**Validates: Requirements 5.7, 5.8**

### Property 16: Rule errors fail closed

*For any* ProposedAction and snapshot, if a core rule or the domain hook raises an exception, `validate_action` returns a rejected result with reason code `GATE_ERROR`, and the Command_Publisher publishes zero messages for that action.

**Validates: Requirements 5.11**

### Property 17: Altitude-aware conflict equals strict 2D on the ground

*For any* snapshot in which every Unit's Flight_Level is null, any ROUTE command without `flight_level_ft`, and any Vertical_Conflict_Band from 0 to 1,000, the `EDGE_CONFLICT` outcome equals the strict 2D predicate "the Route shares a Node or Edge with another Unit's Occupied element".

**Validates: Requirements 5.12**

**Command publishing**

### Property 18: Nothing reaches a cmd topic without a matching approval

*For any* sequence of actions presented to the Command_Publisher with arbitrary Validation_Results (rejected, approved for another action id, approved with a digest that differs because the tool name, arguments, or commands were altered, or approved for an action id already published), the number of messages published to any `.../cmd` topic for each such action is zero and an `UNGATED_ACTION` entry is logged; only actions carrying their own unaltered approved result, published for the first time, produce messages.

**Validates: Requirements 4.3, 6.1, 6.2, 6.3, 6.5**

### Property 19: Published ROUTE commands match the approved action

*For any* approved action that produces a `ROUTE` (`dispatch_unit`, `handoff_manifest`, `launch_dfr_sortie`, `execute_bingo_fuel_rth`), the Command_Publisher sends exactly one `ROUTE` to `fleet/units/{unit_id}/cmd` at QoS 1 whose waypoints equal the approved Route (the supplied route for sorties, the Path_Planner Route otherwise), whose `flight_level_ft` and `end_action` follow the tool (none/`HOLD` for `dispatch_unit` and `handoff_manifest`; supplied FL/`HOLD` for sorties; current FL or 300/`LAND` for RTH), and *for any* sequence of such actions all command identifiers are distinct.

**Validates: Requirements 6.4, 14.5, 16.4, 16.6**

**Edge devices (conformance suite)**

### Property 20: Valid Routes execute with a consecutive event stream

*For any* device adapter (Virtual_Hardware_Simulator, firmware host driver, MAVLink_Bridge with a fake vehicle) and any valid Route from the current Node, an `IDLE` device enters `MOVING`, publishes `NODE_REACHED` for each waypoint after the first in order, then `ROUTE_COMPLETE` with the command id, and ends `IDLE`; and across all published telemetry and events the sequence numbers increase by exactly one.

**Validates: Requirements 7.1, 7.7**

### Property 21: Invalid commands leave the device unchanged

*For any* device adapter, device state, and command that fails its schema, does not start at the current Node, has non-adjacent waypoints, arrives while `MOVING` (`ROUTE`/`AUX_ACTION`), is neither `RECOVER` nor `HALT` while `FAULTED` (reason `UNIT_FAULTED`), is `RECOVER` while not `FAULTED`, or (bridge only) lacks `flight_level_ft`, the device publishes `CMD_REJECTED` with the command id, and its Unit_Status, propulsion state, and (bridge) MAVLink output are unchanged.

**Validates: Requirements 7.2, 7.5, 9.9, 10.5**

### Property 22: Device Flight_Level reporting

*For any* device adapter and any accepted `ROUTE` with or without `flight_level_ft` and with `end_action` `HOLD` or `LAND`, the reported Flight_Level equals `flight_level_ft` while `MOVING`, while `FAULTED`, and while `IDLE` at the final Node with `HOLD`, and is null after reaching the final Node with `LAND` or after completing a `ROUTE` with no `flight_level_ft`.

**Validates: Requirements 7.12**

### Property 23: Wayside state machine matches the reference

*For any* sequence of button-down/up times, connectivity changes, and received payloads on `fleet/sectors/{zone}/cmd` (valid `COMPLETE`, valid `PAD_STATE`, malformed JSON, schema-invalid, wrong command for the role), the Wayside_Firmware logic and the simulated wayside publish exactly the alerts the reference model publishes (`SHORT` on a 50 ms–2 s release while green and connected, `LONG` at the 2 s mark while green and connected, none for presses that began red, none while disconnected and none queued) and their LED states equal the reference after every input.

**Validates: Requirements 8.1, 8.2, 8.3, 8.4, 8.6, 8.7**

### Property 24: Pad state derivation

*For any* snapshot and pad Node (A1 or A4), `pad_state` returns `OCCUPIED` if a Unit with null Flight_Level is stopped at the Node, else `INBOUND` if an approved incomplete `ROUTE` with `end_action` `LAND` ends at the Node, else `CLEAR`; and *for any* sequence of snapshots, a `PAD_STATE` action is submitted exactly when the derived value changes (and once at startup).

**Validates: Requirements 8.9**

### Property 25: Bridge position mapping

*For any* Grid_Origin (NED or latitude/longitude), Cell_Size in [5, 500] m, valid Node_Tolerance, and position, a position within Node_Tolerance of Node (c, r) maps to that Node with an empty Edge; a position farther than Node_Tolerance from every Node and within Node_Tolerance of the segment of an Edge incident to the last Node maps to that Edge; every other position is unmatched; and converting each Node's mapped coordinates through the latitude/longitude path returns that Node.

**Validates: Requirements 9.2, 9.3**

### Property 26: Bridge telemetry value conversion

*For any* altitude in metres, valid Flight_Level_Quantum `q`, and landed state, the reported Flight_Level is null when landed and otherwise `clamp(floor(alt × 3.28084 / q + 0.5) × q, 0, 10000)`; and *for any* sequence of `battery_remaining` readings from BATTERY_STATUS or SYS_STATUS (including −1), the reported battery is the last valid value, or 0 before the first valid value.

**Validates: Requirements 9.5, 9.6**

### Property 27: Bridge mission construction

*For any* valid `ROUTE` with `flight_level_ft` and either `end_action`, the uploaded mission contains one `MAV_CMD_NAV_WAYPOINT` per waypoint after the first (one at the current Node for a single-waypoint Route), each at its Node's mapped position and at `flight_level_ft × 0.3048` m, followed by one `MAV_CMD_NAV_LAND` at the final Node exactly when `end_action` is `LAND`.

**Validates: Requirements 9.8**

### Property 28: The bridge never originates commands

*For any* interleaving of MAVLink inputs (positions, heartbeats, COLLISION, DISTANCE_SENSOR, acks, landed states) and `cmd` payloads (valid and invalid), the MAVLink_Bridge publishes zero messages to any `.../cmd` topic, sends no MAVLink command for a `cmd` payload that failed parsing, and every MAVLink mission or mode command it sends carries a provenance of a parsed `cmd` command id or a hold cause (position loss, obstacle, `HALT`, MQTT loss).

**Validates: Requirements 9.14, 9.15**

**Configuration, operators, Dashboard controls**

### Property 29: Startup validation names every invalid setting

*For any* combination of Core_Engine settings (Run_Mode, Active_App, hosted flag, operator token presence, Vertical_Conflict_Band, step interval, Airborne_Drain, Overwatch_Duration, Recovery_Wait_Timeout, Cycle_Token_Cap, Cycle_Rate_Limit, Run_Token_Budget, Control_Rate_Limit, LLM_MAX_OUTPUT_TOKENS, presence of a registered Scripted_Fallback_Policy) and MAVLink_Bridge settings, startup succeeds exactly when every setting is valid and the combination is permitted (no `HARDWARE` when hosted, token present in `HARDWARE`, bridge only in non-hosted `HARDWARE`, Run_Token_Budget ≥ Cycle_Token_Cap, a fallback policy registered); otherwise the process exits non-zero before any Broker or Dashboard connection, with an error naming each invalid setting (and the Active_App for a missing fallback policy). Absent token-limit settings take their defaults.

**Validates: Requirements 9.16, 10.14, 11.2, 11.3, 12.9, 18.9, 26.1, 26.2, 26.8**

### Property 30: Operator and Judge actions apply only when valid

*For any* snapshot and simulator state, and any Clear_Obstacle, Restore_Unit, `unit.halt`, `unit.recover`, `unit.release`, or Judge_Control_Bar action with arbitrary arguments, a valid action has its specified effect. Clear_Obstacle removes the Edge whatever its lock reason and, in App 2, closes its TFR in the same update; Restore_Unit sets the confirmed Node and `IDLE`. An invalid action is rejected with reason code `BAD_ARGUMENT` and an error naming the invalid argument, and leaves the World_State_Graph and simulator unchanged. Invalid means an Edge outside the Grid or one that is neither locked nor holding a placed obstacle, an unknown or missing Unit (including for `unit.halt`, `unit.recover`, `unit.release`), a battery level that is not an integer 0–100, killing a killed Unit, Restore_Unit on a Unit not `AWAITING_RESTORE` or onto an Occupied or non-Grid Node, or `unit.release` of a Unit with no Halt_Latch. A rejected E_Stop, Unit_Recover, or Unit_Release publishes no command and starts no reasoning cycle.

**Validates: Requirements 10.1, 10.2, 10.7, 10.8, 12.8, 17.5, 25.3, 25.12**

### Property 31: Dashboard control allow-list

*For any* JSON message received on the Dashboard WebSocket, any Run_Mode, and any session authentication state, the Core_Engine executes the message only if it is on the allow-list for the Run_Mode. In SIM the allow-list is the Judge_Control_Bar actions of 12.4 (including `sim.run_scenario` and `sim.cancel_scenario`) plus the Operator_Actions. In HARDWARE it is only the Operator_Actions (Clear_Obstacle, Restore_Unit, `incident.retry`, `incident.cancel`, `unit.halt`, `fleet.halt_all`, `unit.recover`, `unit.release`, `fleet.release_all`) from a session that presented the operator token. Every other message is rejected with an error to that session (`SIM_DISABLED` for simulator controls in HARDWARE), executes no Tool_Call or command, and leaves the World_State_Graph unchanged.

**Validates: Requirements 11.5, 11.6, 11.7, 24.9, 25.7, 25.13**

**Virtual_Hardware_Simulator**

### Property 32: Simulated motion and obstacles

*For any* step interval in [0.5, 10] s, valid Route of k Edges, and optional obstacle placed on a Route Edge at any time before the Unit leaves that Edge, a simulated Unit without an obstacle reaches the final Node after exactly k step intervals; with an obstacle, it halts on that Edge without reaching the far Node, keeps its Flight_Level, and publishes `FAULT_OBSTACLE` with that Edge_ID.

**Validates: Requirements 12.3, 12.5**

### Property 33: Simulated battery

*For any* initial battery level, Judge-set level, Airborne_Drain in 0–10, and number of steps, the next telemetry after a Judge set reports the set level, and after k steps Airborne the level is `max(0, b − k × drain)`, while a ground Unit's level is unchanged by steps.

**Validates: Requirements 12.10, 12.11**

### Property 34: Reset restores the canonical state

*For any* sequence of simulator operations, Tool_Calls, and events, a reset yields Unit 1 at A1 and Unit 2 at A4, both `IDLE` with null Flight_Levels and 100% battery, no Locked_Edges, Reserved_Edges, Flight_Plans, active TFRs, Overwatch_Station assignments, Recovery_Pending records, Halt_Latches, placed obstacles, or Incidents (open or terminal), a green wayside LED, and no command published by the cancelled reasoning cycle after the reset began; the run's LLM token total and the `AgentMode` are the same before and after the reset.

**Validates: Requirements 12.7**

**Dashboard view models**

### Property 35: View models show every required item

*For any* snapshot of either app, the map view model contains all 16 Nodes and 24 Edges, every Unit with its alias, status, Stale flag, battery, Flight_Level when not null, a "HALT LATCHED" badge exactly when its Halt_Latch is set, and its Recovery_Pending (causes, blocker, `RECOVERY_TIMEOUT` marker) when one exists, every Locked_Edge marked red, and every Open_Incident with its status and, when `AGENT_TIMEOUT`, its Agent_Timeout_Cause; the Operator controls list contains Incident_Cancel for every Open_Incident, Incident_Retry exactly for `NEEDS_OPERATOR` and `AGENT_TIMEOUT` Incidents, Unit_Recover for every `FAULTED` Unit, Release for every latched Unit, and the 10.11/10.17 options for every timed-out Recovery_Pending; the App 1 view model has one SLA row (id, class, Custody_Unit or none, elapsed) per undelivered, uncancelled Manifest; and the App 2 view model has one TFR polygon per active TFR labelled with its full reason, and one overwatch row per Open_Incident with assigned alias or "none", badge when assigned, and accumulated time against the Overwatch_Duration.

**Validates: Requirements 4.12, 10.10, 10.11, 10.17, 13.1, 15.7, 19.2, 19.7, 24.10, 25.15**

### Property 36: Trace items arrive in emission order

*For any* sequence of emitted model texts, Tool_Calls, and Validation_Results, every connected session receives them in emission order, each Tool_Call item with its tool name and arguments and each Validation_Result item with its approved flag, reason code, and message.

**Validates: Requirements 13.3**

### Property 37: Display formatting

*For any* Edge state, the App 1 block color is red when locked (whether or not reserved), else cyan when reserved, else emerald; *for any* Flight_Level, the badge is `GND` for null and `FL{n}` for integer n (so `FL150`, `FL300`); *for any* battery level, `BINGO` is shown exactly when the level is below 35; and *for any* non-negative whole number of seconds s, `mmss(s)` is `MM:SS` with `MM = s // 60` (at least two digits, continuing past 59) and `SS = s % 60` zero-padded.

**Validates: Requirements 15.6, 19.1, 19.3, 19.4**

### Property 38: Response stopwatch freezes at first overwatch

*For any* timeline of Incident statuses, handoffs, level changes, and Overwatch_Established intervals on the Core Clock, the stopwatch value equals `now − created_at` until the first moment the station is Overwatch_Established or the Incident is cancelled, whichever comes first, whatever the Incident status in between; it equals `first_established_at − created_at` from first overwatch on, including after `COMPLETE` or `CANCELLED`; and for an Incident cancelled before any overwatch it equals `cancelled_at − created_at` from the cancellation on.

**Validates: Requirements 19.5, 19.6, 19.9**

**App 1: Yard_Dispatcher**

### Property 39: PTC_Gate matches its reference predicate

*For any* generated App 1 state (snapshot plus Manifests and Reserved_Edges) and any `dispatch_unit`, `lock_corridor_edge`, `assign_manifest`, `handoff_manifest`, or `complete_dock_delivery` Tool_Call, the PTC_Gate approves exactly when the independent reference predicate (core rules plus `INVALID_ACTION`, `ALREADY_ASSIGNED`, `HANDOFF_NOT_PERMITTED` with a latched `from_unit` counted as failed, `BATTERY_HEAVY_MIN` with 30 passing, `BLOCK_RESERVED` excluding the commanded Unit's own reservations, `INVALID_ACTION` for delivered or cancelled Manifests, and `NOT_AT_DOCK` keyed on the Manifest_Route_Command) reports no violation, and every rejection's reason code is one the predicate reports as violated.

**Validates: Requirements 14.3, 14.4, 14.8, 14.9, 15.1, 15.5, 21.2**

### Property 40: Custody invariant

*For any* sequence of approved and rejected Manifest Tool_Calls, Unit events, and Incident_Cancel actions, every assigned Manifest that is not cancelled has exactly one Custody_Unit in every snapshot, every cancelled Manifest has none, an approved `assign_manifest` sets custody and `IN_PROGRESS`, an approved `handoff_manifest` moves custody to `to_unit` in one commit, and a rejected Tool_Call leaves every Manifest's Custody_Unit, Manifest_Route_Command, and delivery state unchanged.

**Validates: Requirements 14.2, 14.5, 14.6, 24.4**

### Property 41: SLA classification

*For any* Incident creation time and approval time of `complete_dock_delivery`, the recorded elapsed time equals their difference, the SLA result is `MET` exactly when the elapsed time is at most 120 s, the Incident becomes `COMPLETE`, and exactly one `COMPLETE` command is published to `fleet/sectors/D2/cmd`.

**Validates: Requirements 14.7**

### Property 42: Reservation lifecycle

*For any* sequence of approved `dispatch_unit`/`handoff_manifest` actions and Unit events, a Unit's Reserved_Edges equal the Edges of its last approved Route minus the Edges released since: `NODE_REACHED` releases only the Edge from the previous Node to the reached Node; `ROUTE_COMPLETE`, `HALTED`, `CMD_REJECTED` for the Unit's last `ROUTE`, a `HALT_LATCHED` publish refusal, `FAULTED`, `OFFLINE`, and Stale release all; the release on fault, offline, Stale, `HALTED`, or `CMD_REJECTED` is committed before the next reasoning cycle starts; Incident_Cancel releases nothing; and Locked_Edges are unaffected by any release.

**Validates: Requirements 6.8, 15.2, 15.3, 15.4, 15.8, 15.10, 15.11, 24.4**

### Property 43: Block exclusivity

*For any* sequence of approved and rejected `dispatch_unit`, `assign_manifest`, and `handoff_manifest` Tool_Calls and Unit events, no snapshot has an Edge in the Reserved_Edges of more than one Unit.

**Validates: Requirements 15.9**

**App 2: Drone_DFR_UTM**

### Property 44: UTM_Gate matches its reference predicate

*For any* generated App 2 state (snapshot plus Flight_Plans, active TFRs, and Overwatch_Stations) and any built-in or App 2 Tool_Call, the UTM_Gate approves exactly when the independent reference predicate (core rules plus `FLIGHT_PLAN_REQUIRED`, `INVALID_ACTION` for sortie FL/route, vertiport, TFR edge/reason, and handoff arguments, `ROUTE_INVALID` against Open_Incidents, `HANDOFF_NOT_PERMITTED` with a latched `outgoing_unit` counted as failover, relief `UNIT_UNAVAILABLE` (latched relief is unavailable), `BINGO_FUEL` with 35 passing and RTH and `outgoing_unit` exempt, `TFR_ACTIVE`, `ALTITUDE_CONFLICT` excluding the commanded Unit's own Flight_Plan, and `RELIEF_NOT_ON_STATION` for planned relief only) reports no violation; every rejection's reason code is one the predicate reports; and when several of `BINGO_FUEL`, `TFR_ACTIVE`, `ALTITUDE_CONFLICT` are violated, the code is the first in that order.

**Validates: Requirements 16.2, 16.3, 16.7, 16.9, 17.1, 17.4, 17.6, 17.7, 17.10, 18.1, 18.2, 18.3, 18.4, 21.2**

### Property 45: Flight_Plan lifecycle

*For any* sequence of approved `launch_dfr_sortie`/`execute_bingo_fuel_rth` actions and Unit events, a Unit's Flight_Plan is replaced by the approved Route's Nodes and Edges at the command's Flight_Level before the `ROUTE` is published; `NODE_REACHED` releases only the previous Node and the Edge joining it to the reached Node; and `ROUTE_COMPLETE`, `HALTED`, `CMD_REJECTED` for the Unit's last `ROUTE`, `FAULTED`, `OFFLINE`, `AWAITING_RESTORE`, or Stale clears it; Incident_Cancel leaves it unchanged.

**Validates: Requirements 16.10, 16.11, 16.12, 24.5**

### Property 46: Flight_Plan separation

*For any* sequence of approved and rejected `launch_dfr_sortie`, `execute_bingo_fuel_rth`, and `handoff_overwatch_station` Tool_Calls and Unit events, and any Vertical_Conflict_Band, no snapshot has a Node or Edge in the Flight_Plans of two Units whose Flight_Plan Flight_Levels are in Vertical_Conflict.

**Validates: Requirements 17.9**

### Property 47: Overwatch_Station assignment invariant

*For any* sequence of approved and rejected App 2 Tool_Calls and Unit events, each Overwatch_Station has at most one assigned Unit in every snapshot; the assignment changes only on an approved first sortie to the Sector (when unassigned), an approved handoff (to `relief_unit`, with `IN_PROGRESS`, in one commit, publishing no command), an approved RTH of the assigned Unit (cleared, accumulated time unchanged), Incident completion, publish-failure rollback, `CMD_REJECTED` rollback, Incident_Cancel (cleared, accumulation stopped), or reset; a rejected Tool_Call, an E-Stop, or a Unit becoming `FAULTED`, `OFFLINE`, `AWAITING_RESTORE`, or Stale leaves every assignment unchanged.

**Validates: Requirements 16.5, 16.8, 18.5, 18.6, 18.11, 24.5**

### Property 48: Overwatch accumulation and completion

*For any* timeline on a fake Clock of station assignment, Unit status, Node, and Flight_Level, an Incident's accumulated overwatch time equals the total Clock time during which its station was Overwatch_Established (at FL150 or FL300), never decreases or resets on handoffs, lapses, or `CMD_REJECTED` rollbacks, and when it reaches the Overwatch_Duration the Open_Incident becomes `COMPLETE` within 1 s, whatever its status (including `NEEDS_OPERATOR` and `AGENT_TIMEOUT`), with accumulation stopped and the assignment removed in one commit, followed by one gated `COMPLETE` to `fleet/sectors/D2/cmd`.

**Validates: Requirements 18.7, 18.8**

### Property 49: Publish failure rolls back App 2 state

*For any* App 2 state and approved `launch_dfr_sortie` or `execute_bingo_fuel_rth` whose `ROUTE` publish fails because the Broker is down, the Unit's Flight_Plan, the Overwatch_Station assignment, and the Incident status after rollback equal their values before the approval, restored in one commit.

**Validates: Requirements 16.13**

**Architecture enforcement**

### Property 50: Boundary_Check finds every injected violation

*For any* generated repository tree of syntactically valid clean modules into which a random set of violations is injected, `run_boundary_check` reports exactly the injected violations with their file paths and line numbers (or subclass and method names), and reports none for the clean tree. The app suites' boundary test fails if and only if at least one violation exists. The injected violations are drawn from: app MQTT import, app publish call, app `fleet/.../cmd` literal or f-string, core importing an app, cross-app import, gate subclass overriding `validate_action` or a core rule directly or through an intermediate class, app use of a private Command_Publisher member, bridge publish outside its publisher or to a `/cmd` topic, runner module importing an MQTT library, calling publish, or importing the Command_Publisher module or the Foreman tool-execution path, and unparseable module.

**Validates: Requirements 20.2, 20.3, 20.4, 20.5, 20.6, 20.7, 20.8, 20.9, 20.10**

**Planner and gate agreement**

### Property 51: Planned Routes pass the spatial core rules

*For any* snapshot, Vertical_Conflict_Band, and Path_Planner-routed Tool_Call (`dispatch_unit`, `handoff_manifest`, `execute_bingo_fuel_rth`) whose commanded Unit's start Node is not Occupied by the other Unit in Vertical_Conflict with the commanded Flight_Level, if the Path_Planner returns a Route then the core gate does not reject the resulting action with `EDGE_LOCKED` or `EDGE_CONFLICT`.

**Validates: Requirements 3.2, 5.2, 5.3**

**Demo_Scenario_Runner**

### Property 52: Scenario controls are disabled in HARDWARE

*For any* `sim.run_scenario` or `sim.cancel_scenario` message with any arguments (registered, unregistered, or malformed `scenario_id`), any session authentication state, and any World_State_Graph snapshot in `HARDWARE` mode, the Core_Engine rejects the control with `SIM_DISABLED`, and the World_State_Graph snapshot and the Scenario_Status are unchanged.

**Validates: Requirements 11.5, 11.7, 21.13**

### Property 53: Unknown or malformed scenario IDs are rejected

*For any* runner state and any `sim.run_scenario` in `SIM` mode whose `scenario_id` is missing, not a string, or not a registered id, the Core_Engine rejects the control with `BAD_ARGUMENT` and a message naming the id. The running scenario (if any), its Scenario_Status, the simulator, and the World_State_Graph are unchanged.

**Validates: Requirements 22.4, 21.13**

### Property 54: The runner follows the scenario state machine

*For any* catalogue of valid specs and any sequence of runs, World_State_Graph changes (each step's predicate holding at a generated change or never), port results, and Clock advances, the runner's Scenario_Status sequence equals that of the independent reference model in `boneyard_testkit.reference_runner`. In particular:

- The status is `IDLE` until the first run.
- A run has step 1 "Resetting simulation" and then the spec's steps as steps 2 to `total_steps = 1 + len(steps)`, in order.
- Each step's action is executed exactly once, never before its `wait_for` holds on a committed snapshot, and with zero Clock advance after the first holding snapshot.
- A step with no action completes when its predicate holds.
- The run becomes `COMPLETED` after the last step.
- A terminal status is kept until the next run.
- `sim.cancel_scenario` with no run `RUNNING` returns the current status unchanged.

**Validates: Requirements 22.3, 22.5, 22.6, 22.12, 22.18, 22.19**

### Property 55: At most one run, and no action after cancellation

*For any* interleaving, from any number of sessions, of `sim.run_scenario`, `sim.cancel_scenario`, Judge resets, World_State_Graph changes, and Clock advances, at most one run is `RUNNING` at any time, and every session observes the same Scenario_Status. A run that is cancelled by `sim.cancel_scenario`, by a new `sim.run_scenario`, or by a Judge reset has status `CANCELLED` before the request is handled. The recording port then sees zero further Scenario_Action calls from that run, including an action whose `wait_for` had already held. The runner's own step-1 reset never cancels its run.

**Validates: Requirements 22.3, 22.11, 22.16, 22.17, 21.14**

### Property 56: Every failure path ends the run FAILED

*For any* run and step, if the step's `wait_for` has not held within its timeout on the Clock, or the port rejects the step's action, or the predicate raises, or the Scenario_Incident enters `NEEDS_OPERATOR`, `AGENT_TIMEOUT`, or `CANCELLED` after step 1, then the Scenario_Status becomes `FAILED`. Its `error` names the step index and label and, respectively, the timeout, the rejection reason, the predicate error, or the Incident status. The fail-fast transition happens on the same committed change. No further Scenario_Action is executed. `WAITING_FOR_UNIT` alone never fails the run before the step timeout.

**Validates: Requirements 22.7, 22.8, 22.9, 22.10, 21.14**

### Property 57: The runner only acts through the control port

*For any* sequence of runs, cancellations, World_State_Graph changes, and Clock advances, the runner makes zero MQTT publishes (spy transport), submits zero Tool_Calls (spy tool executor and spy Command_Publisher), and its only outbound calls are `ScenarioActionPort.execute` with actions taken from the running spec. Each such call is validated by the same `ControlService` handler, with the same outcome, as the equivalent Judge or Operator control on the same state.

**Validates: Requirements 22.15, 22.18, 21.14**

### Property 58: Scenario catalogue validation at startup

*For any* generated catalogue of Demo_Scenario_Specs with a random set of defects injected (duplicate or empty `id`, empty `title`, no steps, a step with neither `wait_for` nor `action`, a label outside 1–80 characters, a timeout outside 1–7,200 s), startup fails before any Broker or Dashboard connection if and only if at least one defect exists, and the error message names the scenario and step of every defect.

**Validates: Requirements 22.2**

### Property 59: Catalogue and status reach every session

*For any* catalogue, sequence of Scenario_Status changes, and session connect and reconnect times, every `hello` (and reconnect `snapshot`) contains the catalogue in registration order (`id`, `title`, `description`) and the Scenario_Status current at send time. Every connected session receives one `scenario_status` message per status change or step start, in order, and each session's last received Scenario_Status equals the runner's current status.

**Validates: Requirements 22.13, 22.14, 22.17**

**E-Stop and Halt_Latch (D18 B)**

The D18 update adds Properties 60–72. Reflection merged 5.13, 5.14, and 21.17 into one HALT property (60); 5.16, 5.17, 6.8, 1.14, 25.9, 25.17, and 21.26 into one latch sequence property (61); 7.14–7.17 and 9.20 into one device conformance property (62); 14.10–14.13 and 21.19 into one Manifest_Route_Command property (63); 24.1–24.8 and 21.18 into one incident-resolution property (67); the Recovery_Pending criteria and 21.21 into one property (69); the token and rate criteria and 21.22 into one property (70); and the control rate criteria and 21.23 into one property (72). 5.15 joins the core model Property 14. Timing bounds (50 ms, 100 ms, 200 ms), the Recovery_Wait_Timeout marking, banners, and Dashboard rendering (21.25) are example or Vitest tests.

### Property 60: HALT is always approved and never consults the domain hook

*For any* gate (`BasePolicyGate`, PTC_Gate, UTM_Gate) with a recording domain-rule hook, any snapshot (any Unit_Status, Stale flag, Halt_Latch, battery, Locked_Edges, Reserved_Edges, Flight_Plans, TFRs, and occupancy), and any Clock value, a well-formed `HALT` naming `unit1` or `unit2` is approved with reason code `APPROVED`, a malformed `HALT` or one naming another Unit is rejected with `INVALID_ACTION`, and the hook records zero invocations for any `HALT`.

**Validates: Requirements 5.7, 5.13, 5.14, 21.17, 25.4**

### Property 61: A latched Unit receives no command other than HALT

*For any* gate and *for any* sequence of E_Stop and Unit_Release controls (including releases of unlatched Units), simulation resets, scripted Tool_Calls, Clear_Obstacle and Unit_Recover controls, automatic `RECOVER` actions, Unit events (including `STATUS_OFFLINE`, `POSITION_LOST`, `HALTED`, `RECOVERED`), Restore_Unit, Incident_Retry and Incident_Cancel, actions approved before an E_Stop and published after it, and Clock advances: zero commands other than `HALT` are published to a Unit while its Halt_Latch is set; every non-`HALT` action targeting a latched Unit is rejected `HALT_LATCHED` by the gate (unless `INVALID_ACTION`) or refused `HALT_LATCHED` by the Command_Publisher; the latch is set in a commit before the E_Stop's `HALT` is published; it is cleared only by Unit_Release or a reset; a latched Unit is never an Available_Unit; and `unit.release` of an unlatched Unit is rejected `BAD_ARGUMENT` and changes nothing.

**Validates: Requirements 1.14, 5.16, 5.17, 6.8, 25.9, 25.10, 25.11, 25.12, 25.17, 21.26**

### Property 62: Devices obey HALT in every state

*For any* device adapter (Virtual_Hardware_Simulator, firmware host driver, MAVLink_Bridge with a fake vehicle), any reachable device state (`IDLE` at a Node, `MOVING` at or between Nodes, the MQTT-loss hold, a `RECOVER` leg, `FAULTED` from an obstacle or a prior `HALT`), and a schema-valid `HALT`, the device stops and holds, publishes exactly one `HALTED` with the `HALT`'s command id, last Node, current Edge_ID (empty at a Node), and Flight_Level, keeps its Flight_Level, publishes no `FAULT_OBSTACLE`, and executes none of the discarded waypoints afterwards. Its resulting status is `IDLE` when stopped at a Node (for the bridge, a position matched to a Node), `FAULTED` halted on the Edge when on an Edge, and `FAULTED` when it was `FAULTED`; while `FAULTED` it rejects every command except `RECOVER` and `HALT` with `UNIT_FAULTED`.

**Validates: Requirements 7.5, 7.14, 7.15, 7.16, 7.17, 9.7, 9.20, 12.2**

**App 1 completion and reservations (D18 C, D)**

### Property 63: Completion is tied to the current Manifest_Route_Command

*For any* sequence of approved and rejected Manifest Tool_Calls, `dispatch_unit` and `handoff_manifest` approvals (including `dispatch_unit(u, D2)` from D2), `ROUTE` commands, and `ROUTE_COMPLETE` events with generated command identifiers (published before custody was acquired, for other command identifiers, and after a handoff), the Manifest_Route_Command always equals the id of the latest approved D2 `ROUTE` for the current Custody_Unit issued after custody was acquired (none right after a handoff until its derived `ROUTE` is approved), and `complete_dock_delivery` is approved only when the Custody_Unit is at D2 and its last `ROUTE_COMPLETE` with final Node D2 carries that id.

**Validates: Requirements 14.8, 14.10, 14.11, 14.12, 14.13, 21.19**

### Property 64: No Reserved_Edges between CMD_REJECTED and the next approved ROUTE

*For any* sequence of approved and rejected `dispatch_unit`, `assign_manifest`, and `handoff_manifest` Tool_Calls and Unit events including `CMD_REJECTED` (for the last `ROUTE` and for older commands) and `HALTED`, no snapshot taken after a Unit's `CMD_REJECTED` for its last `ROUTE` command and before a later `ROUTE` for that Unit is approved shows any Reserved_Edges for that Unit.

**Validates: Requirements 15.10, 15.12, 21.20**

**App 2 rollback (D18 D)**

### Property 65: No Flight_Plan between CMD_REJECTED and the next approved ROUTE

*For any* sequence of approved and rejected `launch_dfr_sortie`, `execute_bingo_fuel_rth`, and `handoff_overwatch_station` Tool_Calls and Unit events including `CMD_REJECTED` and `HALTED`, no snapshot taken after a Unit's `CMD_REJECTED` for its last `ROUTE` command and before a later `ROUTE` for that Unit is approved shows a Flight_Plan for that Unit.

**Validates: Requirements 16.12, 16.15, 21.20**

### Property 66: CMD_REJECTED rolls back only what the approval set

*For any* App 2 state, approved `launch_dfr_sortie` or `execute_bingo_fuel_rth`, and any interleaving of later handoffs, completions, cancellations, and overwatch ticks before the Unit answers that command with `CMD_REJECTED`, the rollback clears the Unit's Flight_Plan; it restores the Overwatch_Station assignment and Incident status to their pre-approval values in one commit exactly when the Incident is still open and both still hold the values the approval set, and otherwise leaves them unchanged; and the accumulated overwatch time is the same before and after the rollback.

**Validates: Requirements 16.14, 18.11**

**Incident resolution and agent scheduling (D18 A)**

### Property 67: Operator Incident resolution

*For any* sequence of alerts, Incident_Retry and Incident_Cancel controls (valid and invalid identifiers, statuses, and reasons), gate rejections, `CMD_REJECTED` events, LLM errors and timeouts, completions, and Clock advances: Incident_Retry is accepted only from `NEEDS_OPERATOR` or `AGENT_TIMEOUT` and sets `IN_PROGRESS` when the Incident has a Holding_Unit and `OPEN` otherwise, with the Rejection_Streak 0, in one commit; Incident_Cancel is accepted only for an Open_Incident with a 1–200 character non-blank reason and sets `CANCELLED` with reason, session, and Clock time together with the app effects (App 1: Manifest cancelled, custody and Manifest_Route_Command cleared, Reserved_Edges unchanged; App 2: assignment removed, accumulation stopped, Flight_Plans unchanged) in one commit; every other attempt is rejected `BAD_ARGUMENT` and changes nothing; a `COMPLETE` or `CANCELLED` status never changes; `COMPLETE` is set only by 14.7 or 18.8; each Sector has at most one Open_Incident in every snapshot; and each accepted Incident_Cancel produces exactly one gated wayside `COMPLETE`, zero Unit commands, and no change to any Unit's status, Node, Edge, or Flight_Level.

**Validates: Requirements 1.13, 24.1, 24.2, 24.3, 24.4, 24.5, 24.6, 24.7, 24.8, 21.18**

### Property 68: Stuck Incidents are not reasoned about

*For any* sequence of trigger events and Incident statuses, a trigger whose Concerned_Incident is `NEEDS_OPERATOR` or `AGENT_TIMEOUT` is logged with its type and Clock time and starts no reasoning cycle; triggers concerning another Open_Incident or none are handled in arrival order under the at-most-one-cycle rule; after a successful Incident_Retry the next cycle for that Incident starts (subject to the rate limit); and App 2 timer completion still completes a stuck Incident.

**Validates: Requirements 4.1, 4.11, 18.8, 24.1**

**Recovery (D18 E)**

### Property 69: Recovery_Pending exists exactly while recovery is blocked

*For any* sequence of obstacle faults, `HALT` commands, E_Stop and Unit_Release controls, Clear_Obstacle actions, Unit movements and Flight_Levels, `STATUS_OFFLINE` events, `CMD_REJECTED` for `RECOVER`, resets, and Clock advances, a Recovery_Pending exists for a Unit if and only if the Unit is `FAULTED`, Clear_Obstacle removed its halted Edge while the far Node was Occupied by another Unit in Vertical_Conflict with it or while its Halt_Latch was set, and since then no approved `RECOVER` for it has been submitted, it has not become `OFFLINE`, and no reset has occurred. The record's blocking status always equals the blocker's current Unit_Status and its causes include `HALT_LATCHED` exactly while the latch is set. No `RECOVER` is submitted while the far Node is so Occupied or the Halt_Latch is set; one is submitted within 1 s once neither holds, unless a `CMD_REJECTED` for `RECOVER` ended automatic recovery for the current fault; and `RECOVERY_BLOCKED` is triggered for a blocked far Node but not for a latch alone.

**Validates: Requirements 10.3, 10.9, 10.10, 10.12, 10.13, 10.15, 10.16, 21.21**

**LLM limits, fallback, and control rate (D18 F)**

### Property 70: Token cap, run budget, and cycle rate limit hold

*For any* generated Cycle_Token_Cap, Cycle_Rate_Limit, and Run_Token_Budget, and any sequence of reasoning cycles against a fake LLM that reports generated token counts within the reserved bounds, together with trigger arrivals and Clock advances: no cycle's token total exceeds the Cycle_Token_Cap; the run's token total never exceeds the Run_Token_Budget; each total equals the sum of provider-reported counts; a request that would exceed the cycle cap is not sent and the cycle's Concerned_Incident becomes `AGENT_TIMEOUT` with cause `TOKEN_CAP` in one commit; no more than Cycle_Rate_Limit LLM_Driven_Cycles start in any 60 s window; and every trigger event is either handled or logged under 4.11, none is dropped, and arrival order is kept.

**Validates: Requirements 4.12, 26.3, 26.4, 26.5, 26.10, 21.22**

### Property 71: Scripted fallback switch and determinism

*For any* Run_Mode, LLM configuration (present or absent), and sequence of cycles that may exhaust the Run_Token_Budget: in `SIM` the agent runs the Scripted_Fallback_Policy from startup when no LLM is configured and from the exhaustion point otherwise, for the rest of the run, and the ended cycle's Concerned_Incident gets a new cycle; in `HARDWARE` no fallback runs, no LLM request is sent, and each affected Concerned_Incident becomes `AGENT_TIMEOUT` with `BUDGET_EXHAUSTED` or `NO_LLM_CONFIGURED`. While the fallback drives, no LLM request is sent, no tokens are added, every Tool_Call goes through the Policy_Gate and Command_Publisher, and *for any* two identical World_State_Graph snapshots, triggers, and tool-result histories, the policy proposes identical Tool_Call sequences.

**Validates: Requirements 26.6, 26.7, 26.9**

### Property 72: Control rate limit with E-Stop exemption

*For any* stream of timestamped Dashboard control messages from one or more sessions (valid, invalid, E_Stop, Unit_Release, and others) and any Control_Rate_Limit from 1 to 100, `unit.halt` and `fleet.halt_all` are never rejected `RATE_LIMITED` and never counted; a non-E_Stop message is rejected `RATE_LIMITED` if and only if its session has already sent Control_Rate_Limit counted messages in the preceding 1 s window; limits are independent per session; and a `RATE_LIMITED` message changes neither the World_State_Graph, the Virtual_Hardware_Simulator, nor the Scenario_Status, and executes no Tool_Call or command.

**Validates: Requirements 25.14, 26.12, 26.13, 21.23**

**Demo readiness (D21)**

Most of Requirements 27–31 and 34 are wiring, scripts, and documentation, so they get example, integration, and live smoke tests (Testing Strategy). Three criteria vary meaningfully with input and get properties.

### Property 73: The Embedded_Broker refuses command publishes from other clients

*For any* set of client identifiers, topics drawn from the five topic kinds (valid and invalid segments), payloads, and subscriptions, a publish on an `EmbeddedBroker` created with `cmd_publisher_client_id = "boneyard-core"` is delivered to every matching subscriber exactly when the topic does not match `fleet/units/+/cmd` or `fleet/sectors/+/cmd` or the publisher is `boneyard-core`; every other publish reaches no subscriber; and an aborted client's Last Will is delivered to every matching subscriber.

**Validates: Requirements 27.4, 27.5**

### Property 74: Wayside COMPLETE is retried exactly once to success

*For any* sequence of Incident completions and cancellations, Broker outages and recoveries, new alerts, resets, and Clock advances, the number of published wayside `COMPLETE` messages per Pending_Wayside_Complete is at most one; it is exactly one when the Broker connection is restored within 300 s of the record and before a new Open_Incident or a reset for that Sector; and no Incident's terminal status changes.

**Validates: Requirements 32.1, 32.2, 32.3, 32.4, 32.5**

### Property 75: A reset discards every pre-reset device message

*For any* interleaving of simulated Unit messages and a Judge reset in which some messages published before the reset are delivered after the `Reset` commit, the snapshot after all deliveries equals the snapshot produced by applying only the messages published after the reset to the canonical state, and every post-reset message is applied.

**Validates: Requirements 33.1, 33.2, 33.4**

## Error Handling

The rule throughout is **fail closed**: on doubt, publish nothing, change no state, and tell the Foreman or the Operator why.

| Condition | Detection | Response | Req |
|---|---|---|---|
| Invalid setting at startup (incl. Recovery_Wait_Timeout, token limits, Control_Rate_Limit) | `BoneyardSettings` + `plugin.validate_settings` collect all errors | Print every invalid setting; exit code 2 before Broker/Dashboard | 10.14, 11.2, 11.3, 12.9, 18.9, 26.2 |
| Active_App registers no Scripted_Fallback_Policy | Plugin loader | Exit code 2 naming the Active_App | 26.8 |
| Duplicate tool name | Registry build | Exit code 2 naming the tool | 4.10 |
| Hosted conf has a bridge or non-loopback listener | Startup self-check parses `mosquitto.hosted.conf` | Exit code 2 | 11.4 |
| Bridge invalid config or wrong mode | `MavlinkBridgeSettings` | Exit code 2 naming each condition, before Broker connect | 9.16 |
| Malformed / oversized / unknown-version / mismatched payload | `MessageCodec.parse` | Log topic + `CodecError`; discard; continue ingress loop | 2.3–2.5 |
| Unknown Unit, Node, Sector, Edge in a parsed message | Reducer | Log, discard; `FAULT_OBSTACLE` with bad Edge still faults the Unit, no lock | 1.10 |
| Out-of-order or duplicate sequence number | Reducer | Discard (except `STATUS_OFFLINE`) | 1.3 |
| Unit telemetry silent > 3 s | `StalenessMonitor` | Mark Stale; trigger Foreman; App 1 releases reservations; App 2 clears Flight_Plan | 1.4, 15.4, 16.12 |
| Unit power or C2 loss | Broker Last Will | `OFFLINE`; failover via handoff tools; `WAITING_FOR_UNIT` if no Unit available | 1.5, 4.7 |
| Unit returns after `OFFLINE` | First telemetry | `AWAITING_RESTORE` until Operator Restore_Unit | 10.6 |
| Planner finds no Route | `ActionResolver` | Tool result `NO_ROUTE` with start and destination; nothing published | 3.4 |
| Gate rejection | `validate_action` | Tool result with code and message; cycle continues; Rejection_Streak 3 → `NEEDS_OPERATOR` | 4.4, 4.5 |
| `CMD_REJECTED` for a command of an approved action | Reducer + app handlers | Trigger; counts toward Rejection_Streak (3 → `NEEDS_OPERATOR`, any cycle for the Incident ended); App 1 releases Reserved_Edges; App 2 clears Flight_Plan and rolls back if values still hold | 4.1, 4.5, 15.10, 16.14 |
| `CMD_REJECTED` for `RECOVER` | RecoveryCoordinator | No further automatic `RECOVER` for this fault; badge + trace within 500 ms; Unit_Recover still offered | 10.13 |
| Trigger for an Incident in `NEEDS_OPERATOR` / `AGENT_TIMEOUT` | CycleRunner | Log type and Clock time; no cycle until Incident_Retry | 4.11 |
| Non-`HALT` command approved before an E-Stop, published after it | Command_Publisher latch check under `publish_lock` | Publish nothing; log `HALT_LATCHED`; tool result `HALT_LATCHED`; App 1 release / App 2 rollback | 6.8 |
| Action targeting a latched Unit | Core rule 2 | `HALT_LATCHED`; nothing published | 5.15 |
| `HALT` for an `OFFLINE` Unit | Gate approves; clean MQTT session | Published but not delivered; latch blocks every later command; Unit returns in `AWAITING_RESTORE` | 5.13, Open Item 15 |
| Clear_Obstacle while the far Node is blocked or the Unit is latched | RecoveryCoordinator | Recovery_Pending with causes; `RECOVERY_BLOCKED` for a blocker; no `RECOVER` until clear; `RECOVERY_TIMEOUT` after the wait timeout with Operator options | 10.9–10.11, 10.15–10.17 |
| Cycle would exceed Cycle_Token_Cap | `TokenBudget.reserve` | Request not sent; cycle ends; Incident `AGENT_TIMEOUT` `TOKEN_CAP` | 26.4 |
| Run_Token_Budget exhausted / no LLM configured | `TokenBudget.reserve` / startup | `SIM`: switch to Scripted_Fallback_Policy, banner, re-run cycle; `HARDWARE`: `AGENT_TIMEOUT` `BUDGET_EXHAUSTED` / `NO_LLM_CONFIGURED` | 26.5–26.7 |
| Provider reports more tokens than reserved | `TokenBudget.settle` | Add actual counts; log `TOKEN_ESTIMATE_EXCEEDED`; next reserve sees true totals | 26.3, Open Item 16 |
| Cycle_Rate_Limit reached | `CycleRateLimiter` | Trigger stays queued; cycle starts at the earliest allowed time; nothing dropped | 26.10 |
| Session exceeds Control_Rate_Limit | `SessionRateLimiter` (stage 0) | `RATE_LIMITED`; no state change; E_Stop exempt | 26.12, 26.13 |
| Invalid Incident_Retry / Incident_Cancel / Unit_Release | `ControlService` validation | `BAD_ARGUMENT` naming identifier and status; no change, no cycle | 24.2, 24.7, 25.12 |
| Exception inside a rule or the domain hook | `validate_action` try/except | `GATE_ERROR`; nothing published; logged with traceback | 5.11 |
| Exception inside an approved action's effect handler | Transaction | Transaction aborted (no commit), result converted to `GATE_ERROR`, nothing published | 5.11, 6.3 |
| Ungated, tampered, or replayed action | `CommandPublisher` checks | `UNGATED_ACTION` log; nothing published | 6.2, 6.5 |
| Broker down at publish time | Transport raises / not connected | Discard, log action id, tool result `PUBLISH_FAILED`; App 2 rollback mutation | 6.6, 16.13 |
| Broker down (Core side) | Transport disconnect | Reconnect with exponential backoff 0.5–5 s, resubscribe; Units go Stale meanwhile, which blocks dispatch through `UNIT_UNAVAILABLE` | 1.4, 5.4 |
| LLM error or no reply in 15 s | `asyncio.wait_for` / provider exception | End cycle; already published commands stay; Incident `AGENT_TIMEOUT` with cause `LLM_ERROR` or `LLM_TIMEOUT` in the same update | 4.6, 4.12 |
| LLM proposes unknown tool or bad arguments | Resolver/gate | `INVALID_ACTION` tool result (counts toward the 3-rejection rule) | 5.6 |
| Dashboard message not allow-listed / unauthenticated / sim control in HARDWARE | WebSocket handler | `control_result` rejected with `NOT_ALLOWED`, `UNAUTHORIZED`, or `SIM_DISABLED`; no state change | 11.5–11.7, 13.9 |
| Invalid Operator or Judge arguments | `ControlService` validation | `control_result` rejected `BAD_ARGUMENT` naming the argument; no state change | 10.2, 10.8, 12.8 |
| Dashboard WebSocket lost | Client | Disconnected indicator ≤ 5 s, controls disabled, values marked not live, retry ≤ 5 s | 13.8 |
| Reset during a reasoning cycle | Cycle runner cancellation token | Pending tool calls dropped before resolve; no publish after reset start; token totals and `AgentMode` kept | 12.7 |
| Incident_Cancel during a reasoning cycle for that Incident | `CycleRunner.cancel_for_incident` | Pending tool calls dropped; no publish for that cycle after the cancel | 24.6 |
| ToF obstacle, ToF error > 50 ms, line lost > 300 ms | Firmware `reflex`/`motion` tasks | Stop motors in the task itself, hazard LEDs, `FAULTED`, enqueue `FAULT_OBSTACLE` QoS 1 | 7.3, 7.4, 7.9, 7.10 |
| Firmware MQTT loss > 2 s while moving | `net` task timer | Stop, discard waypoints, hold until a command after reconnect | 7.6 |
| Wayside not provisioned / bad provisioning | Boot check | No network, button ignored, red blink 1 Hz | 8.12 |
| Wayside press while disconnected | `connected` flag | No alert, LED stays green, nothing queued | 8.6 |
| Bridge position loss, heartbeat loss, ACK timeout, MQTT loss | Bridge timers | Hold mode with 200 ms resend until accepted; `POSITION_LOST` / `STATUS_OFFLINE` / `CMD_REJECTED`; never resume a mission on its own | 9.4, 9.11, 9.13, 9.18, 9.19 |
| Invalid Demo_Scenario_Spec catalogue | `validate_catalogue` at startup | Exit code 2 naming each scenario and step, before Broker/Dashboard | 22.2 |
| `sim.run_scenario` / `sim.cancel_scenario` in HARDWARE | WebSocket handler stage 1 | `control_result` `SIM_DISABLED`; runner and World_State_Graph unchanged | 11.5 |
| Missing, non-string, or unregistered `scenario_id` | WebSocket handler stage 2 | `control_result` `BAD_ARGUMENT` naming the id; running scenario unchanged | 22.4 |
| Step `wait_for` not met before timeout | Runner `_wait` against Clock deadline | Run `FAILED`, `error` names step index, label, timeout; no further step | 22.7 |
| Scenario_Action rejected | `ControlResult.accepted == false` | Run `FAILED` with step and rejection reason; no further step | 22.8 |
| `wait_for` raises | Runner `_wait` try/except | Run `FAILED` naming the step and exception type | 22.9 |
| Scenario_Incident `NEEDS_OPERATOR` / `AGENT_TIMEOUT` / `CANCELLED` | Runner fail-fast watcher | Run `FAILED` on the same commit; no further step | 22.10 |
| Cancel racing a pending scenario action | Generation guard checked under the control lock | Action skipped; nothing executed | 22.11 |
| Runner task raises an unexpected exception | Task done-callback | Run `FAILED` with the exception type; logged with traceback; no further action (generation bumped) | 22.18 |
| Boundary_Check cannot parse a module | `ast.parse` `SyntaxError` | Violation with path; suite fails | 20.8 |
| `BONEYARD_BROKER_MODE=embedded` with `HARDWARE`, or an unknown value | `BoneyardSettings.load` | Exit code 2 naming `BONEYARD_BROKER_MODE` | 27.2 |
| Non-core client publishes to a `.../cmd` topic on the Embedded_Broker | `EmbeddedBroker._route` | Drop, deliver to nobody, log client id and topic | 27.5 |
| Wayside `COMPLETE` discarded because the Broker is down | `CommandPublisher.on_publish_failed` | Pending_Wayside_Complete; retry on reconnect and every 2 s; drop after publish, new alert, reset, or 300 s; Incident status unchanged | 32 |
| Device message from before a Judge reset arrives after it | Reset_Seq_Floor in the reducer; ingress drain in embedded mode | Discarded under 1.3 | 33 |
| `sim.reconnect_unit` for a Unit that is not killed | `ControlService` | `BAD_ARGUMENT`; nothing changes | 34.3 |
| Demo_Launcher: missing UI build, server not ready in 30 s, child exits early | `scripts/demo.py` | Exit non-zero, name the missing files and build command or print the last 40 child lines; child stopped | 28.4, 28.6 |
| Configured LLM provider package not installed | `build_chat_model` | Exit code 2 naming the package (`pip install -e ./skeleton-core[llm-anthropic]`) | 30.1 |
| Test suite crashes or collection fails | Hook runner | Reported as failed with stderr | 21.12 |

Logging never includes the operator token, Broker passwords, or LLM credentials. Secrets come from environment variables or files excluded from version control (`deploy/hardware/secrets/`, `.env`), listed in `.gitignore`.

## Testing Strategy

### Layers

| Layer | Tools | What it covers |
|---|---|---|
| Property tests | `hypothesis` (`@given`, `RuleBasedStateMachine`) | Properties 1–72 |
| Example and edge-case unit tests | `pytest`, `pytest-asyncio` | Specific behaviors classified EXAMPLE or EDGE_CASE in prework (e.g. 3.10 demo Routes and the D17 (a) bypass Routes from the PathPlanner examples table, 4.1 one test per new trigger (`HALTED`, `CMD_REJECTED`, `RECOVERY_BLOCKED`, `UNIT_RELEASED`), 4.6 timeout with cause, 6.6 broker down, 7.9/7.10 timing edges at 49/51 ms and 299/301 ms, 10.11 `RECOVERY_TIMEOUT` at 59.9/60.1 s on a fake Clock, 10.13 `CMD_REJECTED` for `RECOVER`, 14.1 classes, 18.10 cause table incl. `HALT_LATCHED`, 17.8 threshold registration, 25.1/25.2 `HALT` published ≤ 200 ms on a fake Clock while a reasoning cycle and a 2 s Judge reset hold the control lock, 25.5 Unit_Recover rejection codes, 25.11 `fleet.release_all` with nothing latched, 26.11 banner within 500 ms of the switch, 23.1–23.6 registered preset ids, titles, step labels, actions, and timeouts) |
| Preset end-to-end tests | `pytest` + `boneyard_testkit.scenario` | One test per preset of Requirement 23 (21.15) |
| Conformance suite | `pytest` parametrized over three adapters | Requirements 7, 8, 9, 10.4, 12.2 against `SimUnitAdapter`, `FirmwareHostAdapter` (subprocess to the native host driver, JSON lines over stdio), `BridgeAdapter` (bridge + `FakeMavlinkVehicle`) |
| Firmware host tests | PlatformIO `native` + Unity | `unit_core`, `wayside_core`, `contract` against `contracts/vectors/` |
| Scenario tests | `pytest` + `boneyard_testkit.scenario` | Requirements 21.4–21.7, full stack in SIM with `ScriptedChatModel` and `InMemoryBroker`; rerun with no LLM provider so the Scripted_Fallback_Policy drives (21.24) |
| Firmware HALT timing (bench) | Logic analyzer on motor PWM and MQTT receive GPIO marker | `HALT` receipt to PWM 0 ≤ 50 ms (7.14); bridge hold command ≤ 100 ms (9.11) with a fake vehicle clock |
| Smoke tests | `pytest`, CI build jobs | Schemas present, Last Will options, single firmware binaries, hosted conf isolation, app suites without the `mavlink` extra, steering file present with all six rules (20.1), core web sources contain no preset ids or labels (13.10), scenario types and `AppPlugin.demo_scenarios` importable (22.1), generator coverage (21.1) |
| Live smoke tests (marked `scenario_slow`) | `pytest` + `boneyard_testkit.live.LiveServer` + `websockets` | Requirement 29 in both app suites: real `python -m core_engine` process, embedded broker, static mounts, `hello`/`snapshot`, first preset `COMPLETED` in real time |
| Demo-readiness unit tests | `pytest` | Embedded broker (27), settings and entry-point wiring (27.1–27.8), Demo_Launcher helpers (28, 35, 36), LLM path with a stub `langchain_anthropic` module and an `openai-compatible` provider (30, 38), installed entry points (31.7), wayside retry examples (32), reset ordering (33), reconnect control (34), cache headers (40) |
| Browser e2e (`npm run e2e`, separate from `npm test`) | Playwright | Served Dashboard for both apps: Simulation banner, app panels, first preset, `COMPLETED`, key evidence, screenshot on failure (39.1–39.3) |
| Launcher end-to-end (marked `scenario_slow`) | `pytest` + `scripts/demo.py` | Real launcher process on a free port, printed URL, `/ws`, first preset `COMPLETED`, clean SIGINT, `--fast`, `--open=no`, environment precedence, dummy `BONEYARD_LLM_*` passthrough with no secret printed (39.4–39.6) |
| Integration (optional, marked `mosquitto`, `sitl`) | Real Mosquitto, PX4 SITL | ACL and credentials (11.8), LWT on real broker, bridge against SITL, one preset against real Mosquitto (socket close delivers the Last Will) |
| UI | Vitest (happy-dom) snapshot and interaction tests, Playwright smoke | 13.4, 13.6, 13.8, 13.9, 13.10–13.13, 19.8, 13.2 latency, 21.16, 21.25 (E-Stop, HALT LATCHED, Release, Recovery_Pending, Incident controls, fallback banner) |

Property-based testing is not used for UI rendering, broker configuration, hardware timing, or deployment files; those use snapshot, smoke, bench, and integration tests as listed.

### Property test configuration

- Library: `hypothesis` (do not hand-roll generators or shrinking).
- Profiles in each suite's `conftest.py`: `dev` and `hook` with `max_examples=100`, `ci` with `max_examples=300`; all with `deadline=None`, `print_blob=True`. Stateful tests use `stateful_step_count=50` and at least 100 generated sequences (21.3).
- Each correctness property is implemented by exactly one property test, tagged with a comment in this format:

  ```python
  # Feature: bone-yard-skeleton, Property 43: Block exclusivity
  ```

- Placement: properties 1–38 live in `skeleton-core/tests/` or `skeleton-core/edge_nodes/conformance/` and are also imported by the app suites where they depend on a concrete gate (13–17 run against both PTC_Gate and UTM_Gate in the app suites); properties 39–43 in `app1-yard-dispatcher/tests/`; 44–49 in `app2-drone-dfr-utm/tests/`; 50 in `skeleton-core/tests/` with the live-repo check in both app suites; 51 in both app suites (it needs each concrete gate); 52–59 in `boneyard_testkit/runner_props.py`, imported and run by `tests/test_scenario_runner.py` in both app suites with that app's real catalogue plus generated catalogues (21.13, 21.14). The D18 properties live in `boneyard_testkit/d18_props.py` and are run by both app suites against that app's gate and plugin: 60 and 61 (21.17, 21.26), 67 (21.18), 68, 69 (21.21), 70 (21.22), 71, and 72 (21.23); 62 runs in the conformance suite; 63 and 64 in `app1-yard-dispatcher/tests/` (21.19, 21.20); 65 and 66 in `app2-drone-dfr-utm/tests/` (21.20).

### Generators (`boneyard_testkit/strategies.py`, Requirement 21.1)

| Strategy | Draws |
|---|---|
| `nodes()` | A1–D4; `bad_nodes()` adds `E1`, `A0`, `a1`, `""` |
| `edge_sets()` | any subset (0–24) of the 24 Edges; used for Reserved_Edges, Locked_Edges, TFR Edges |
| `routes()` | 1–8 waypoints mixing adjacent walks, non-adjacent jumps, and non-Grid entries |
| `unit_states()` | every Unit_Status × Stale, Node/Edge consistent and inconsistent, batteries 0–100 with forced 14, 15, 29, 30, 34, 35 via `st.sampled_from` mixed with `st.integers` |
| `flight_levels()` | null, 150, 300, and other integers 0–10,000 |
| `bands()` | 0 and 1–1,000 |
| `snapshots()` | composite of the above with extension state for the active app |
| `tool_calls(app)` | every registered tool with valid and invalid argument shapes, plus unregistered names |
| `message_streams()` | telemetry/event/alert sequences with duplicate and decreasing seqs, Last Will, unknown IDs |
| `occupancy()` | other-Unit position (Node or Edge), status incl. Stale, Flight_Level, plus commanded Flight_Level and band, for Properties 7 and 51 |
| `scenario_specs()` / `catalogues()` | specs of 1–6 steps with predicates that hold at a drawn change index or never, optional actions, timeouts 1–7,200 s; `bad_catalogues()` injects the 22.2 defects |
| `runner_programs()` | interleavings of `run(id)` (registered, unregistered, non-string, missing), `cancel`, Judge `reset`, World_State_Graph changes (incl. Scenario_Incident → `NEEDS_OPERATOR`, `AGENT_TIMEOUT`, `WAITING_FOR_UNIT`), port results (accept, reject), predicate errors, Clock advances, and session connects, from 1–3 sessions |
| `ws_messages()` | allow-listed controls with valid and invalid args (incl. `incident.*`, `unit.*`, `fleet.*`), unknown `type`s, non-object JSON |
| `timed_control_streams()` | timestamped messages from 1–4 sessions, bursts at and above Control_Rate_Limit, E_Stop interleaved, for Property 72 |
| `latch_programs()` | interleavings of E_Stop, Unit_Release (latched and unlatched), resets, scripted Tool_Calls, Clear_Obstacle, Unit_Recover, automatic `RECOVER`, approvals published after a later E_Stop, Unit events, Clock advances, for Properties 61 and 69 |
| `incident_programs()` | alerts, retry/cancel with valid and invalid ids, statuses, and reasons (empty, whitespace, 200 and 201 chars), gate rejections, `CMD_REJECTED`, LLM errors/timeouts, completions, for Properties 11, 67, 68 |
| `llm_programs()` | Cycle_Token_Cap, Cycle_Rate_Limit, Run_Token_Budget values, per-request reported token counts within the reserved bound, trigger arrival times, Run_Mode, LLM configured or not, for Properties 70, 71 |
| `route_command_programs()` | approvals, `ROUTE_COMPLETE` events with matching, stale, and foreign command ids, handoffs, `CMD_REJECTED` for last and older commands, for Properties 63–66 |

### Runner property tests (Requirements 21.13, 21.14)

`runner_props.py` drives a real `DemoScenarioRunner` and a real `ControlService` against a `FakeClock`, a minimal in-memory World_State_Graph that commits generated snapshots, and `RecordingControlPort`. That port records every `execute` call with the generation it was issued under, and accepts or rejects as the program says. A spy `MqttTransport`, a spy tool executor, and a spy `CommandPublisher` are wired into the same container and must record zero calls (Property 57). `RuleBasedStateMachine` rules map to `runner_programs()` steps. Invariants checked after every step:

- at most one run `RUNNING`, and all sessions show the same status (Property 55);
- no recorded `execute` call carries a generation older than the latest cancellation (Property 55);
- the status sequence equals `reference_runner` (Property 54);
- a step whose `wait_for` never holds ends `FAILED` at its Clock deadline with an `error` naming the step (Property 56);
- zero MQTT publishes and zero Tool_Calls (Property 57).

The HARDWARE (`SIM_DISABLED`) and `BAD_ARGUMENT` controls use `@given` over `ws_messages()` with snapshot and status equality checks (Properties 52, 53). Each test runs at least 100 generated examples or sequences.

A smoke test draws 2,000 examples and asserts every listed boundary value and status appears.

### Reference predicates

`boneyard_testkit/reference_core.py`, `app1-yard-dispatcher/tests/reference_ptc.py`, and `app2-drone-dfr-utm/tests/reference_utm.py` each return the **set** of violated reason codes for an action and state. They are written from the requirements text, share no code with the gates (enforced by a test that the reference modules import nothing from `core_engine.gate`, `yard_dispatcher.gate`, or `drone_dfr_utm.gate`), and use plain loops instead of the production predicates. The model-based properties (14, 39, 44) assert: approved ⇔ empty set; rejected code ∈ set; for core codes, code = first in the 5.10 order (now including `HALT_LATCHED` second); for App 2, the 17.10 relative order. `reference_core` also has a separate one-line `HALT` rule (approve iff well-formed and known Unit) used by Property 60. `reference_streak.py` counts the Rejection_Streak by scanning the event list backwards for its anchor, independently of `agent/streak.py` (Property 11).

`boneyard_testkit/reference_runner.py` is a synchronous, step-by-step model of Requirement 22. It takes a program of runs, cancels, resets, snapshots, port results, and Clock advances, and produces the expected Scenario_Status sequence and the expected list of executed actions. It imports nothing from `core_engine.scenarios.runner` (checked by the same import test). The planner model of Property 7 enumerates all simple paths of the reduced Grid by DFS instead of reusing BFS.

### Stateful invariant tests

`RuleBasedStateMachine` classes drive the real World_State_Graph actor, the real gate, and a recording fake publisher, with rules for: propose each tool with drawn arguments, deliver each Unit event (including `HALTED` and `CMD_REJECTED`), advance the fake Clock (Stale), kill/restore, Clear_Obstacle, E_Stop, Unit_Release, Unit_Recover, Incident_Retry, Incident_Cancel. Invariants after every step:

- App 1: custody exactly-one (Property 40), block exclusivity (Property 43), reservation model equality (Property 42), Locked_Edges only shrink through Clear_Obstacle.
- App 2: Flight_Plan separation (Property 46), station at most one (Property 47), accumulated overwatch time monotone (Property 48).
- Both: zero `cmd` publishes for rejected actions (Property 18); zero non-`HALT` publishes to a latched Unit (Property 61); terminal Incidents unchanged and at most one Open_Incident per Sector (Property 67); no Reserved_Edges / Flight_Plan after `CMD_REJECTED` for the last `ROUTE` (Properties 64, 65).

### Scenario tests

`boneyard_testkit.scenario.ScenarioHarness` boots the Core_Engine in SIM with these parts:

- `InMemoryBroker`, which delivers a client's Last Will as soon as its connection closes without DISCONNECT (`abort()`);
- the Virtual_Hardware_Simulator;
- the real `ControlService` and `DemoScenarioRunner`;
- a `ScriptedChatModel`, whose script is a deterministic function `(trigger, snapshot) -> list[ToolCall]`, so a script can branch on state (for example `bingo_fuel_relief` skips the handoff if the Incident is already `COMPLETE`).

The real LangGraph graph, gate, and publisher run. Each scenario has a 60 s wall-clock limit. On timeout it fails with the last Incident status (and, for presets, the last Scenario_Status) and the last Validation_Result (21.7, 21.15). All use a 0.5 s step interval; App 2 uses a 5 s Overwatch_Duration.

| Scenario | File | Asserts |
|---|---|---|
| App 1 D2 core flow | `app1-yard-dispatcher/tests/scenarios/test_d2_reference.py` | 21.4 list |
| App 2 D2 core flow + D3 completion, step 0.5 s, Overwatch_Duration 5 s | `app2-drone-dfr-utm/tests/scenarios/test_d2_reference.py` | 21.5 list |
| App 2 LWT failover | `app2-drone-dfr-utm/tests/scenarios/test_lwt_failover.py` | 21.6 list |

Preset end-to-end tests (21.15) start each run by sending `{"type":"sim.run_scenario","scenario_id":...}` through the harness's WebSocket test client, exactly as the Judge_Control_Bar does. Each asserts, within 60 s: Scenario_Status `COMPLETED`, Scenario_Incident `COMPLETE`, green simulated wayside LED, and no `UNGATED_ACTION` log entry.

| Preset | File | Extra assertions |
|---|---|---|
| `d2_obstacle_failover` | `app1-yard-dispatcher/tests/scenarios/test_presets_e2e.py` | `handoff_manifest` approved for `unit2`; B2_C2 locked with reason `FAULT_OBSTACLE` |
| `lwt_power_loss` | same file | `STATUS_OFFLINE` recorded for unit1; unit2's approved Route contains no Node or Edge unit1 Occupied under rule 5.3 at approval time |
| `d2_daa_failover` | `app2-drone-dfr-utm/tests/scenarios/test_presets_e2e.py` | TFR active on B2_C2; `handoff_overwatch_station(D2, unit1, unit2)` approved |
| `lwt_c2_failover` | same file | `STATUS_OFFLINE` for unit1; station had at most one assigned Unit throughout |
| `bingo_fuel_relief` | same file | `execute_bingo_fuel_rth(unit1, ...)` approved; no Tool_Call naming unit1 other than RTH and `outgoing_unit` approved after the battery drop |

### Dashboard Vitest tests (Requirement 21.16)

`ui_components/web/test/by-judge-bar.test.ts` mounts `by-judge-bar` in happy-dom with a fake WebSocket:

- renders one launch control per catalogue entry from a fixture `hello`, with title and description, in order;
- clicking a control sends `sim.run_scenario` with that id; Stop sends `sim.cancel_scenario`;
- a `RUNNING` `scenario_status` shows the pill `Step 3/4: Injecting DAA conflict on B2_C2` and the Stop control;
- `COMPLETED`, `CANCELLED`, and `FAILED` (with `error` text) render their chips and persist until a new `RUNNING` status arrives;
- after the fake socket closes, the launch and Stop controls are disabled; a `control_result` rejection shows its reason code.

`ui_components/web/test/by-operator-controls.test.ts` (21.25) mounts `by-estop-bar`, `by-incident-controls`, `by-recovery-pending`, and `by-banner`:

- the E-Stop and per-Unit halt controls render on every view in both Run_Modes and are disabled only while disconnected;
- Incident_Retry appears only for `NEEDS_OPERATOR` and `AGENT_TIMEOUT` Incidents; Incident_Cancel appears for every Open_Incident and requires a reason before sending;
- a "HALT LATCHED" badge and Release control appear while latched; "Release all" appears after an accepted `fleet.halt_all` until no latch is set;
- a Recovery_Pending badge shows its causes, and its `RECOVERY_TIMEOUT` options (Restore_Unit enabled only for `AWAITING_RESTORE`, `unit.halt`, Incident_Cancel, `unit.release` when `HALT_LATCHED`) appear;
- "Scripted fallback active" appears when `engine_status.agent_mode` is `SCRIPTED_FALLBACK`.

### Fallback reruns (Requirement 21.24)

The reference, failover, and preset end-to-end tests are parametrized over `agent=["scripted_chat_model", "fallback"]`. The `fallback` variant starts the harness with no `LLM_PROVIDER`, so the CycleRunner starts in `SCRIPTED_FALLBACK` with the app's real policy, and asserts the same outcomes plus zero LLM requests and a run token total of 0.

### Test_Hook runs

The hook runs both app suites with the `hook` profile. Scenario, preset end-to-end, and runner property tests run in the hook; each scenario takes under 30 s with a 0.5 s step interval and a 5 s Overwatch_Duration. The runner's own logic (JUnit parsing, hypothesis blob extraction, abnormal-exit handling) is tested with fixture XML and captured output in `skeleton-core/tests/test_hook_runner.py` (21.9–21.12).

### CI matrix

1. `uv run pytest skeleton-core/tests skeleton-core/edge_nodes/conformance --hypothesis-profile=ci`
2. `uv run pytest app1-yard-dispatcher/tests --hypothesis-profile=ci` and the same for App 2, with outbound network blocked and no LLM credentials (21.8)
3. Same app suites in an environment without the `mavlink` extra (9.17)
4. `pio test -e native` and `pio run -e unit_esp32 -e wayside_esp32` (7.13, 8.10)
5. `npm --prefix skeleton-core/ui_components/web test` (Vitest) and Playwright smoke against a SIM instance

## Requirements Traceability

| Requirement | Design sections | Properties |
|---|---|---|
| 1 World State Graph | WorldStateGraph (reducer `HALTED`, Open_Incident), Data Models (Halt_Latch, Incident terminal statuses) | 4, 5, 6, 8, 61, 67 |
| 2 MQTT Contract | MessageCodec, MQTT topics and schemas (`HALT`, `HALTED`) | 1, 2, 3, 4 |
| 3 Path Planning | PathPlanner (occupancy exclusions, examples table), Tool catalog, Action pipeline | 7, 8, 9, 14, 51 |
| 4 Foreman | Foreman_Agent state machine, CycleRunner limits and agent mode, Concerned_Incident and stuck-Incident rules | 10, 11, 12, 18, 35, 68, 70 |
| 5 Base Policy Gate | BasePolicyGate (`HALT` path, `HALT_LATCHED` rule) | 13–17, 60, 61 |
| 6 Gated Publishing | CommandPublisher (latch check under `publish_lock`), Tool catalog system actions | 16, 18, 19, 42, 61 |
| 7 Unit Firmware | Unit_Firmware (HALT transitions) | 20, 21, 22, 62 |
| 8 Wayside / Pads | Wayside_Firmware | 23, 24 |
| 9 MAVLink Bridge | MAVLink_Bridge (HALT row) | 21, 25–29, 62 |
| 10 Clearing / Recovery | RecoveryCoordinator, ControlService, WorldStateGraph, Unit_Firmware | 4, 21, 29, 30, 35, 69 |
| 11 Run Mode / Hosted | Deployment modes, Configuration, Dashboard server (allow-list per Run_Mode, staged control handling) | 29, 31, 52 |
| 12 Simulator | VirtualHardwareSimulator (HALT, reset), Dashboard server (control table) | 29, 30, 32–34, 62 |
| 13 Dashboard | Dashboard server and ui_components, view models (Operator controls, banners), by-judge-bar | 35, 36 (13.10–13.13 by Vitest) |
| 14 App 1 Manifests | PTCBlockSignalingGate (Manifest_Route_Command lifecycle), App 1 extensions | 19, 39, 40, 41, 63 |
| 15 App 1 PTC | PTCBlockSignalingGate, App 1 event handlers | 35, 37, 39, 42, 43, 64 |
| 16 App 2 Sorties | UTMAirspacePolicyGate, App 2 extensions (ApprovalEffect rollback) | 19, 44, 45, 47, 49, 65, 66 |
| 17 App 2 UTM Gate | UTMAirspacePolicyGate | 8, 30, 44, 46 |
| 18 App 2 Overwatch | App 2 extensions, overwatch ticker | 29, 44, 47, 48, 66, 68 |
| 19 App 2 Console | Dashboard view models | 35, 37, 38 |
| 20 Boundary | Boundary_Check (incl. `RUNNER_ISOLATION`), Steering file plan (six rules) | 50 |
| 21 Tests and Hook | Testing Strategy, Test_Hook plan, Runner property tests, D18 property placement, fallback reruns, preset end-to-end tests, Dashboard Vitest tests | 39, 44, 40, 43, 46, 47, 52–57, 60, 61, 63–65, 67, 69, 70, 72 |
| 22 Demo Scenario Runner | Demo_Scenario_Runner (`CANCELLED` fail-fast, fallback runs), Dashboard server, by-judge-bar, Startup order | 52–59 |
| 23 App Demo Scenario Presets | App demo scenario presets, Demo scenario flow | end-to-end tests (21.15, 21.24) |
| 24 Operator Incident Resolution | ControlService and Operator controls, Data Models (Incident, streak), App 1/App 2 cancel effects | 11, 35, 40, 45, 47, 67, 68 |
| 25 Operator E-Stop and Recovery | ControlService E-Stop fast path, BasePolicyGate `HALT` path, CommandPublisher latch check, by-estop-bar | 30, 31, 35, 60, 61, 72 |
| 26 LLM Limits, Fallback, Rate Limiting | CycleRunner limits and agent mode, Scripted_Fallback_Policy, SessionRateLimiter, Configuration | 29, 70, 71, 72 (26.11, 26.14 by example and 21.24 reruns) |
| 27 Embedded Broker | Demo readiness: Embedded_Broker; Deployment modes; Configuration | 73 (rest by example) |
| 28 Demo Launcher | Demo readiness: Demo_Launcher | example tests |
| 29 Live Smoke Test | Demo readiness: Live smoke test; Testing Strategy | live smoke tests |
| 30 Optional LLM Demo Path | Demo readiness: Optional LLM demo path; Technology choices; Configuration | example tests |
| 31 Demo Runbook and Install | Demo readiness: Demo_Runbook; Technology choices | smoke test of installed entry points |
| 32 Wayside COMPLETE Retry | Demo readiness: Wayside COMPLETE retry; SystemActionScheduler | 74 |
| 33 Reset Isolation | Demo readiness: Reset isolation | 75 |
| 34 Reconnect Killed Unit | Demo readiness: Reconnect; Dashboard server control table | example tests |
| 35 Presenter-Flow Launcher Options | Demo readiness: Launcher options; `--fast`, `--open` | example tests |
| 36 Launcher Preflight and Doctor | Demo readiness: Preflight and doctor | example tests |
| 37 Start Here Guidance | Demo readiness: Start here guidance | Vitest tests |
| 38 LLM Provider Configuration | Demo readiness: Optional LLM demo path; Configuration; LLM provider configuration; `scripts/rehearse_llm.py` | example tests |
| 39 Browser and Launcher End-to-End Verification | Demo readiness: Browser and launcher end-to-end tests; Testing Strategy | Playwright e2e, launcher e2e (scenario_slow) |
| 40 Demo Static Asset Freshness | Demo readiness: Cache headers | example tests |

## Open Items for Review

These are places where the requirements are silent or appear to conflict. Each has a proposed resolution used in this design. Items 2 and 3 are resolved by D18. Item 1 may still warrant a requirements update. Items 9–13 come from the Demo_Scenario_Runner and the occupancy-aware planner; items 14–20 come from the D18 update.

1. **Restore_Unit in SIM after a kill. Resolved (D21 (g), Requirement 34)** by the separate Judge control `sim.reconnect_unit`; Restore_Unit's rule in 10.8 is unchanged. Original text: A killed simulated Unit is `OFFLINE`, but 10.8 and 12.8 reject Restore_Unit unless the Unit is `AWAITING_RESTORE`, and the glossary says Restore_Unit also reconnects a killed simulated Unit. Proposed: in SIM, the Judge's Restore_Unit on a Judge-killed `OFFLINE` Unit first reconnects it at the confirmed Node (its first telemetry moves it to `AWAITING_RESTORE` per 10.6) and then applies the confirmation, as one control. This needs 10.8/12.8 to allow "or `OFFLINE` because it was killed by the Judge" in SIM mode. Still open. No preset of Requirement 23 uses `RestoreUnit` or `ClearObstacle`, so none depends on this item. Until it is resolved, a scenario that used `RestoreUnit` on a killed Unit would end `FAILED` with `BAD_ARGUMENT` (22.8).
2. **CMD_REJECTED after an approved ROUTE. Resolved (D18 D).** `CMD_REJECTED` for a command of an approved action is now a 4.1 trigger and counts toward the Rejection_Streak (4.5). App 1 releases the Unit's Reserved_Edges (15.10, 15.12) and App 2 clears the Flight_Plan and rolls back station and status when they still hold the approval's values (16.12, 16.14, 16.15). See the reducer table, `ApprovalEffect`, and Properties 64–66.
3. **HALT semantics on Unit_Firmware. Resolved (D18 B).** Requirements 7.14–7.17 and 9.20 now define `HALT`: stop within 50 ms in any status, discard the Route, publish `HALTED`, `IDLE` at a Node, `FAULTED` halted on an Edge with no Locked_Edge, unchanged `FAULTED`. `HALT` is emitted only by the Operator E_Stop controls through the gate (25.4), never by a tool. See Unit_Firmware, MAVLink_Bridge, and Property 62.
4. **Fast device reboot without a Last Will.** If a Unit reboots and reconnects before the Broker's keepalive expires, its sequence numbers restart below the last applied value and are discarded under 1.3 until they catch up. Mosquitto normally sends the old session's will on takeover, which resets the counter (1.5). A `boot_id` field would remove the dependency; it is not in the requirements.
5. **PX4 takeoff from the ground.** Requirement 9.8 lists only waypoint and land items. The bridge arms the vehicle when landed and relies on PX4 inserting a takeoff to the first waypoint's altitude; the SITL lab configuration must allow missions without an explicit takeoff item. If it does not, a `MAV_CMD_NAV_TAKEOFF` item would need to be added to 9.8.
6. **Multiple Tool_Calls in one LLM reply.** The requirements do not say how they are processed. The design gates and executes them in order, each against the current snapshot, and counts each rejection toward 4.5. The same applies to a Scripted_Fallback_Policy proposal list. Still open.
7. **Hosted single shared instance (D5).** All judges see and control the same simulation, including reset. A per-session instance would need one Core_Engine and Broker per session. Requirement 22.17 and D17 (d) now confirm this for scenarios: any judge can cancel or replace another judge's run, and all sessions see one Scenario_Status.
8. **AUX_ACTION.** It stays in the contract and firmware (7.8, 7.11) but no tool in either app produces it. An app may add a domain tool that derives an `AUX_ACTION` command; it would be gated by core rule `UNIT_UNAVAILABLE` like `ROUTE`.
9. **Reset clears all Incidents (design decision).** Requirement 12.7 requires only "no Open_Incidents"; the design also clears `COMPLETE` and `CANCELLED` Incidents. The design clears the whole Incident map on reset so that the Scenario_Incident is the earliest-created Incident in a snapshot, which keeps `wait_for` a pure snapshot predicate (22.1, Glossary). Completed Incidents remain in the logs, but the Dashboard does not show them after a reset.
10. **Launch controls while a run is `RUNNING` (design decision).** Requirements 13.10–13.12 do not say whether launch controls are disabled during a run. The design keeps them enabled, because 22.11 defines a new `sim.run_scenario` as cancel-and-replace. A confirmation prompt is not added.
11. **`bingo_fuel_relief` branches on timing.** With a 5 s Overwatch_Duration, the Incident may complete before unit2 arrives on station. The planned `handoff_overwatch_station` would then be rejected `INVALID_ACTION` (no Open_Incident, 18.1); the rejection lands on a terminal Incident's streak, which cannot change its status (1.13). The scripted model checks the snapshot and skips the handoff in that case. A real LLM that proposes the handoff anyway only gets a rejected tool result. The run is already `COMPLETED` by then, because the final step's `wait_for` holds on the completion commit. The cycle runner never changes the status of a `COMPLETE` Incident (D17 (c), (f)).
12. **Control-lock latency.** Scenario actions wait for the control lock. A Judge reset holds it for up to 2 s, which could exceed the 200 ms action budget of 22.5, but a Judge reset cancels the run anyway. Other controls hold the lock for a few milliseconds. E_Stop controls bypass the lock, so the 200 ms `HALT` budget of 25.1 is not affected. An E_Stop that arrives during a reset is serialized by the World_State_Graph actor: if its `SetHaltLatch` commits after the `Reset`, the latch stays set.
13. **`NODE_REACHED` is not a Foreman trigger.** In `bingo_fuel_relief`, the FL150 descent waits for unit1's `ROUTE_COMPLETE` at A1, because unit1's Flight_Plan holds D2 at FL150 until it reports C2. This is slower than it needs to be, but it is correct, and the descent may follow completion (D17 (c)).
14. **E-Stop in the shared hosted instance.** E_Stop controls are exempt from the Control_Rate_Limit (26.13) and need no token in SIM, so in the single shared hosted simulation (D5) any judge can halt any simulated Unit repeatedly and disrupt other judges' runs. This is safe-side (simulated devices only, 11.10), but a demo can be blocked by a misbehaving visitor. Options: accept; or add a per-session E_Stop rate limit in hosted mode only, which conflicts with 26.13 as written. The design accepts it.
15. **HALT to an `OFFLINE` Unit is not delivered.** The gate approves `HALT` for any known Unit (5.13), but devices use clean MQTT sessions, so a QoS 1 `HALT` published while the Unit is disconnected is not queued for it. The Halt_Latch still blocks every later command, and a returning Unit is `AWAITING_RESTORE`, so it cannot move without Restore_Unit, Unit_Release, and a new command. Persistent sessions would deliver stale `HALT`s after a reboot and are not proposed.
16. **Pre-send token estimate.** 26.4 and 26.5 count "the request's prompt tokens" before sending, but providers report prompt tokens only after the reply. The design reserves a conservative upper bound (UTF-8 bytes plus per-message overhead) and the configured `LLM_MAX_OUTPUT_TOKENS`, a design setting not named in the requirements, validated to be below Cycle_Token_Cap. The bound may end cycles earlier than an exact tokenizer would. If a provider ever reports more than reserved, the cap could be exceeded by that difference; the design logs `TOKEN_ESTIMATE_EXCEEDED`. Property 70 assumes reported counts stay within the reservation.
17. **What the control rate limit counts.** 26.12 and 21.23 count "such messages" without saying whether rejected, malformed, `auth`, or already rate-limited messages count. The design counts every non-E_Stop message received, so a session that keeps sending above the limit stays limited until it slows down. Counting only accepted messages would let a flood of invalid messages through stage 1 and 2 processing.
18. **Late blocker after Clear_Obstacle.** Under 10.9 and 21.21, a Recovery_Pending is recorded only when the far Node is blocked at the moment Clear_Obstacle removes the Edge. If another Unit enters the far Node after that decision but before the automatic `RECOVER` is validated, the gate rejects `EDGE_CONFLICT`, no Recovery_Pending exists, and the RecoveryCoordinator retries on later changes without a visible record. Recording a Recovery_Pending in that case would be clearer for the Operator but breaks the "if and only if" of 21.21 as written.
19. **Requirement 26 numbering.** In requirements.md, criterion 26.14 appears between 26.8 and 26.9. The design references it as 26.14; the order has no effect on behavior.
20. **Retry while the Holding_Unit is latched.** `incident.retry` sets `IN_PROGRESS` whenever a Holding_Unit exists (24.1), even if that Unit is halt-latched and the other Unit is unavailable. The next cycle then sets `WAITING_FOR_UNIT` under 4.7 because a latched Unit is not an Available_Unit. This is consistent but shows `IN_PROGRESS` briefly.
21. **Install tooling on the dev machine.** `uv` is not on PATH and `uv run` hangs; the `.venv` has neither `pip` nor `setuptools`. The editable install of task 25.1 bootstraps pip with `ensurepip` and needs network access once to fetch `setuptools` for the isolated build. If the machine has no network, the install path is `uv sync` with a working `uv`. Commands in Phase D use `.venv/bin/python` directly.
22. **Reset residue with an external Broker.** Requirement 33's sequence floor covers every message that carries `seq`. A Last Will (`STATUS_OFFLINE`, no `seq`) or a sector alert in flight at the moment of a Judge reset can still apply after it when the Broker is Mosquitto. The embedded broker's ingress drain covers both. Accepted for the lean release.
23. **App 1 completion when the light cannot be updated.** `complete_dock_delivery` keeps the Incident `COMPLETE` when the wayside publish fails, and Requirement 32 retries for 300 s. If the Broker stays down longer, the LED stays red, and the Operator's next Incident_Cancel is not available because no Open_Incident exists. A later wayside press is ignored while red (8.3), so the Operator must restore the Broker; the Dashboard log names the dropped retry.
