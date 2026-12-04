// E-Stop bar (Requirement 25.6, 25.15, 25.16, 13.13). Rendered in the fixed Dashboard header on
// every view in both Run_Modes:
//   - E-STOP (`fleet.halt_all`) and one halt control per Unit (`unit.halt`), disabled only
//     while disconnected (25.6);
//   - Unit_Recover (`unit.recover`) for each FAULTED Unit (25.6);
//   - Unit_Restore (`op.restore_unit`) for each AWAITING_RESTORE Unit, in both Run_Modes;
//   - a "HALT LATCHED" badge and Release (`unit.release`) for each latched Unit (25.15);
//   - "Release all" (`fleet.release_all`) while the server lists it (25.16).
// Every control comes from the server's `view.controls`; the E-STOP button is shown even before
// the first snapshot arrives, so an Operator can always find it.

import { LitElement, css, html, nothing } from "lit";
import { themeTokens } from "./theme.js";
import { SentTracker, toWireControl } from "./operator-controls.js";
import type {
  ClientControl,
  ControlResultMessage,
  ControlView,
  DashboardView,
} from "./protocol.js";

type SendFn = (control: ClientControl) => boolean;

const FALLBACK_ESTOP: ControlView = { type: "fleet.halt_all", label: "E-STOP", enabled: true };

export class ByEstopBar extends LitElement {
  static override properties = {
    view: { attribute: false },
    connected: { type: Boolean },
    send: { attribute: false },
    lastResult: { attribute: false },
  };

  declare view: DashboardView | null;
  declare connected: boolean;
  declare send: SendFn | null;
  declare lastResult: ControlResultMessage | null;

  private readonly tracker = new SentTracker();

  constructor() {
    super();
    this.view = null;
    this.connected = false;
    this.send = null;
    this.lastResult = null;
  }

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
        gap: 0.4rem 0.9rem;
        padding: 0.4rem 0.75rem;
        background: var(--_panel);
        border-bottom: 1px solid var(--_edge);
      }
      .group {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.3rem;
      }
      button {
        font: inherit;
        font-size: 0.85rem;
        color: var(--_fg);
        background: var(--_bg);
        border: 1px solid var(--_edge);
        border-radius: 4px;
        padding: 0.15rem 0.5rem;
      }
      button[disabled] {
        opacity: 0.5;
        cursor: not-allowed;
      }
      button.estop {
        background: var(--_fail);
        border-color: var(--_fail);
        color: #fff;
        font-weight: 800;
        letter-spacing: 0.06em;
        padding: 0.3rem 0.9rem;
      }
      button.halt {
        border-color: var(--_fail);
      }
      button.release {
        border-color: var(--_warn);
      }
      button.recover {
        border-color: var(--_ok);
      }
      .latched {
        background: var(--_fail);
        color: #fff;
        font-size: 0.72rem;
        font-weight: 700;
        border-radius: 3px;
        padding: 0.1rem 0.35rem;
        letter-spacing: 0.04em;
      }
      .rejection {
        flex-basis: 100%;
        color: var(--_fail);
        font-size: 0.85rem;
      }
      .rejection code {
        font-weight: 700;
      }
    `,
  ];

  private fire(control: ControlView): void {
    if (!this.connected || this.send === null) return;
    const wire = toWireControl(control);
    this.tracker.record(wire);
    this.send(wire);
  }

  private button(control: ControlView, cls: string, testId: string, alwaysEnabled = false) {
    // E-STOP and per-Unit halt are disabled only while disconnected (25.6).
    const off = !this.connected || (!alwaysEnabled && !control.enabled);
    return html`<button
      class=${cls}
      data-testid=${testId}
      ?disabled=${off}
      aria-disabled=${off ? "true" : "false"}
      @click=${() => this.fire(control)}
    >
      ${control.label}
    </button>`;
  }

  private rejection() {
    const r = this.tracker.rejectionFor(this.lastResult);
    if (r === null) return nothing;
    return html`<div class="rejection" role="alert" data-testid="estop-rejection">
      ${(r.control as { type?: string })?.type ?? "control"} rejected: <code>${r.reason_code}</code>
      ${r.message}
    </div>`;
  }

  override render() {
    const c = this.view?.controls;
    const estop = c?.estop ?? FALLBACK_ESTOP;
    const latchedUnits = Object.values(this.view?.units ?? {})
      .filter((u) => u.halt_latched)
      .sort((a, b) => a.unit_id.localeCompare(b.unit_id));
    return html`
      <div class="bar" role="toolbar" aria-label="Emergency stop">
        <div class="group">${this.button(estop, "estop", "estop", true)}</div>
        <div class="group">
          ${(c?.unit_halt ?? []).map((h) =>
            this.button(h, "halt", `halt-${String(h.unit_id)}`, true),
          )}
        </div>
        ${(c?.unit_recover ?? []).length > 0
          ? html`<div class="group" role="group" aria-label="Recover Units">
              ${c!.unit_recover.map((r) => this.button(r, "recover", `recover-${String(r.unit_id)}`))}
            </div>`
          : nothing}
        ${(c?.unit_restore ?? []).length > 0
          ? html`<div class="group" role="group" aria-label="Restore Units">
              ${c!.unit_restore.map((r) =>
                this.button(r, "recover", `restore-${String(r.unit_id)}`),
              )}
            </div>`
          : nothing}
        ${latchedUnits.length > 0
          ? html`<div class="group">
              ${latchedUnits.map(
                (u) => html`<span class="latched" data-testid="latched-${u.unit_id}"
                  >${u.alias}: HALT LATCHED</span
                >`,
              )}
            </div>`
          : nothing}
        ${(c?.unit_release ?? []).length > 0 || c?.release_all
          ? html`<div class="group">
              ${(c?.unit_release ?? []).map((r) =>
                this.button(r, "release", `release-${String(r.unit_id)}`),
              )}
              ${c?.release_all ? this.button(c.release_all, "release", "release-all") : nothing}
            </div>`
          : nothing}
        ${this.rejection()}
      </div>
    `;
  }
}

if (!customElements.get("by-estop-bar")) customElements.define("by-estop-bar", ByEstopBar);

declare global {
  interface HTMLElementTagNameMap {
    "by-estop-bar": ByEstopBar;
  }
}
