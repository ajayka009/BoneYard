// Recovery_Pending panel (Requirement 10.10, 10.11, 10.13, 10.17, 13.13). For each Unit with a
// Recovery_Pending it shows a badge with the blocking causes, the blocking Unit and its status,
// and the far Node, plus the `RECOVERY_TIMEOUT` marker once timed out. Units in
// AWAITING_RESTORE are shown too. For a timed-out record it renders the Operator options the
// server listed in `view.controls.recovery_options` (Unit_Halt for the blocker, Incident_Cancel,
// `unit.release` when HALT_LATCHED is a cause); Restore_Unit controls are left to the E-Stop bar
// so they are not duplicated. A Unit whose last `RECOVER` was answered with `CMD_REJECTED` shows
// a rejection marker.

import { LitElement, css, html, nothing } from "lit";
import { themeTokens } from "./theme.js";
import { SentTracker, hasReason, toWireControl } from "./operator-controls.js";
import { syncOptions } from "./by-judge-bar.js";
import type {
  ClientControl,
  ControlResultMessage,
  ControlView,
  DashboardView,
  UnitView,
} from "./protocol.js";

type SendFn = (control: ClientControl) => boolean;

export class ByRecoveryPending extends LitElement {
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
  /** Cancel reason typed per option key. */
  declare reasons: Record<string, string>;

  private readonly tracker = new SentTracker();
  // Node selects for Restore_Unit options, built with DOM calls (a `<select>` inside a Lit
  // template is dropped by happy-dom) and kept in sync in willUpdate().
  private readonly nodeSelects = new Map<string, HTMLSelectElement>();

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
        display: grid;
        gap: 0.3rem;
        background: var(--_panel);
        border: 1px solid var(--_warn);
        border-radius: 4px;
        padding: 0.35rem 0.5rem;
      }
      li.timed-out {
        border-color: var(--_fail);
      }
      .head {
        display: flex;
        flex-wrap: wrap;
        gap: 0.35rem 0.6rem;
        align-items: center;
      }
      .badge {
        font-weight: 700;
        color: var(--_warn);
      }
      .cause {
        font-size: 0.72rem;
        padding: 0.05rem 0.3rem;
        border-radius: 3px;
        border: 1px solid var(--_warn);
      }
      .marker,
      .rejected {
        font-size: 0.72rem;
        font-weight: 700;
        padding: 0.05rem 0.3rem;
        border-radius: 3px;
        background: var(--_fail);
        color: #fff;
      }
      .options {
        display: flex;
        flex-wrap: wrap;
        gap: 0.3rem 0.6rem;
        align-items: center;
      }
      .option {
        display: flex;
        gap: 0.3rem;
        align-items: center;
      }
      button,
      input,
      select {
        font: inherit;
        font-size: 0.85rem;
        color: var(--_fg);
        background: var(--_bg);
        border: 1px solid var(--_edge);
        border-radius: 4px;
        padding: 0.15rem 0.45rem;
      }
      button[disabled],
      input[disabled],
      select[disabled] {
        opacity: 0.5;
        cursor: not-allowed;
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

  private get nodeIds(): string[] {
    return (this.view?.nodes ?? []).map((n) => n.id).sort();
  }

  /** Units shown by this panel: those with a Recovery_Pending, a `RECOVER` rejection, or an
   *  AWAITING_RESTORE status. Restore controls live in the E-Stop bar (both Run_Modes), so the
   *  timed-out options here omit `op.restore_unit` to avoid duplicate buttons. */
  private get shownUnits(): UnitView[] {
    return Object.values(this.view?.units ?? {})
      .filter(
        (u) =>
          u.recovery_pending !== undefined ||
          u.last_recover_rejection !== undefined ||
          u.status === "AWAITING_RESTORE",
      )
      .sort((a, b) => a.unit_id.localeCompare(b.unit_id));
  }

  private nodeSelect(key: string): HTMLSelectElement {
    let s = this.nodeSelects.get(key);
    if (s === undefined) {
      s = document.createElement("select");
      s.dataset.testid = `restore-node-${key}`;
      s.setAttribute("aria-label", "Confirmed Node");
      s.addEventListener("change", () => this.requestUpdate());
      this.nodeSelects.set(key, s);
    }
    return s;
  }

  override willUpdate(): void {
    const nodes = this.nodeIds.map((id) => ({ value: id, label: id }));
    const live = new Set<string>();
    for (const u of this.shownUnits) {
      (this.view?.controls?.recovery_options?.[u.unit_id] ?? []).forEach((opt, i) => {
        if (opt.requires_node !== true) return;
        const key = `${u.unit_id}-${i}`;
        live.add(key);
        const s = this.nodeSelect(key);
        const current = this.nodeIds.includes(s.value) ? s.value : (this.nodeIds[0] ?? "");
        syncOptions(s, nodes, current);
        s.disabled = !this.connected || !opt.enabled;
      });
    }
    for (const key of [...this.nodeSelects.keys()]) if (!live.has(key)) this.nodeSelects.delete(key);
  }

  private fire(control: ClientControl): void {
    if (!this.connected || this.send === null) return;
    this.tracker.record(control);
    this.send(control);
  }

  private option(opt: ControlView, key: string) {
    const off = !this.connected || !opt.enabled;
    if (opt.requires_node === true) {
      const s = this.nodeSelect(key);
      return html`<span class="option">
        ${s}
        <button
          data-testid="option-${key}"
          ?disabled=${off || s.value === ""}
          @click=${() => this.fire(toWireControl(opt, { node: s.value }))}
        >
          ${opt.label}
        </button>
      </span>`;
    }
    if (opt.requires_reason === true) {
      const reason = this.reasons[key] ?? "";
      return html`<span class="option">
        <input
          type="text"
          maxlength="200"
          placeholder="Reason (required)"
          aria-label="Cancel reason"
          data-testid="option-reason-${key}"
          ?disabled=${!this.connected}
          .value=${reason}
          @input=${(e: Event) =>
            (this.reasons = { ...this.reasons, [key]: (e.target as HTMLInputElement).value })}
        />
        <button
          data-testid="option-${key}"
          ?disabled=${off || !hasReason(reason)}
          @click=${() => hasReason(reason) && this.fire(toWireControl(opt, { reason }))}
        >
          ${opt.label}
        </button>
      </span>`;
    }
    return html`<button
      data-testid="option-${key}"
      ?disabled=${off}
      @click=${() => this.fire(toWireControl(opt))}
    >
      ${opt.label}
    </button>`;
  }

  private item(u: UnitView) {
    const rp = u.recovery_pending;
    const options = rp?.timed_out
      ? (this.view?.controls?.recovery_options?.[u.unit_id] ?? []).filter(
          (o) => o.type !== "op.restore_unit",
        )
      : [];
    return html`<li class=${rp?.timed_out ? "timed-out" : ""} data-testid="recovery-${u.unit_id}">
      <div class="head">
        <span class="badge">${u.alias}</span>
        ${rp
          ? html`<span>Recovery pending → ${rp.far_node}</span>
              ${rp.causes.map(
                (c) => html`<span class="cause" data-testid="cause-${u.unit_id}-${c}">${c}</span>`,
              )}
              ${rp.blocking_unit
                ? html`<span data-testid="blocker-${u.unit_id}"
                    >blocked by ${rp.blocking_alias ?? rp.blocking_unit}${rp.blocking_status
                      ? ` (${rp.blocking_status})`
                      : ""}</span
                  >`
                : nothing}
              ${rp.timed_out
                ? html`<span class="marker" data-testid="timeout-${u.unit_id}"
                    >${rp.marker ?? "RECOVERY_TIMEOUT"}</span
                  >`
                : nothing}`
          : nothing}
        ${u.last_recover_rejection
          ? html`<span class="rejected" data-testid="recover-rejected-${u.unit_id}"
              >RECOVER rejected (${u.last_recover_rejection})</span
            >`
          : nothing}
      </div>
      ${options.length > 0
        ? html`<div class="options" data-testid="options-${u.unit_id}">
            ${options.map((o, i) => this.option(o, `${u.unit_id}-${i}`))}
          </div>`
        : nothing}
    </li>`;
  }

  private rejection() {
    const r = this.tracker.rejectionFor(this.lastResult);
    if (r === null) return nothing;
    return html`<div class="rejection" role="alert" data-testid="recovery-rejection">
      ${(r.control as { type?: string })?.type ?? "control"} rejected: <code>${r.reason_code}</code>
      ${r.message}
    </div>`;
  }

  override render() {
    const units = this.shownUnits;
    if (units.length === 0) return nothing;
    return html`<ul aria-label="Recovery pending">
        ${units.map((u) => this.item(u))}
      </ul>
      ${this.rejection()}`;
  }
}

if (!customElements.get("by-recovery-pending"))
  customElements.define("by-recovery-pending", ByRecoveryPending);

declare global {
  interface HTMLElementTagNameMap {
    "by-recovery-pending": ByRecoveryPending;
  }
}
