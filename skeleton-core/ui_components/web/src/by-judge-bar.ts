// Judge_Control_Bar (Requirement 12.4, 13.6, 13.9). Rendered only in SIM. It drives the
// Virtual_Hardware_Simulator through allow-listed controls and holds no safety logic: every
// argument is validated by the Core_Engine (`BAD_ARGUMENT`, 12.8), and the rejection reason is
// shown beside the bar (13.9). Edge and Unit choices come from the server view model;
// the obstacle label comes from `hello.control_labels` ("Inject DAA conflict" in App 2).
//
// It also offers Incident_Retry and Incident_Cancel for the Incidents the server lists in
// `view.controls` (24.10) and Unit_Recover for each FAULTED Unit (12.4). These control types
// are also sent by `by-incident-controls` and `by-estop-bar`, so the bar shows their
// rejections only for controls it sent itself. The E_Stop and Release controls live in
// `by-estop-bar`.
//
// Demo Scenarios area (13.10–13.12): one launch control per catalogue entry received in
// `hello`/`snapshot`, in catalogue order, labelled with the entry's title and description.
// The bar holds no scenario ids or labels of its own. Launch controls stay enabled while a run
// is RUNNING because a new `sim.run_scenario` cancels and replaces it (22.11). While RUNNING a
// Stop control and a progress pill are shown; a terminal status is shown as a chip with the
// title (and `error` for FAILED) until the next run starts. While disconnected every scenario
// control is disabled and the last status is marked "not live".
//
// Start here guidance (37): the first catalogue entry carries a `Recommended` badge and, while
// no run has been observed in this component instance, a Start here card above the catalogue
// offers the same first entry as the obvious first preset. Both are server-catalogue driven;
// the card hides on the first status other than IDLE and returns when the status is IDLE again
// (a Judge reset clears the run status).
//
// Theming: apps restyle the bar through `--by-ok`, `--by-warn`, `--by-fail`, `--by-muted`.

import { LitElement, css, html, nothing } from "lit";
import { themeTokens } from "./theme.js";
import { SentTracker, hasReason, toWireControl } from "./operator-controls.js";
import type {
  ClientControl,
  ControlResultMessage,
  DashboardView,
  JsonValue,
  RunMode,
  ScenarioCatalogueEntry,
  ScenarioStatusPayload,
} from "./protocol.js";

/** Control types only this bar sends. A rejection of one is shown even when the tracker cannot
 *  match it (for example after a reconnect). */
export const BAR_ONLY_CONTROLS: ReadonlySet<string> = new Set([
  "sim.trigger_alert",
  "sim.place_obstacle",
  "sim.kill_unit",
  "sim.set_battery",
  "sim.reset",
  "sim.run_scenario",
  "sim.cancel_scenario",
  "sim.reconnect_unit",
]);

/** Control types this bar sends; kept for compatibility. Shared Operator controls
 *  (`op.clear_obstacle`) are included, but their rejections are shown only when this bar sent
 *  them. `op.restore_unit` lives in the E-Stop bar and is deliberately absent. */
export const JUDGE_BAR_CONTROLS: ReadonlySet<string> = new Set([
  ...BAR_ONLY_CONTROLS,
  "op.clear_obstacle",
]);

/** Scenario control types; their rejections are shown beside the Demo Scenarios area. */
export const SCENARIO_CONTROLS: ReadonlySet<string> = new Set([
  "sim.run_scenario",
  "sim.cancel_scenario",
]);

/** Progress pill text while a run is RUNNING (13.11). */
export function progressText(s: ScenarioStatusPayload): string {
  return `Step ${s.step_index}/${s.total_steps}: ${s.step_label}`;
}

const TERMINAL_STATUSES: ReadonlySet<string> = new Set(["COMPLETED", "CANCELLED", "FAILED"]);

export const DEFAULT_OBSTACLE_LABEL = "Place obstacle";

type SendFn = (control: ClientControl) => boolean;

function controlType(control: JsonValue | undefined): string | null {
  if (control !== null && typeof control === "object" && !Array.isArray(control)) {
    const t = (control as Record<string, JsonValue>).type;
    return typeof t === "string" ? t : null;
  }
  return null;
}

/** Battery input to wire value: an integer stays a number; anything else is sent as typed so
 *  the server rejects it with `BAD_ARGUMENT` naming the argument (12.8). */
export function batteryValue(raw: string): JsonValue {
  const trimmed = raw.trim();
  if (/^-?\d+$/.test(trimmed)) return Number(trimmed);
  return trimmed;
}

function makeSelect(testId: string, label: string, onChange: (value: string) => void): HTMLSelectElement {
  const s = document.createElement("select");
  s.dataset.testid = testId;
  s.setAttribute("aria-label", label);
  s.addEventListener("change", () => onChange(s.value));
  return s;
}

/** Replace a select's options through DOM APIs (textContent, no HTML parsing) when they
 *  changed, and select `selected`. */
export function syncOptions(
  select: HTMLSelectElement,
  options: readonly { value: string; label: string }[],
  selected: string,
): void {
  const current = Array.from(select.options).map((o) => `${o.value}\u0000${o.text}`);
  const wanted = options.map((o) => `${o.value}\u0000${o.label}`);
  if (current.length !== wanted.length || current.some((c, i) => c !== wanted[i])) {
    select.replaceChildren(
      ...options.map((o) => {
        const opt = document.createElement("option");
        opt.value = o.value;
        opt.textContent = o.label;
        return opt;
      }),
    );
  }
  select.value = selected;
}

export class ByJudgeBar extends LitElement {
  static override properties = {
    runMode: { attribute: "run-mode" },
    view: { attribute: false },
    connected: { type: Boolean },
    send: { attribute: false },
    controlLabels: { attribute: false },
    lastResult: { attribute: false },
    demoScenarios: { attribute: false },
    scenarioStatus: { attribute: false },
    edgeId: { state: true },
    unitId: { state: true },
    battery: { state: true },
    incidentId: { state: true },
    cancelReason: { state: true },
  };

  declare runMode: RunMode | null;
  declare view: DashboardView | null;
  declare connected: boolean;
  declare send: SendFn | null;
  declare controlLabels: Record<string, string>;
  declare lastResult: ControlResultMessage | null;
  declare demoScenarios: ScenarioCatalogueEntry[];
  declare scenarioStatus: ScenarioStatusPayload | null;
  declare edgeId: string;
  declare unitId: string;
  declare battery: string;
  declare incidentId: string;
  declare cancelReason: string;

  private readonly tracker = new SentTracker();

  /** Latched once any non-IDLE Scenario_Status has been observed (37.1, 37.2). Kept for the
   *  lifetime of this element so a reconnect (which re-sends IDLE snapshots) never shows the
   *  Start here card again. */
  private hasObservedRun = false;

  constructor() {
    super();
    this.runMode = null;
    this.view = null;
    this.connected = false;
    this.send = null;
    this.controlLabels = {};
    this.lastResult = null;
    this.demoScenarios = [];
    this.scenarioStatus = null;
    this.edgeId = "";
    this.unitId = "";
    this.battery = "100";
    this.incidentId = "";
    this.cancelReason = "";
    this.edgeSelect = makeSelect("edge-select", "Edge", (v) => (this.edgeId = v));
    this.unitSelect = makeSelect("unit-select", "Unit", (v) => (this.unitId = v));
    this.incidentSelect = makeSelect("incident-select", "Incident", (v) => (this.incidentId = v));
  }

  // The selects are built with DOM APIs and rendered as Lit child nodes: a `<select>` inside a
  // Lit template is not kept by every DOM implementation (happy-dom drops its parts).
  private readonly edgeSelect: HTMLSelectElement;
  private readonly unitSelect: HTMLSelectElement;
  private readonly incidentSelect: HTMLSelectElement;

  static override styles = [
    themeTokens,
    css`
      :host {
        display: block;
      }
      .bar {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.5rem 1rem;
        padding: 0.4rem 0.75rem;
        border-bottom: 1px solid var(--_edge);
        background: var(--_panel);
      }
      .group {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.3rem;
        min-width: 0;
      }
      .group-label {
        font-size: 0.75rem;
        color: var(--_muted);
        text-transform: uppercase;
        letter-spacing: 0.04em;
      }
      button,
      select,
      input {
        font: inherit;
        font-size: 0.85rem;
        color: var(--_fg);
        background: var(--_bg);
        border: 1px solid var(--_edge);
        border-radius: 4px;
        padding: 0.15rem 0.45rem;
        max-width: 100%;
        min-width: 0;
      }
      input[type="number"] {
        width: 4.5rem;
      }
      button:hover:not([disabled]) {
        border-color: var(--_accent);
      }
      button[disabled],
      select[disabled],
      input[disabled] {
        opacity: 0.5;
        cursor: not-allowed;
      }
      .warn {
        border-color: var(--_warn);
      }
      .fail {
        border-color: var(--_fail);
      }
      .ok {
        border-color: var(--_ok);
      }
      .rejection {
        flex-basis: 100%;
        color: var(--_fail);
        font-size: 0.85rem;
      }
      .rejection code {
        font-weight: 700;
      }
      .scenarios {
        flex-basis: 100%;
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.4rem 0.6rem;
      }
      .scenario-state {
        display: inline-flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.4rem 0.6rem;
      }
      .scenario-launch {
        display: inline-flex;
        flex-direction: column;
        align-items: flex-start;
        text-align: left;
        max-width: 100%;
      }
      .scenario-title {
        font-weight: 600;
      }
      .scenario-desc {
        font-size: 0.75rem;
        color: var(--_muted);
      }
      .pill,
      .chip {
        font-size: 0.8rem;
        padding: 0.1rem 0.55rem;
        border-radius: 999px;
        border: 1px solid var(--_edge);
      }
      .pill {
        border-color: var(--_accent);
      }
      .chip-COMPLETED {
        border-color: var(--_ok);
        color: var(--_ok);
      }
      .chip-CANCELLED {
        border-color: var(--_muted);
        color: var(--_muted);
      }
      .chip-FAILED {
        border-color: var(--_fail);
        color: var(--_fail);
      }
      .scenario-error {
        color: var(--_fail);
      }
      .start-here {
        flex-basis: 100%;
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.4rem 0.6rem;
        padding: 0.5rem 0.65rem;
        border: 1px solid var(--_accent);
        border-radius: 6px;
      }
      .start-here-title {
        font-weight: 700;
      }
      .start-here-desc {
        font-size: 0.8rem;
        color: var(--_muted);
      }
      .badge-recommended {
        display: inline-block;
        margin-left: 0.4rem;
        padding: 0.05rem 0.4rem;
        border-radius: 999px;
        border: 1px solid var(--_ok);
        color: var(--_ok);
        font-size: 0.7rem;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.04em;
        vertical-align: middle;
      }
    `,
  ];

  private sendControl(control: ClientControl): void {
    if (!this.connected || this.send === null) return;
    this.tracker.record(control);
    this.send(control);
  }

  /** Open Incidents offered for retry/cancel, from the server's `incident_cancel` list. */
  private get incidentIds(): string[] {
    return (this.view?.controls?.incident_cancel ?? []).map((c) => String(c.incident_id));
  }

  private get selectedIncident(): string {
    return this.incidentIds.includes(this.incidentId) ? this.incidentId : (this.incidentIds[0] ?? "");
  }

  private get edgeIds(): string[] {
    return Object.keys(this.view?.edges ?? {}).sort();
  }

  private get units(): { id: string; alias: string }[] {
    return Object.values(this.view?.units ?? {})
      .map((u) => ({ id: u.unit_id, alias: u.alias }))
      .sort((a, b) => a.id.localeCompare(b.id));
  }

  // Selected values fall back to the first option so the selects always send a real choice.
  private get selectedEdge(): string {
    return this.edgeIds.includes(this.edgeId) ? this.edgeId : (this.edgeIds[0] ?? "");
  }

  private get selectedUnit(): string {
    const ids = this.units.map((u) => u.id);
    return ids.includes(this.unitId) ? this.unitId : (ids[0] ?? "");
  }

  override willUpdate(): void {
    // The Start here card returns once the observed run is gone (a Judge reset sets IDLE).
    if (this.scenarioStatus !== null) {
      this.hasObservedRun = this.scenarioStatus.status !== "IDLE";
    }
    const off = !this.connected;
    syncOptions(this.edgeSelect, this.edgeIds.map((id) => ({ value: id, label: id })), this.selectedEdge);
    syncOptions(
      this.unitSelect,
      this.units.map((u) => ({ value: u.id, label: u.alias })),
      this.selectedUnit,
    );
    syncOptions(
      this.incidentSelect,
      this.incidentIds.map((id) => ({ value: id, label: id })),
      this.selectedIncident,
    );
    for (const s of [this.edgeSelect, this.unitSelect]) s.disabled = off;
    this.incidentSelect.disabled = off || this.incidentIds.length === 0;
  }

  /** Bar-only controls always show their rejection; shared controls only when this bar sent
   *  them (13.9). */
  private shouldShowRejection(type: string): boolean {
    if (BAR_ONLY_CONTROLS.has(type)) return true;
    return this.tracker.rejectionFor(this.lastResult) !== null;
  }

  private rejection() {
    const r = this.lastResult;
    if (r === null || r.accepted) return nothing;
    const t = controlType(r.control);
    if (t === null) return nothing;
    // Scenario rejections are shown beside the Demo Scenarios area instead.
    if (SCENARIO_CONTROLS.has(t)) return nothing;
    if (!this.shouldShowRejection(t)) return nothing;
    return html`<div class="rejection" role="alert" data-testid="judge-rejection">
      ${t} rejected: <code>${r.reason_code}</code> ${r.message}
    </div>`;
  }

  private scenarioRejection() {
    const r = this.lastResult;
    if (r === null || r.accepted) return nothing;
    const t = controlType(r.control);
    if (t === null || !SCENARIO_CONTROLS.has(t)) return nothing;
    if (!this.shouldShowRejection(t)) return nothing;
    return html`<span class="rejection scenario-rejection" role="alert" data-testid="scenario-rejection">
      ${t} rejected: <code>${r.reason_code}</code> ${r.message}
    </span>`;
  }

  /** Progress pill and Stop while RUNNING; a terminal chip until the next run (13.11, 13.12).
   *  The container is a polite live region so status changes are announced. */
  private scenarioState() {
    const s = this.scenarioStatus;
    if (s === null || s.status === "IDLE") return nothing;
    const off = !this.connected;
    const notLive = off ? html` <span class="not-live-tag">not live</span>` : nothing;
    if (s.status === "RUNNING") {
      return html`<span
        class="scenario-state"
        role="status"
        aria-live="polite"
        data-testid="scenario-state"
        ><span class="pill ${off ? "not-live" : ""}" data-testid="scenario-progress"
          >${progressText(s)}</span
        >${notLive}
        <button
          class="fail"
          data-testid="scenario-stop"
          aria-disabled=${off ? "true" : "false"}
          ?disabled=${off}
          @click=${() => this.sendControl({ type: "sim.cancel_scenario" })}
        >
          Stop
        </button></span
      >`;
    }
    if (!TERMINAL_STATUSES.has(s.status)) return nothing;
    return html`<span
      class="scenario-state"
      role="status"
      aria-live="polite"
      data-testid="scenario-state"
      ><span
        class="chip chip-${s.status} ${off ? "not-live" : ""}"
        data-testid="scenario-chip"
        data-status=${s.status}
        >${s.status}: ${s.title ?? s.scenario_id ?? ""}${s.status === "FAILED" && s.error
          ? html` <span class="scenario-error" data-testid="scenario-error">${s.error}</span>`
          : nothing}</span
      >${notLive}</span
    >`;
  }

  /** Start here card (37.1, 37.2, 37.4): names the first registered preset and offers one
   *  launch control. Shown while the server reports IDLE and this component has not observed a
   *  run. Empty catalogue renders nothing. */
  private startHereCard() {
    if (this.hasObservedRun) return nothing;
    if (this.scenarioStatus !== null && this.scenarioStatus.status !== "IDLE") return nothing;
    const first = this.demoScenarios[0];
    if (first === undefined) return nothing;
    const off = !this.connected;
    return html`<div class="start-here" role="group" aria-label="Start here" data-testid="start-here">
      <span class="start-here-title">Start here: ${first.title}</span>
      <span class="start-here-desc">${first.description}</span>
      <button
        class="ok"
        data-testid="start-here-launch"
        data-scenario-id=${first.id}
        aria-disabled=${off ? "true" : "false"}
        ?disabled=${off}
        @click=${() => this.sendControl({ type: "sim.run_scenario", scenario_id: first.id })}
      >
        Launch ${first.title}
      </button>
    </div>`;
  }

  /** Demo Scenarios area: launch controls from the server catalogue only (13.10). The first
   *  catalogue entry carries the Recommended badge (37.3). */
  private scenariosArea() {
    const off = !this.connected;
    return html`${this.startHereCard()}
      <div class="scenarios" role="group" aria-label="Demo scenarios" data-testid="demo-scenarios">
        <span class="group-label">Demo scenarios</span>
        ${this.demoScenarios.map(
          (sc, index) => html`<button
            class="scenario-launch"
            data-testid="scenario-launch"
            data-scenario-id=${sc.id}
            title=${sc.description}
            aria-disabled=${off ? "true" : "false"}
            ?disabled=${off}
            @click=${() => this.sendControl({ type: "sim.run_scenario", scenario_id: sc.id })}
          >
            <span class="scenario-title"
              >${sc.title}${index === 0
                ? html`<span class="badge-recommended" data-testid="scenario-recommended"
                    >Recommended</span
                  >`
                : nothing}</span
            >
            <span class="scenario-desc">${sc.description}</span>
          </button>`,
        )}
        ${this.scenarioState()} ${this.scenarioRejection()}
      </div>`;
  }

  /** Reconnect per killed simulated Unit (34.4). Shown only for Units the server marks
   *  `sim_killed`; the server still validates the Unit (34.3). */
  private reconnectGroup() {
    const off = !this.connected;
    const killed = Object.values(this.view?.units ?? {})
      .filter((u) => u.sim_killed === true)
      .sort((a, b) => a.unit_id.localeCompare(b.unit_id));
    if (killed.length === 0) return nothing;
    return html`<div
      class="group"
      role="group"
      aria-label="Reconnect Units"
      data-testid="reconnect-group"
    >
      <span class="group-label">Reconnect</span>
      ${killed.map(
        (u) => html`<button
          class="ok"
          data-testid="reconnect-${u.unit_id}"
          aria-disabled=${off ? "true" : "false"}
          ?disabled=${off}
          @click=${() => this.sendControl({ type: "sim.reconnect_unit", unit_id: u.unit_id })}
        >
          Reconnect ${u.alias}
        </button>`,
      )}
    </div>`;
  }

  /** Incident_Retry / Incident_Cancel for the selected Incident and Unit_Recover per FAULTED
   *  Unit, all taken from the server's `view.controls` (12.4, 24.10). */
  private operatorGroups() {
    const c = this.view?.controls;
    const off = !this.connected;
    const id = this.selectedIncident;
    const cancel = (c?.incident_cancel ?? []).find((x) => String(x.incident_id) === id);
    const retry = (c?.incident_retry ?? []).find((x) => String(x.incident_id) === id);
    const recovers = c?.unit_recover ?? [];
    return html`
      <div class="group" role="group" aria-label="Incident controls">
        <span class="group-label">Incident</span>
        ${this.incidentSelect}
        <button
          data-testid="judge-retry"
          ?disabled=${off || retry === undefined || !retry.enabled}
          @click=${() => retry && this.sendControl(toWireControl(retry))}
        >
          Retry
        </button>
        <input
          type="text"
          maxlength="200"
          placeholder="Cancel reason (required)"
          aria-label="Cancel reason"
          data-testid="judge-cancel-reason"
          ?disabled=${off || cancel === undefined}
          .value=${this.cancelReason}
          @input=${(e: Event) => (this.cancelReason = (e.target as HTMLInputElement).value)}
        />
        <button
          class="fail"
          data-testid="judge-cancel"
          ?disabled=${off || cancel === undefined || !cancel.enabled || !hasReason(this.cancelReason)}
          @click=${() =>
            cancel &&
            hasReason(this.cancelReason) &&
            this.sendControl(toWireControl(cancel, { reason: this.cancelReason }))}
        >
          Cancel incident
        </button>
      </div>
      ${recovers.length > 0
        ? html`<div class="group" role="group" aria-label="Recover Units">
            <span class="group-label">Recover</span>
            ${recovers.map(
              (r) => html`<button
                class="ok"
                data-testid="judge-recover-${String(r.unit_id)}"
                ?disabled=${off || !r.enabled}
                @click=${() => this.sendControl(toWireControl(r))}
              >
                ${r.label}
              </button>`,
            )}
          </div>`
        : nothing}
    `;
  }

  override render() {
    if (this.runMode !== "SIM") return nothing;
    const off = !this.connected;
    const edge = this.selectedEdge;
    const unit = this.selectedUnit;
    const edgeView = this.view?.edges[edge];
    const unitView = this.view?.units[unit];
    const edgeHasObstacle = edgeView?.obstacle === true;
    const edgeClearable = edgeHasObstacle || edgeView?.locked === true;
    const unitKilled = unitView?.sim_killed === true;
    const obstacleLabel = this.controlLabels["sim.place_obstacle"] ?? DEFAULT_OBSTACLE_LABEL;
    return html`
      <div class="bar" role="toolbar" aria-label="Judge control bar">
        <div class="group" role="group" aria-label="D2 alert">
          <span class="group-label">D2 alert</span>
          <button
            data-testid="alert-short"
            ?disabled=${off}
            @click=${() => this.sendControl({ type: "sim.trigger_alert", trigger: "SHORT" })}
          >
            Short press
          </button>
          <button
            data-testid="alert-long"
            ?disabled=${off}
            @click=${() => this.sendControl({ type: "sim.trigger_alert", trigger: "LONG" })}
          >
            Long press
          </button>
        </div>

        <div class="group" role="group" aria-label="Edge controls">
          <span class="group-label">Edge</span>
          ${this.edgeSelect}
          <button
            class="warn"
            data-testid="place-obstacle"
            ?disabled=${off || edge === "" || edgeHasObstacle}
            @click=${() => this.sendControl({ type: "sim.place_obstacle", edge_id: edge })}
          >
            ${obstacleLabel}
          </button>
          <button
            class="ok"
            data-testid="clear-obstacle"
            ?disabled=${off || edge === "" || !edgeClearable}
            @click=${() => this.sendControl({ type: "op.clear_obstacle", edge_id: edge })}
          >
            Clear obstacle
          </button>
        </div>

        <div class="group" role="group" aria-label="Unit controls">
          <span class="group-label">Unit</span>
          ${this.unitSelect}
          <button
            class="fail"
            data-testid="kill-unit"
            ?disabled=${off || unit === "" || unitKilled}
            @click=${() => this.sendControl({ type: "sim.kill_unit", unit_id: unit })}
          >
            Kill
          </button>
          <input
            type="number"
            min="0"
            max="100"
            step="1"
            data-testid="battery-input"
            aria-label="Battery level"
            ?disabled=${off}
            .value=${this.battery}
            @input=${(e: Event) => (this.battery = (e.target as HTMLInputElement).value)}
          />
          <button
            data-testid="set-battery"
            ?disabled=${off || unit === "" || unitKilled}
            @click=${() =>
              this.sendControl({
                type: "sim.set_battery",
                unit_id: unit,
                level: batteryValue(this.battery),
              })}
          >
            Set battery %
          </button>
        </div>

        <div class="group" role="group" aria-label="Simulation reset">
          <button
            class="fail"
            data-testid="reset"
            ?disabled=${off}
            @click=${() => this.sendControl({ type: "sim.reset" })}
          >
            Reset simulation
          </button>
        </div>
        ${this.reconnectGroup()}
        ${this.operatorGroups()}
        ${this.scenariosArea()}
        ${this.rejection()}
      </div>
    `;
  }
}

if (!customElements.get("by-judge-bar")) customElements.define("by-judge-bar", ByJudgeBar);

declare global {
  interface HTMLElementTagNameMap {
    "by-judge-bar": ByJudgeBar;
  }
}
