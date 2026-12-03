---
inclusion: always
---

# BONE-YARD architecture boundaries

BONE-YARD has one shared foundation (`/skeleton-core`) and two apps (`/app1-yard-dispatcher`, `/app2-drone-dfr-utm`). Every command to a vehicle or wayside device must pass the deterministic Policy_Gate. The six rules below keep that true. Each rule is enforced by the AST Boundary_Check (`core_engine/boundary/check.py`, `run_boundary_check(repo_root)`), which runs in both app test suites and in `skeleton-core/tests/test_boundary_live.py`. A violation fails the suite with the file path and line number.

Python package boundaries used by the check:

| Folder | Packages |
|---|---|
| `/skeleton-core` | `contracts`, `core_engine`, `ui_components`, `virtual_hardware`, `mavlink_bridge`, `boneyard_testkit` |
| `/app1-yard-dispatcher` | `yard_dispatcher` |
| `/app2-drone-dfr-utm` | `drone_dfr_utm` |

## Rule 1: Apps never publish to command topics

Neither app publishes to `fleet/units/{id}/cmd` or `fleet/sectors/{zone}/cmd`. Every command goes through a `BasePolicyGate` subclass and the `CommandPublisher`.

- **Reason:** the `CommandPublisher` is the only Core_Engine component allowed to write a `.../cmd` topic. It publishes only actions that carry their own approved `ValidationResult` (matching action id and digest, never published before), so an app that published directly could send an ungated packet to hardware.
- **Allowed pattern:** return derived commands from `ToolSpec.derive_commands` and state changes from `ToolSpec.apply_effects`; the core resolves, gates, and publishes them. Core-originated sector commands use system actions such as `__sector_complete__`. Apps use only the public API of `core_engine.publishing.command_publisher`, never its underscore-prefixed members.
- **Enforced by:** `APP_MQTT` (MQTT client imports, `core_engine.mqtt` imports, publish calls, and `fleet/.../cmd` string literals or f-strings in app modules) and `PUBLISHER_PRIVATE` (private Command_Publisher members). Mosquitto ACLs and the runtime guards are a second line of defense.

## Rule 2: Skeleton_Core never imports from app folders

No module under `/skeleton-core` imports `yard_dispatcher` or `drone_dfr_utm`, at any depth, including `importlib.import_module` with a literal.

- **Reason:** the core must stay reusable and testable without either app. A core change that depends on one app can silently break the other.
- **Allowed pattern:** the core loads the Active_App through the `boneyard.apps` entry-point group named by `BONEYARD_APP`, and talks to it only through the `AppPlugin` protocol (tools, gate, Foreman hooks, world-state extensions, event handlers, tickers, dashboard extension, demo scenarios, scripted fallback policy).
- **Enforced by:** `CORE_IMPORTS_APP`.

## Rule 3: Apps never import from each other

`yard_dispatcher` never imports `drone_dfr_utm`, and `drone_dfr_utm` never imports `yard_dispatcher`.

- **Reason:** each app runs alone on the same testbed. Shared behavior belongs in Skeleton_Core, where both app suites test it.
- **Allowed pattern:** move shared code into `/skeleton-core` (for example `ui_components/formatting.py` or `boneyard_testkit`) and import it from there.
- **Enforced by:** `APP_CROSS_IMPORT`.

## Rule 4: Policy_Gate subclasses never override `validate_action`

`PTCBlockSignalingGate`, `UTMAirspacePolicyGate`, and any other subclass of `BasePolicyGate`, directly or through an intermediate class, never define `validate_action`, `_result`, `_decide_halt`, or any core-rule method.

- **Reason:** `validate_action` is a final template method that runs the core rules (`INVALID_ACTION`, `HALT_LATCHED`, `UNIT_UNAVAILABLE`, `BATTERY_LOW`, `EDGE_LOCKED`, `EDGE_CONFLICT`) first and decides `HALT` by core rules alone. Overriding it could weaken a physical safety invariant or block an E-Stop.
- **Allowed pattern:** override only `check_domain_rules(action, world_state)` and return additional rejections. Subclasses may add rejections, never remove them.
- **Enforced by:** `GATE_OVERRIDE` (the violation names the subclass and the method). `BasePolicyGate.__init_subclass__` raises `TypeError` at import time as well.

## Rule 5: The MAVLink_Bridge only forwards already-gated commands

The MAVLink_Bridge never originates a `cmd` message. It publishes only to `fleet/units/{id}/telemetry` and `fleet/units/{id}/event`, and turns parsed `cmd` messages into MAVLink missions or hold commands.

- **Reason:** a bridge that published commands would bypass the Policy_Gate. Every MAVLink command it sends must trace back to a gated `cmd` message or to a local hold (position loss, obstacle, `HALT`, MQTT loss).
- **Allowed pattern:** publish only through `BridgeTelemetryEventPublisher` in `mavlink_bridge/publisher.py`, and create every MAVLink command through `MavCommandFactory` with a `cmd:<command_id>` or `hold:<cause>` provenance tag.
- **Enforced by:** `BRIDGE_PUBLISH` (any publish call outside the bridge publisher, or any publish to a topic ending in `/cmd`).

## Rule 6: The Demo_Scenario_Runner only invokes Scenario_Actions

The Demo_Scenario_Runner (`core_engine/scenarios/`) never publishes MQTT messages, never submits Tool_Calls, and never imports the Command_Publisher or the Foreman tool-execution path.

- **Reason:** demo scenarios inject triggers and faults only. Every dispatch decision stays with the Foreman_Agent, the Policy_Gate, and the Command_Publisher, so a one-click demo shows the real safety interlock.
- **Allowed pattern:** call `ScenarioActionPort.execute(action, origin="RUNNER", guard=...)`, which `ControlService` implements with the same handlers as the Judge_Control_Bar. The runner imports only `core_engine.scenarios.*`, `core_engine.world_state`, and `core_engine.clock`.
- **Enforced by:** `RUNNER_ISOLATION` (MQTT client or `core_engine.mqtt` imports, publish calls, and imports of `core_engine.publishing`, `core_engine.agent`, or `core_engine.actions`).
