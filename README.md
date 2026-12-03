# BONE-YARD

BONE-YARD is a reusable edge Physical AI and safety-interlock skeleton. A shared core
(`skeleton-core`) runs one of two apps on the same 4x4 grid testbed:

- **App 1, Yard_Dispatcher** (`app1-yard-dispatcher`): priority manifests to Dock D2, railway-style block
  reservation, and custody failover between Loco-01 and Loco-02.
- **App 2, Drone_DFR_UTM** (`app2-drone-dfr-utm`): drone-as-first-responder sorties to Sector D2 at flight
  levels 150 and 300, temporary flight restrictions (TFRs), bingo-fuel return to base, and overwatch
  relief and failover between DFR-Scout-01 and DFR-Relief-02.

Every command to a vehicle passes a deterministic Policy_Gate before it is published. The language model
proposes actions, but the gate and the command publisher decide what reaches a device.

## Simulation only

BONE-YARD is a simulation testbed. Read this before you show it to anyone.

- App 2 is not certified avionics. It holds no real airspace authorization and has no connection to real
  CAD/911 dispatch or FAA UTM/LAANC systems.
- Flight levels 150 and 300 are testbed labels in feet above the testbed ground reference. They are not
  standard pressure-altitude flight levels.
- The MAVLink bridge is for PX4 SITL and lab use only.
- The software E-Stop does not replace a physical power cut-off on lab hardware.
- The App 2 banner reads: "Demo testbed – not certified avionics; no real airspace authorization or CAD/UTM
  connection".

## Prerequisites

- Python 3.12 or later. The project is tested on Python 3.14.
- Node.js and npm, for building the browser dashboard and the app panels.
- Mosquitto, only if you want the external-broker path. The default demo does not need it.

## Install

Choose one of the two install paths.

### Option A: uv

```sh
uv sync
```

This creates `.venv` in the repository root with the three workspace members installed in editable mode.

### Option B: a virtual environment

```sh
python3 -m venv .venv
.venv/bin/python -m ensurepip --upgrade
.venv/bin/python -m pip install -e ./skeleton-core -e ./app1-yard-dispatcher -e ./app2-drone-dfr-utm
```

### Check the install

Both paths must register the two app entry points. This command prints `['app1', 'app2']`:

```sh
.venv/bin/python -c "from importlib.metadata import entry_points as e; print(sorted(x.name for x in e(group='boneyard.apps')))"
```

## Build the UIs

Run these from the repository root. Each `ci` step installs the packages in that folder, so run it before
the build. The launcher's `--build` option runs the missing `npm ci` steps for you, then `npm run build`
for each missing build.

```sh
npm --prefix skeleton-core/ui_components/web ci
npm --prefix skeleton-core/ui_components/web run build

npm --prefix app1-yard-dispatcher/ui ci
npm --prefix app1-yard-dispatcher/ui run build

npm --prefix app2-drone-dfr-utm/ui ci
npm --prefix app2-drone-dfr-utm/ui run build
```

The first command builds the core dashboard (`index.html`, `boneyard-ui.js`). The other two build each
app's panels and theme (`panels.js`, `theme.css`).

## Run the demo

The launcher starts one app in SIM mode, with an embedded broker, bound to `127.0.0.1`. Run it with the
Python from the install step:

```sh
.venv/bin/python scripts/demo.py --app app1
.venv/bin/python scripts/demo.py --app app2
```

Before it starts the Core_Engine, the launcher runs a preflight check: both `boneyard.apps` entry points,
the required UI build files, each UI folder's `node_modules`, and the selected port. A missing item stops
the launch with the command that fixes it. The launcher prints no environment values.

When the dashboard answers, the launcher prints the URL and the preset titles:

```text
Dashboard: http://127.0.0.1:8000/
Demo scenarios:
  - D2 Heavy Manifest & Obstacle Failover
  - LWT Power-Loss Failover
```

Open the URL in a browser. Press Ctrl-C in the terminal to stop the demo.

### Hosted demo

The public demo uses two independent app URLs. There is no app selector.

- App 1: https://app1.136.71.79.164.nip.io
- App 2: https://app2.136.71.79.164.nip.io

Both use HTTPS and the shared Basic Auth login. The username is `demo`; the password is stored in
`deploy/hosted/.demo-credentials` on the setup machine. Opening a new browser tab starts a fresh
simulation. Reloading the same tab does not reset it. A new tab from another viewer resets the
shared simulation for everyone, so use one tab per app during a presentation.

The hosted apps use a 1 s step and 10 s of App 2 overwatch. See `docs/PROJECT_GUIDE.md` for the
full project and demo guide.

### Launcher options

| Option | Meaning |
|---|---|
| `--app app1` or `--app app2` | Required. Chooses the app. |
| `--port N` | Dashboard port on `127.0.0.1`. Default 8000. |
| `--port auto` | Chooses a free port on `127.0.0.1` and uses it for the child and the printed URL. Use this when a fixed port is busy. |
| `--build` | Runs `npm ci` for each UI folder whose `node_modules` is missing, then runs the matching `npm run build` for each missing UI build. |
| `--broker-url URL` | Uses an external MQTT broker (for example `mqtt://127.0.0.1:1883`) instead of the embedded broker. |
| `--fast` | Sets `BONEYARD_SIM_STEP_INTERVAL_S=0.5` and `BONEYARD_OVERWATCH_DURATION_S=5` in the child only when you have not set them yourself. See [Speed: --fast](#speed---fast). |
| `--open ask\|yes\|no` | Controls browser opening after the Dashboard answers. Default `ask`. See [Browser opening: --open](#browser-opening---open). |
| `--doctor` | Prints the preflight report for the selected app and exits without starting a server. Exit 0 means every required item is present; exit 1 means one or more are missing. |

### Speed: --fast

`--fast` is opt-in and only fills in values you have not already set. The precedence is:

1. An explicit environment variable in your shell wins over everything.
2. `--fast` sets `BONEYARD_SIM_STEP_INTERVAL_S=0.5` (seconds per simulated Edge step) and
   `BONEYARD_OVERWATCH_DURATION_S=5` (seconds of App 2 overwatch per preset) when the variable is
   absent.
3. Without `--fast`, the Core_Engine defaults apply: `BONEYARD_SIM_STEP_INTERVAL_S=2` and
   `BONEYARD_OVERWATCH_DURATION_S=120`.

Without `--fast`, App 2 uses 120 s of overwatch per preset, so each App 2 preset takes about two
minutes of overwatch time plus travel. Expected durations:

| App | With `--fast` | Without `--fast` |
|---|---|---|
| App 1 | about 15–30 s per preset | about 30–60 s per preset |
| App 2 | about 20–40 s per preset | about 2–4 minutes per preset |

An explicit value always wins. For example, this keeps 30 s of overwatch and uses the `--fast` step
interval:

```sh
BONEYARD_OVERWATCH_DURATION_S=30 .venv/bin/python scripts/demo.py --app app2 --fast
```

### Browser opening: --open

`--open` controls what happens after the Dashboard answers HTTP 200. The URL is printed in every mode.

| Value | Behaviour |
|---|---|
| `yes` | Opens the Dashboard URL in your default browser. Recommended for a presentation. |
| `no` | Opens nothing. Recommended for headless runs and tests. |
| `ask` | Prompts `Open the Dashboard in your browser? [Y/n] ` only when standard input is a terminal (tty). Empty input, `y`, or `yes` opens it; any other answer does not. Without a tty it opens nothing and reads no input, so it never blocks a non-interactive run. |

`ask` is the default. For a presentation use `--open yes` so the browser opens without a prompt; for
headless or test use, use `--open no`.

### Check the setup: --doctor and --port auto

`--doctor` prints the preflight report and starts no server. It shows both app entry points, each required
UI build file, each UI `node_modules` directory, the selected app, the port and whether it is free, the
Broker_Mode, and whether an LLM provider, model, API key, and base URL are present. LLM entries are
presence booleans only; values are never printed.

```sh
.venv/bin/python scripts/demo.py --app app1 --doctor
```

Use `--port auto` when a fixed port is occupied. `--doctor --port auto` reports a free port and whether it
is available. A fixed port that is already bound on `127.0.0.1` stops the launch before the Core_Engine
starts and names `--port auto`.

### Two-terminal presentation: App 1 on 8000, App 2 on 8001

Run one terminal per app so a judge can switch tabs. Each terminal is a separate Core_Engine and a separate
embedded broker, so the two demos do not interfere.

Terminal 1:

```sh
.venv/bin/python scripts/demo.py --app app1 --port 8000 --open=yes
```

Terminal 2:

```sh
.venv/bin/python scripts/demo.py --app app2 --port 8001 --open=yes
```

Add `--fast` to both commands for a short rehearsal. Without `--fast`, expect the App 2 preset to wait for
120 s of overwatch.

### Settings you may want to change

The launcher passes your environment to the Core_Engine, so you can set these before you start it. An
explicit environment value takes precedence over `--fast`.

| Variable | Default | Effect |
|---|---|---|
| `BONEYARD_SIM_STEP_INTERVAL_S` | 2 | Seconds per simulated Edge step. Allowed range 0.5 to 10. Set 0.5 for a faster run. |
| `BONEYARD_OVERWATCH_DURATION_S` | 120 | App 2 only. Seconds of overwatch that complete an incident. Allowed range 5 to 3600. |

For example, `BONEYARD_OVERWATCH_DURATION_S=5 .venv/bin/python scripts/demo.py --app app2` shortens the
overwatch wait in the App 2 presets from two minutes to five seconds.

## The demo presets

The presets are scripted fault injections. They never dispatch a vehicle themselves. Each preset
starts with a simulator reset, then sends an alert and injects a fault. The agent, the policy gate, and
the command publisher handle every dispatch decision.

Open the **Demo Scenarios** area in the Judge_Control_Bar. The first registered preset carries a
**Recommended** badge. Until a run starts, a **Start here** card above the catalogue names that preset and
has a launch button for it. The card uses only the server catalogue. It hides on the first run and stays
hidden for that page, including across a reconnect. An empty catalogue shows neither the card nor the
badge.

Each preset has one launch control labelled with its title and description. The **Simulation** banner shows
that you are in SIM mode.

### App 1: start with "D2 Heavy Manifest & Obstacle Failover"

This preset is the first thing to click for App 1.

1. **Reset.** Loco-01 sits at A1 and Loco-02 sits at A4. The wayside LED is green.
2. **Alert.** A long press at D2 creates a HEAVY manifest. The agent gives it to Loco-01 and sends Loco-01
   toward D2 on A1, A2, B2, C2, D2.
3. **Obstacle.** When Loco-01 reaches B2, the preset places an obstacle on B2_C2. The edge turns red on
   the map. Loco-01 stops on that edge with a fault.
4. **Failover.** The trace shows `lock_corridor_edge` (idempotent) and then `handoff_manifest` approved.
   Custody moves to Loco-02, which drives A4, A3, B3, C3, C2, D2.
5. **Delivery.** When Loco-02 reaches D2, the manifest is delivered. The SLA row disappears, the wayside
   LED turns green, and the scenario chip shows **COMPLETED**.

The second App 1 preset is **LWT Power-Loss Failover**. It sends a standard alert, cuts power to Loco-01
when it reaches A2 or B2, and waits for delivery. On screen, Loco-01 shows as OFFLINE. Its last known
position stays on the map. Loco-02 takes custody and drives a bypass route that avoids the node and edges
Loco-01 still occupies. The chip ends **COMPLETED**.

### App 2: start with "DFR Sortie & DAA Conflict Failover"

This preset is the first thing to click for App 2.

1. **Alert.** A short press at D2 creates a CAD_911 incident and an overwatch station with no unit
   assigned.
2. **Sortie.** The agent launches DFR-Scout-01 at flight level 150 on A1, A2, B2, C2, D2. The badge reads
   FL150.
3. **DAA conflict.** When Scout-01 reaches B2, the preset injects a detect-and-avoid conflict on B2_C2
   ("Injecting DAA conflict on B2_C2"). Scout-01 holds position on that edge with a fault. The agent
   draws a red TFR polygon on B2_C2 that carries its reason text.
4. **Relief.** The agent moves the overwatch station to DFR-Relief-02 and launches it at flight level 300
   along A4, A3, B3, C3, C2, D2. The badge reads FL300. When Relief-02 is on station, the response
   stopwatch stops at that moment.
5. **Completion.** Overwatch time accumulates on the station. When it reaches the Overwatch_Duration
   (2:00 by default), the incident becomes **COMPLETE**, the wayside LED turns green, and the chip shows
   **COMPLETED**.

The other App 2 presets are:

- **C2-Link Loss (LWT) Overwatch Failover.** Scout-01 goes on station at flight level 150, then its C2 link
  is cut. The map shows it OFFLINE at its last position. The agent hands the station to Relief-02 at flight
  level 300. The incident completes when overwatch accumulates.
- **Bingo-Fuel Planned Relief.** Scout-01 goes on station at flight level 150, then its battery drops to 34
  percent. Its gauge is marked BINGO. Relief-02 is stacked at flight level 300 and takes the station.
  Scout-01 flies home to A1 and lands. The incident completes when overwatch accumulates.

Each App 2 preset ends only when overwatch has accumulated for the full Overwatch_Duration. At the default
of 120 seconds, that means about two minutes of overwatch time per run. The stopwatch counts
minutes and seconds (MM:SS) from the moment the incident is created until overwatch is first established.

### Judge controls

- **Stop** in the Demo Scenarios area cancels the running preset.
- Launching another preset cancels the running one and starts the new one.
- **Reset** in the Judge_Control_Bar returns the simulation to its starting state. It also cancels a
  running preset.
- The Clear_Obstacle control removes a fault from an edge. The faulted vehicle then finishes the edge
  and returns to idle, unless another vehicle blocks the far node. In that case the dashboard shows a
  Recovery_Pending record.
- After **Kill**, the Reconnect control brings a killed simulated Unit back at its last Node. It returns
  `AWAITING_RESTORE`, and then **Restore at Node** confirms its Node.

## Optional: an LLM for the agent

**The scripted fallback is the recommended main path.** Without an API key, the demo runs the
deterministic Scripted_Fallback_Policy, which needs no network. The banner then reads **Scripted fallback
active**. This is the path that the presets are tested against. Use a real LLM as a backup operational
path when you want live reasoning on screen, not as the reliable demo path.

With a provider and a key, the banner reads **Agent: LLM (<provider>, <model>)**. A real model may propose
different tool calls from the scripted run. A preset may then end **FAILED**, with the reason shown in its
chip. This is expected, because the model is not scripted to match the presets.

The key comes from the environment or an env file that is excluded from git. Never commit it, and do not
pass it on a command line. The launcher adds no option that prints a secret, and `--doctor` reports only
whether the key is present. The Core_Engine keeps the key as a `SecretStr` and never writes it to a log, a
trace item, a Dashboard message, or an error message.

### Anthropic

Install the optional Anthropic extra and set three variables.

```sh
.venv/bin/python -m pip install -e "./skeleton-core[llm-anthropic]"
# If you used Option A (uv), run this instead:
# uv pip install -e "./skeleton-core[llm-anthropic]"

export BONEYARD_LLM_PROVIDER=anthropic
export BONEYARD_LLM_MODEL=<a model id your account can use>
export BONEYARD_LLM_API_KEY=<your key>

.venv/bin/python scripts/demo.py --app app1
```

### OpenAI-compatible endpoint

Use `BONEYARD_LLM_PROVIDER=openai-compatible` for a custom endpoint that speaks the OpenAI chat API. This
includes an Azure OpenAI or other custom OpenAI-compatible endpoint: set the base URL to the deployment's
endpoint and set `BONEYARD_LLM_MODEL` to the deployment name or model name the endpoint expects.

The provider uses the optional `langchain-openai` package. It is not installed by default and is not part
of the core test path. Install it in the same `.venv`:

```sh
.venv/bin/python -m pip install langchain-openai

export BONEYARD_LLM_PROVIDER=openai-compatible
export BONEYARD_LLM_BASE_URL=<an http or https endpoint URL without embedded credentials>
export BONEYARD_LLM_MODEL=<deployment or model name>
export BONEYARD_LLM_API_KEY=<your key>

.venv/bin/python scripts/demo.py --app app1
```

All three settings are required for `openai-compatible`. Startup names each missing one
(`BONEYARD_LLM_BASE_URL`, `BONEYARD_LLM_MODEL`, or `BONEYARD_LLM_API_KEY`). The base URL must be an HTTP or
HTTPS URL with a host and no embedded `user:password`; a malformed value is rejected without being echoed.

### Rehearse the LLM: scripts/rehearse_llm.py

Before a presentation, make one minimal provider request from the same environment. The script loads the
Core_Engine settings, builds the configured model, sends the prompt `Reply with OK`, and prints a success
line with the elapsed seconds. It prints no key and no base URL, and it has no secret-printing option.

```sh
.venv/bin/python scripts/rehearse_llm.py
```

It exits 0 on success and 1 on any failure. A failure names the missing setting or package, or the exception
type for a provider error. The script is a manual check: it is not part of the pytest suites or the
Test_Hook.

## End-to-end flow

This section narrates what happens from the launcher to the **COMPLETED** chip. It uses the real code path
of the lean release.

1. **Launcher and preflight.** `scripts/demo.py` checks both `boneyard.apps` entry points, the core and app
   UI builds, the UI `node_modules` folders, and the selected port. `--doctor` stops here. With `--build`
   it runs missing `npm ci` and `npm run build` steps first. It then starts
   `python -m core_engine --host 127.0.0.1 --port <port>` with `BONEYARD_RUN_MODE=SIM`, `BONEYARD_APP`,
   and `BONEYARD_BROKER_MODE=embedded`. `--fast`, `--open`, explicit environment values, and `BONEYARD_LLM_*`
   passthrough apply to this child. The launcher never prints an environment value.
2. **Core_Engine startup and validation.** `BoneyardSettings.load()` reads every `BONEYARD_*` once and
   collects invalid settings. `load_plugin()` resolves the app through the `boneyard.apps` entry-point
   group, then checks the app's `validate_settings()`, the Demo_Scenario_Spec catalogue, the LLM settings,
   and (when hosted) the hosted broker and loopback checks. A missing Scripted_Fallback_Policy names the
   app. Any error exits with code 2 before a Broker or Dashboard connection. The tool registry is then
   built; a duplicate tool name or an unlock tool is a startup error.
3. **Embedded_Broker.** In SIM with `BONEYARD_BROKER_MODE=embedded`, one in-process `EmbeddedBroker` has
   no network listener. The Core_Engine client is `boneyard-core` and each simulated device gets its own
   client. The broker's command ACL allows only `boneyard-core` to publish to
   `fleet/units/+/cmd` and `fleet/sectors/+/cmd`; any other client's command publish is dropped and logged.
   The simulator's `abort()` closes a connection without DISCONNECT, so the broker delivers that device's
   Last Will at once.
4. **Static mounts and `/ws`.** The Dashboard serves `GET /` and the core web build, mounts the app's
   `ui/dist` under `/app/` (so `/app/panels.js` and `/app/theme.css`), and serves `/index.html`,
   `/boneyard-ui.js`, and CSS with `Cache-Control: no-store`. The browser connects to `/ws`; it never
   connects to the broker and never receives broker credentials.
5. **`hello` / `snapshot`.** On connect and reconnect the server sends `hello` with the app name, Run_Mode,
   aliases, theme and panel modules, `control_labels`, the Demo_Scenario_Spec catalogue in registration
   order, the current `scenario_status`, and `engine_status`. It then sends a full `snapshot` view model.
   The browser renders the server's strings only.
6. **Start here.** The Judge_Control_Bar shows the **Demo Scenarios** area with one launch control per
   catalogue entry. The first entry has the **Recommended** badge, and the **Start here** card offers the
   same preset. Launching sends `sim.run_scenario` with that entry's id. The runner starts, the status
   leaves `IDLE`, and the card stays hidden for that page.
7. **Runner steps.** The Demo_Scenario_Runner runs step 1, "Resetting simulation", through the same
   `ControlService` handler as a Judge reset, with `origin=RUNNER` so it does not cancel its own run. It
   then runs the registered steps in order: an alert action, a wait predicate evaluated on each committed
   snapshot, and a fault action (obstacle, kill, or battery). The runner publishes no MQTT message and
   submits no Tool_Call. It only calls `ScenarioActionPort.execute` on the same control handlers as the
   Judge_Control_Bar. Each step change fans out as a `scenario_status` message.
8. **Foreman trigger and tool resolution.** The World_State_Graph creates the Incident (and the app's
   Manifest, station, or reservations) and emits a trigger. The CycleRunner starts at most one reasoning
   cycle, subject to the cycle rate limit. The Foreman uses the LLM or the Scripted_Fallback_Policy. Each
   proposed Tool_Call is resolved: argument parsing, Path_Planner routing for routed tools, and a
   `ProposedAction` with command ids and a digest. `NO_ROUTE` returns to the model with no command.
9. **Policy_Gate and transaction.** `ApplyApprovedAction` runs inside one World_State_Graph transaction.
   `validate_action` is the final template method: core rules first, in the fixed order (`INVALID_ACTION`,
   `HALT_LATCHED`, `UNIT_UNAVAILABLE`, `BATTERY_LOW`, `EDGE_LOCKED`, `EDGE_CONFLICT`), then the app's
   `check_domain_rules` only when all core rules pass. An exception fails closed as `GATE_ERROR`. An
   approval applies the app effects (Reserved_Edges, Manifest_Route_Command, custody, Flight_Plan, TFR, or
   station) in that same commit, so no state can change between validation and effect. A rejection returns
   the reason code to the Foreman and publishes nothing.
10. **CommandPublisher.** The publisher is the only holder of a publishing transport. It checks the
    approved result, action id, digest, and that the action id was not already published. It takes
    `publish_lock`, re-checks a non-`HALT` Unit command against the Unit's Halt_Latch with no `await`
    between the check and the enqueue, and publishes the codec-serialized command at QoS 1. A broker-down
    publish is discarded as `PUBLISH_FAILED`; an approval raced by an E-Stop is refused as `HALT_LATCHED`.
    Both trigger the app's compensation path. The command ids are the ones the resolver allocated.
11. **Broker ACL.** The Embedded_Broker sees the Core_Engine client `boneyard-core` publishing to the
    `fleet/units/{id}/cmd` or `fleet/sectors/{zone}/cmd` topic, so it delivers the command to the matching
    simulated device. A command published by any other client would be dropped here even if it bypassed a
    higher layer.
12. **Simulated device response.** The simulated Unit validates the command, moves one Edge per step
    interval, and publishes `NODE_REACHED`, telemetry, and then `ROUTE_COMPLETE` (or `FAULT_OBSTACLE`,
    `HALTED`, or `CMD_REJECTED`). The wayside publishes alerts and changes its LED on a sector `COMPLETE`.
    A killed Unit's socket closes without DISCONNECT, so its Last Will `STATUS_OFFLINE` is delivered at
    once.
13. **World_State_Graph update.** MQTT ingress parses each payload with the Message_Codec and submits it
    to the single-writer World_State_Graph. The reducer discards out-of-sequence messages, applies the
    telemetry or event in one commit, runs app extension hooks, and emits triggers. A fault locks its Edge
    in that same commit; a `HALTED` or `CMD_REJECTED` updates the Unit and the app's reservation or
    rollback state.
14. **Dashboard delta.** The DashboardHub diffs the view model and pushes `delta` messages, plus `trace`
    items, `scenario_status`, `engine_status`, and a 1 Hz `tick`. The browser updates the map, badges,
    SLA or overwatch rows, trace, and banners in every connected session.
15. **`scenario_status` COMPLETED.** When the final step's wait predicate holds (for example the
    Scenario_Incident is `COMPLETE`), the runner sets `COMPLETED` and broadcasts it. The Judge_Control_Bar
    shows the green **COMPLETED** chip with the scenario title until the next run. A timeout, a rejected
    action, a predicate error, or a Scenario_Incident in `NEEDS_OPERATOR`, `AGENT_TIMEOUT`, or `CANCELLED`
    ends the run `FAILED` with the error text instead.

The same pipeline runs every preset. Only the injected alert and fault differ. App 1 completes through
`complete_dock_delivery` and a sector `COMPLETE`; App 2 completes through the overwatch ticker and then a
gated sector `COMPLETE`. In fallback mode the app's Scripted_Fallback_Policy makes the same decisions the
LLM would, still through the resolver, gate, transaction, and publisher.

## Optional: an external Mosquitto broker

The default path uses an in-process broker. To use Mosquitto instead, start the broker with the SIM
configuration, then point the launcher at it. The configuration listens on `127.0.0.1:1883` only and allows
anonymous clients, so use it on this machine only.

```sh
mosquitto -c skeleton-core/broker/mosquitto.sim.conf
```

In another terminal:

```sh
.venv/bin/python scripts/demo.py --app app1 --broker-url mqtt://127.0.0.1:1883
```

Start Mosquitto before the launcher. The launcher checks only the dashboard, not the broker.

## Run the tests

The test suites need no LLM, no network access, and no hardware. Each command runs from the repository root.

```sh
.venv/bin/python -m pytest skeleton-core/tests -q
.venv/bin/python -m pytest app1-yard-dispatcher/tests -q
.venv/bin/python -m pytest app2-drone-dfr-utm/tests -q
npm --prefix skeleton-core/ui_components/web test
```

The app suites start the real server process for their live smoke tests. Those tests stay on `127.0.0.1`.
The Playwright browser suite is separate: `npm --prefix skeleton-core/ui_components/web run e2e`. It is not
part of `npm test`.

## Troubleshooting

**Run `--doctor` first.** It checks both entry points, the UI builds and `node_modules`, the port, the
Broker_Mode, and LLM presence booleans without starting the server. It exits 1 and names the missing items.

**The launcher says a UI build file or `node_modules` is missing.**
The message names each missing file and the command that fixes it. With `--build`, the launcher runs
`npm --prefix <ui-folder> ci` for a missing `node_modules` before the matching `npm run build`. Without
`--build`, run the `ci` and `build` commands in [Build the UIs](#build-the-uis) yourself.

**`npm: command not found`, or the build fails at `tsc` or `vite`.**
Install Node.js and npm. Then run the `ci` step for that folder again, so its `node_modules` exist.

**Startup fails with `no entry point 'app1' in group 'boneyard.apps'`.**
The app package is not installed in the Python environment that runs the launcher. The launcher starts the
Core_Engine with the same Python that runs `scripts/demo.py`. Run the install command from Option B with
that same `.venv`, then run the entry-point check. The check must print `['app1', 'app2']`.

**The launcher reports that the port is already in use.**
A fixed port that is bound on `127.0.0.1` stops the launch before the Core_Engine starts. The message names
the port and `--port auto`. Use `--port auto` to let the launcher pick a free port, or choose another port
with `--port <N>`. `--doctor --port auto` shows the chosen port.

**The launcher reports that the dashboard did not answer, or that Core_Engine exited.**
The launcher prints the last 40 lines of Core_Engine output. Look for `address already in use`. That means
another program holds the port. Stop it, or use `--port auto`. If the launcher prints a dashboard URL and
then reports that Core_Engine exited, another process on the same port answered first. Use `--port auto` to
pick a free port.

**The browser did not open.**
`--open ask` only prompts on a tty and does nothing without one. Use `--open yes` to open the browser
automatically, or open the printed URL yourself. `--open no` intentionally never opens it.

**Startup fails with `the provider package 'langchain-anthropic' is not installed`.**
You set `BONEYARD_LLM_PROVIDER` but did not install the Anthropic extra. Install it with the command under
[Optional: an LLM for the agent](#optional-an-llm-for-the-agent). To run without a model, unset
`BONEYARD_LLM_PROVIDER`.

**Startup fails with `the provider package 'langchain-openai' is not installed`.**
You selected `openai` or `openai-compatible` without the package. Install it with
`.venv/bin/python -m pip install langchain-openai`, or unset the provider to use the scripted
fallback.

**Startup fails with `BONEYARD_LLM_MODEL: is required`.**
When a provider and a key are set, the model name is required too. Set `BONEYARD_LLM_MODEL`. For
`openai-compatible`, `BONEYARD_LLM_BASE_URL`, `BONEYARD_LLM_MODEL`, and `BONEYARD_LLM_API_KEY` are all
required, and the error names each missing setting.

**The LLM rehearsal fails.**
Run `.venv/bin/python scripts/rehearse_llm.py`. It makes one minimal request and prints the latency on
success, or the missing setting or package, or the exception type, on failure. It never prints the key or
the base URL. A non-zero exit means the model path is not usable for a demo; use the scripted fallback.

**The launcher exits with a usage message.**
`--app` is required and must be `app1` or `app2`.
