// Trace pane (13.3): streaming Foreman trace in emission order. Tool_Call entries show the
// tool name and arguments; Validation_Result entries show the approved flag, reason code, and
// message. `halt`, `recovery_pending`, and `recover_rejected` entries name their Unit and
// details (25.8, 10.10, 10.13); other kinds show their data as sent.

import { LitElement, css, html, nothing } from "lit";
import { themeTokens } from "./theme.js";
import type { JsonValue, TraceEntry } from "./protocol.js";

function text(v: JsonValue | undefined): string {
  if (v === undefined || v === null) return "";
  return typeof v === "string" ? v : JSON.stringify(v);
}

export class ByTracePane extends LitElement {
  static override properties = {
    entries: { attribute: false },
    live: { type: Boolean },
  };

  declare entries: TraceEntry[];
  declare live: boolean;

  /** True while the viewport is at (or near) the newest entry. */
  private stickToBottom = true;
  private static readonly NEAR_BOTTOM_PX = 24;

  private readonly onScroll = (): void => {
    const remaining = this.scrollHeight - this.scrollTop - this.clientHeight;
    this.stickToBottom = remaining <= ByTracePane.NEAR_BOTTOM_PX;
  };

  constructor() {
    super();
    this.entries = [];
    this.live = false;
  }

  override connectedCallback(): void {
    super.connectedCallback();
    this.addEventListener("scroll", this.onScroll, { passive: true });
  }

  override disconnectedCallback(): void {
    this.removeEventListener("scroll", this.onScroll);
    super.disconnectedCallback();
  }

  override updated(): void {
    // Follow new entries only while the user stays at the bottom; scrolling up pauses it.
    if (this.stickToBottom) this.scrollTop = this.scrollHeight;
  }

  static override styles = [
    themeTokens,
    css`
      :host {
        display: block;
        overflow-y: auto;
        font-size: 0.85rem;
      }
      ol {
        list-style: none;
        margin: 0;
        padding: 0;
        display: grid;
        gap: 0.3rem;
      }
      li {
        background: var(--_panel);
        border-left: 3px solid var(--_edge);
        border-radius: 4px;
        padding: 0.3rem 0.5rem;
        white-space: pre-wrap;
        word-break: break-word;
      }
      li.tool_call {
        border-left-color: var(--_accent);
      }
      li.validation_result.approved {
        border-left-color: var(--_ok);
      }
      li.validation_result.rejected,
      li.halt,
      li.recover_rejected {
        border-left-color: var(--_fail);
      }
      li.recovery_pending {
        border-left-color: var(--_warn);
      }
      .kind {
        color: var(--_muted);
        font-size: 0.72rem;
        text-transform: uppercase;
        margin-right: 0.4rem;
      }
      code {
        font-family: var(--by-mono, ui-monospace, monospace);
      }
      .muted {
        color: var(--_muted);
      }
    `,
  ];

  private renderBody(e: TraceEntry) {
    const d = e.data;
    switch (e.kind) {
      case "model_text":
        return html`${text(d.text ?? d.content ?? d)}`;
      case "tool_call":
        return html`<code>${text(d.tool)}(${text(d.args ?? {})})</code>`;
      case "validation_result":
        return html`<strong>${d.approved ? "APPROVED" : "REJECTED"}</strong>
          <code>${text(d.reason_code)}</code> ${text(d.message)}`;
      case "halt":
        // HALT published (25.8): Unit, Operator session, command id.
        return html`<strong>HALT</strong> ${text(d.unit_id)}
          <span class="muted">session</span> ${text(d.session) || "—"}
          <span class="muted">cmd</span> <code>${text(d.command_id)}</code>`;
      case "recovery_pending": {
        // Recovery_Pending created, changed, timed out, or removed (10.10, 10.11).
        const causes = Array.isArray(d.causes) ? d.causes.map((c) => text(c)).join(", ") : "";
        return html`<strong>Recovery ${text(d.change)}</strong> ${text(d.unit_id)} → ${text(d.far_node)}
          ${causes ? html`<span class="muted">causes</span> ${causes}` : nothing}
          ${d.blocking_unit
            ? html`<span class="muted">blocked by</span> ${text(d.blocking_unit)}${d.blocking_status
                  ? ` (${text(d.blocking_status)})`
                  : ""}`
            : nothing}`;
      }
      case "recover_rejected":
        // CMD_REJECTED for a RECOVER (10.13).
        return html`<strong>RECOVER rejected</strong> ${text(d.unit_id)}
          <span class="muted">cmd</span> <code>${text(d.command_id)}</code>`;
      default:
        return html`<code>${text(d)}</code>`;
    }
  }

  override render() {
    return html`<div class=${this.live ? "" : "not-live"}>
      ${this.live ? nothing : html`<span class="not-live-tag">not live</span>`}
      ${this.entries.length === 0
        ? html`<p class="muted">No trace entries yet.</p>`
        : html`<ol role="log" aria-live="polite" aria-label="Foreman trace">
            ${this.entries.map((e) => {
              const verdict =
                e.kind === "validation_result" ? (e.data.approved ? "approved" : "rejected") : "";
              return html`<li class="${e.kind} ${verdict}" data-seq=${e.seq}>
                <span class="kind">${e.kind}${e.incident_id ? ` · ${e.incident_id}` : ""}</span
                >${this.renderBody(e)}
              </li>`;
            })}
          </ol>`}
    </div>`;
  }
}

if (!customElements.get("by-trace-pane")) customElements.define("by-trace-pane", ByTracePane);

declare global {
  interface HTMLElementTagNameMap {
    "by-trace-pane": ByTracePane;
  }
}
