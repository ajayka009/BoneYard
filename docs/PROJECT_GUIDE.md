# BONE-YARD project and demo guide

## What BONE-YARD is

BONE-YARD is a reusable edge Physical AI and safety-interlock skeleton. One shared core
(`skeleton-core`) runs either of two apps on the same 4x4 grid testbed:

- **Yard Dispatcher (App 1)** sends priority manifests to Dock D2. It uses railway-style block
  reservations and transfers custody of a manifest between Loco-01 and Loco-02 when a vehicle is
  faulted, offline, stale, or halt-latched.
- **Drone DFR UTM (App 2)** launches drones as first responders to Sector D2 at flight levels 150
  and 300. It manages Flight_Plans, temporary flight restrictions (TFRs), overwatch stations,
  bingo-fuel returns to base, and relief or failover between DFR-Scout-01 and DFR-Relief-02.

The point of the project is not the vehicle motion. It is the separation between a proposer and a
deterministic safety gate:

- A language model or the deterministic Sc- A language model or the deterministic Sc- - - A language model or ts - A language model or the deterministic Sc- A language model or the determiniali- A language model  cu- A language model or the deterministic Sc- A language model or the deterministic Sc- ti- A language model or the deterministic Sc- A language model or the ds ow- A language model or the deterministic Sc- A lang model can suggest an unsafe action. The gate, not the model, decides whether it reaches a device.

## What the simulation shows

The testbed is a 4x4 grid of Nodes A1 to D4, with 24 Edges between neighbouring Nodes. Two Units
start at the Home_Nodes: unit1 at A1 and unit2 at A4. A Sector Trigger at D2 raises SHORT or LONG
alerts. Vertiport pads can be configured at A1 and A4.

The Dashboard is the main view. It contains:

- The grid map, Unit positions, flight levels, battery, locked and reserved Edges, TFRs, Incidents,
  Halt_Latches, and Recovery_Pending records.
- The reasoning trace, including tool calls, gate decisions, tool results, HALT entries, and
  scenario status.
- The Judge_Control_Bar with Demo Scenarios, alerts, obstacle and kill controls, reset, reconnect,
  and battery controls. It is visible in SIM only.
- The Operator controls: E-Stop, per-Unit halt, Unit_Recover, Release, Incident_Retry, and
  Incident_Cancel  Incident_Cancel  Incident_Cancel  Incident_Cancel  Incident_Cancel  mo  Incident_Cahe i  Incident_Cancel  Inoker  Incident_Cancel  Incident_Cancel  Incident_Cancd   Incident_Cans   Incident_Cancel  IncidentA p  Incident_Cancel  Incident_Cancel  Incident_Cancel  Incident_Cancel  Incident_Cancel  mo  Inci
then sends an alert and injects a fault. The agent, the gate, and the publisher make all routing
decisions after that. A preset ends only when the app's completion condition is met.

### App 1: Yard Dispatcher

| Preset | What happens | What to watch |
|---|---|---|
| D2 Heavy Manifest & Obstacle Failover | A LONG alert creates a HEAVY manifest. Loco-01 takes custody and drives toward D2. At B2 an obstacle is placed on B2_C2. Loco-01 faults and the Manifest is handed to Loco-02, which takes a bypass Route and delivers it. | The red Edge, handoff_manifest approval, custody change, SLA row, and green wayside LED. |
| LWT Power-Loss Failover | A SHORT alert creates a STANDARD manifest. Loco-01 loses power at A2 or B2 and goes OFFLINE. Loco-02 takes custody and avoids the position Loco-01 still occupies. | The OFFLINE Unit, bypass Route, custody handoff, and delivery. |

### App 2: Drone DFR UTM

| Preset | What happens | What to watch |
|---|---|---|
| DFR Sortie & DAA Conflict Failover | A SHORT alert creates a CAD_911 Incident. DFR-Scout-01 launches at FL150. At B2 a detect-and-avoid conflict is injected on B2_C2. A TFR is declared, the station moves to DFR-Relief-02 at FL300, and overwatch accumulates to completion. | The TFR polygon, station handoff, response stopwatch, overwatch timer, and completion. |
| C2-Link Loss (LWT) Overwatch Failover | Scout-01 establishes overwatch at FL150, then its C2 link is cut. It goes OFFLINE at its last position and Relief-02 takes the station at FL300. | The OFFLINE Unit, handoff, and continued overwatch accumulation. |
| Bingo-Fuel Planned Relief | Scout-01 is on station at FL150 when its battery drops to 34 percent. Relief-02 is stacked at FL300, takes the station, and Scout-01 flies home to A1 and lands. | The BINGO gauge, planned relief, return Route, and completion. |

## Hosted demo: individual app URLs

The hosted demo has two independent app URLs. There is no app selector page.

- App 1: https://app1.136.71.79.164.nip.io
- App 2: https://app2.136.71.79.164.nip.io

Both URLs use HTTPS and the same HTTP Basic Auth realm. The username is demo. The password is
stored in deploy/hosted/.demo-credentials on the machine that set up the deployment and is not
committed to the repository. A browser may ask for the credentials once per app URL.

Each browser tab is a new demo session:

- Opening a new tab starts the simulation from its canonical state: Units at their Home_Nodes, no
  Incidents, no locks, no Halt_Latches, no Recovery_Pending records, and the wayside LED green.
- Reloading the same tab keeps the same session key, so a temporary connection loss does not reset
  the simulation.
- A reconnect from the same tab resumes the running simulation. A new tab starts from scratch.
- Every session sees the same shared simulation. If two people open the same app, a new session
  from either person resets the shared state for both. For a clean demo, use one browser tab per
  app, or coordinate resets between viewers.

The hosted apps run with a 1 s simulated step and 10 s of App 2 overwatch. That keeps each preset
short enough to show live.

## Run locally

Install the workspace and build the UIs once, following the README. Then start one app:

```sh
.venv/bin/python scripts/demo.py --app app1 --fast --open=yes
.venv/bin/python scripts/demo.py --app app2 --fast --open=yes --port 8001
```

--fast sets a 0.5 s step and 5 s overwatch only when the matching environment variable is not
already set. An explicit environment value always wins. Without --fast, App 2 uses 120 s of
overwatch per preset. Use --doctor to check the install before a presentation:

```sh
.venv/bin/python scripts/demo.py --app app1 --doctor
```

The launcher prints the URL and the preset titles. It prints no environment values. Stop it with
Ctrl-C.

## How to present a preset

1. Open the app URL or the local launcher URL in a new tab. The simulation starts in its canonical
   state.
2. In the Judge_Control_Bar, find the Demo Scenarios area. The first preset has the Recommended
   badge. Until a run starts, a Start here card above the catalogue offers the same preset.
3. Launch the preset. The status pill shows the step number and label. The runner resets, sends the
   alert, and injects the fault.
4. Watch the trace. It shows each tool call, the gate decision, and the tool result. The map shows
   the Route, locks, reservations, TFRs, and custody or station changes.
5. Wait for the COMPLETED chip. For App 1 the wayside LED turns green and the SLA row clears. For
   App 2 the overwatch timer reaches the configured duration and the Incident completes.
6. Use Stop to cancel a run, or launch another preset to replace it. Reset returns the simulation to
   its canonical state. A new tab also starts clean.

## Operating the hosted demo

The GCP deployment uses one VM named boneyard-demo in zone us-central1-a, with static IP
136.71.79.164. Caddy terminates TLS, checks the shared Basic Auth credentials, and routes the two
app hostnames to the two Core_Engine containers. The apps use the embedded broker, so no MQTT
service or MQTT firewall rule exists. Only TCP 443 is open to the internet. SSH is restricted to
the operator IP that created the VM.

The deployment files live in deploy/hosted/:

- Dockerfile builds the core and both app UI bundles, then installs the Python workspace.
- docker-compose.yml starts app1, app2, and caddy.
- Caddyfile defines the two app hostnames and the shared Basic Auth realm.
- auth.env holds the bcrypt hash. The plaintext password is in .demo-credentials. Both files are
  gitignored and are never baked into the image.

The containers set BONEYARD_RESET_ON_CONNECT=true, which starts a new browser session from the
canonical state. The reset runs through the same ControlService handler as a Judge reset.

To rebuild after a code change, copy the source tree to the VM, then run:

    cd /opt/boneyard-src
    sudo docker-compose -f deploy/hosted/docker-compose.yml up -d --build

To stop the VM and its charges:

    gcloud compute instances stop boneyard-demo --zone=us-central1-a

## Troubleshooting

- A 401 response means the browser did not send the shared credentials. Reopen the URL and sign in
  with the username demo and the password from .demo-credentials.
- A 502 response means Caddy is running but an app container is still starting or has failed. Check
  the container logs on the VM.
- If a simulation looks mid-run, open a new tab. A new browser session starts from the canonical
  state. Reloading the same tab deliberately does not reset it.
- If the browser keeps an old page after a rebuild, hard-refresh it. The server sends no-store for
  HTML, JavaScript, and CSS.
- If the LLM banner is not shown, check that the provider package, model, API key, and (for an
  OpenAI-compatible provider) BONEYARD_LLM_BASE_URL are set. The scripted fallback remains the
  reliable path.
