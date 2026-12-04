// Incident controls (Requirement 24.10, 4.12, 13.13). One row per Open_Incident, in both
// Run_Modes: the Incident status with its Agent_Timeout_Cause beside it, an Incident_Cancel
// control that requires a reason entry, and Incident_Retry for `NEEDS_OPERATOR` /
// `AGENT_TIMEOUT` Incidents. The rows and controls come from the server's `view.controls`
// (`incident_cancel`, `incident_retry`); the server validates every argument (24.2, 24.7).

import { LitElement, css, html, nothing } from "lit";
import { themeTokens } from "./theme.js";
import { SentTracker, hasReason, toWireControl } from "./operator-controls.js";
import type {
  ClientControl,
  ControlResultMessage,
  ControlView,
  DashboardView,
  IncidentView,
} from "./protocol.js";

type SendFn = (control: ClientControl) => boolean;

export class ByIncidentControls extends LitElement {
  static override properties = {
    view: { attribute: false },
    connected: { type: Boolean },
    send: { attribute: false },
    lastResult: { attribute: false },
    reasons: { state: true },
  };

  declare view: DashboardView | null;
  declare connected: boolean;
  declare send: SendFn | null;
  declare lastResult: ControlResultMessage | null;
  /** Reason text typed per Incident ID. */
  declare reasons: Record<string, string>;

  private readonly tracker = new SentTracker();

  constructor() {
    super();
    this.view = null;
    this.connected = false;
    this.send = null;
    this.lastResult = null;
    this.reasons = {};
  }

  static override styles = [
    themeTokens,
    css`
      :host {
        display: block;
        font-size: 0.85rem;
      }
      ul {
        list-style: none;
        margin: 0;
        padding: 0;
        display: grid;
        gap: 0.35rem;
      }
      li {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.35rem 0.6rem;
        background: var(--_panel);
        border: 1px solid var(--_edge);
        border-radius: 4px;
        padding: 0.3rem 0.5rem;
      }
      .id {
        font-weight: 700;
      }
      .status {
        padding: 0.05rem 0.35rem;
        border-radius: 3px;
        border: 1px solid var(--_muted);
      }
      .status.stuck {
        border-color: var(--_fail);
        color: var(--_fail);
      }
      .cause {
        color: var(--_warn);
      }
      button,
      input {
        font: inherit;
        font-size: 0.85rem;
        color: var(--_fg);
        background: var(--_bg);
        border: 1px solid var(--_edge);
        border-radius: 4px;
        padding: 0.15rem 0.45rem;
      }
      input {
        width: 14rem;
        max-width: 100%;
        min-width: 0;
      }
      button[disabled],
      input[disabled] {
        opacity: 0.5;
        cursor: not-allowed;
      }
      button.retry {
        border-color: var(--_accent);
      }
      button.cancel {
        border-color: var(--_fail);
      }
      .muted {
        color: var(--_muted);
      }
      .rejection {
        margin-top: 0.35rem;
        color: var(--_fail);
      }
      .rejection code {
        font-weight: 700;
      }
    `,
  ];

  private fire(control: ClientControl): void {
    if (!this.connected || this.send === null) return;
    this.tracker.record(control);
    this.send(control);
  }

  private setReason(incidentId: string, value: string): void {
    this.reasons = { ...this.reasons, [incidentId]: value };
  }

  private cancel(control: ControlView, incidentId: string): void {
    const reason = this.reasons[incidentId] ?? "";
    if (!hasReason(reason)) return;
    this.fire(toWireControl(control, { reason }));
  }

  private row(cancel: ControlView, retry: ControlView | undefined, incident: IncidentView | undefined) {
    const id = String(cancel.incident_id);
    const off = !this.connected;
    const reason = this.reasons[id] ?? "";
    const status = incident?.status ?? "";
    const stuck = status === "NEEDS_OPERATOR" || status === "AGENT_TIMEOUT";
    return html`<li data-testid="incident-${id}">
      <span class="id">${id}</span>
      ${status
        ? html`<span class="status ${stuck ? "stuck" : ""}" data-testid="incident-status-${id}"
            >${status}</span
          >`
        : nothing}
      ${incident?.timeout_cause
        ? html`<span class="cause" data-testid="timeout-cause-${id}">${incident.timeout_cause}</span>`
        : nothing}
      ${retry
        ? html`<button
            class="retry"
            data-testid="retry-${id}"
            ?disabled=${off || !retry.enabled}
            @click=${() => this.fire(toWireControl(retry))}
          >
            ${retry.label}
          </button>`
        : nothing}
      <input
        type="text"
        maxlength="200"
        placeholder="Reason for cancelling (required)"
        aria-label="Cancel reason for ${id}"
        data-testid="cancel-reason-${id}"
        ?disabled=${off}
        .value=${reason}
        @input=${(e: Event) => this.setReason(id, (e.target as HTMLInputElement).value)}
      />
      <button
        class="cancel"
        data-testid="cancel-${id}"
        ?disabled=${off || !cancel.enabled || !hasReason(reason)}
        @click=${() => this.cancel(cancel, id)}
      >
        ${cancel.label}
      </button>
    </li>`;
  }

  private rejection() {
    const r = this.tracker.rejectionFor(this.lastResult);
    if (r === null) return nothing;
    return html`<div class="rejection" role="alert" data-testid="incident-rejection">
      ${(r.control as { type?: string })?.type ?? "control"} rejected: <code>${r.reason_code}</code>
      ${r.message}
    </div>`;
  }

  override render() {
    const c = this.view?.controls;
    const cancels = c?.incident_cancel ?? [];
    const retries = new Map((c?.incident_retry ?? []).map((r) => [String(r.incident_id), r]));
    const incidents = this.view?.incidents ?? {};
    return html`
      ${cancels.length === 0
        ? html`<p class="muted">No open incidents.</p>`
        : html`<ul aria-label="Open incidents">
            ${cancels.map((cv) =>
              this.row(cv, retries.get(String(cv.incident_id)), incidents[String(cv.incident_id)]),
            )}
          </ul>`}
      ${this.rejection()}
    `;
  }
}

if (!customElements.get("by-incident-controls"))
  customElements.define("by-incident-controls", ByIncidentControls);

declare global {
  interface HTMLElementTagNameMap {
    "by-incident-controls": ByIncidentControls;
  }
}
