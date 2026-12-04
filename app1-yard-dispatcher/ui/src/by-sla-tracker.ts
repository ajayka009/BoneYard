// Yard Control Tower SLA tracker (Requirements 14.5, 15.7). One row per undelivered Manifest:
// id, class, Custody_Unit (or none), and elapsed time against the 120 s target. Below it, the
// custody handoff log (14.5). Every value comes from the server view model.

import { LitElement, css, html, nothing } from "lit";
import type { HandoffRow, SlaRow, YardView } from "./types.js";

export class BySlaTracker extends LitElement {
  static override properties = {
    view: { attribute: false },
    live: { type: Boolean },
    connected: { type: Boolean },
  };

  declare view: Partial<YardView> | null | undefined;
  declare live: boolean;
  declare connected: boolean;

  constructor() {
    super();
    this.view = null;
    this.live = false;
    this.connected = false;
  }

  static override styles = css`
    :host {
      display: block;
      color: var(--by-fg, #e4ebf3);
      font-family: var(--by-font, system-ui, sans-serif);
    }
    .panel {
      background: var(--by-panel, #131c26);
      border-radius: 6px;
      padding: 0.6rem 0.75rem;
    }
    h3 {
      margin: 0 0 0.4rem;
      font-size: 0.85rem;
      letter-spacing: 0.05em;
      text-transform: uppercase;
      color: var(--by-muted, #8795a6);
    }
    .table-wrap {
      overflow-x: auto;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.85rem;
    }
    th,
    td {
      text-align: left;
      padding: 0.25rem 0.35rem;
      border-bottom: 1px solid var(--by-edge, #2a3645);
    }
    th {
      color: var(--by-muted, #8795a6);
      font-weight: 600;
    }
    .over {
      color: var(--by-fail, #ef4444);
      font-weight: 700;
    }
    .none,
    .muted {
      color: var(--by-muted, #8795a6);
    }
    .cls-HEAVY {
      color: var(--by-warn, #f59e0b);
      font-weight: 700;
    }
    .cause {
      font-size: 0.75rem;
      padding: 0 0.3rem;
      border-radius: 4px;
      border: 1px solid var(--by-edge, #2a3645);
    }
    ul {
      list-style: none;
      margin: 0;
      padding: 0;
      display: grid;
      gap: 0.25rem;
      font-size: 0.85rem;
    }
    .not-live {
      opacity: 0.55;
    }
    .tag {
      color: var(--by-warn, #f59e0b);
      font-size: 0.72rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
    }
  `;

  private renderRow(r: SlaRow) {
    return html`<tr data-manifest=${r.manifest_id}>
      <td>${r.manifest_id}</td>
      <td class="cls-${r.cls}">${r.cls}</td>
      <td class=${r.custody_unit ? "" : "none"}>${r.custody_label}</td>
      <td class=${r.over_target ? "over" : ""}>${r.elapsed} / ${r.target}</td>
    </tr>`;
  }

  private renderHandoff(h: HandoffRow) {
    return html`<li data-handoff=${h.manifest_id}>
      ${h.manifest_id}: ${h.from_label} → ${h.to_label}
      <span class="cause">${h.cause}</span>
    </li>`;
  }

  override render() {
    const v = this.view ?? {};
    const rows = v.sla_rows ?? [];
    const handoffs = v.handoffs ?? [];
    return html`<div class="panel ${this.live ? "" : "not-live"}">
      ${!this.connected ? html`<div class="tag">disconnected</div>` : nothing}
      ${this.connected && !this.live ? html`<div class="tag">not live</div>` : nothing}
      <h3>SLA tracker</h3>
      ${rows.length === 0
        ? html`<p class="muted">No undelivered Manifests</p>`
        : html`<div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">Manifest</th>
                  <th scope="col">Class</th>
                  <th scope="col">Custody</th>
                  <th scope="col">Elapsed / SLA</th>
                </tr>
              </thead>
              <tbody>
                ${rows.map((r) => this.renderRow(r))}
              </tbody>
            </table>
          </div>`}
      <h3>Custody handoffs</h3>
      ${handoffs.length === 0
        ? html`<p class="muted">No handoffs</p>`
        : html`<ul>
            ${handoffs.map((h) => this.renderHandoff(h))}
          </ul>`}
    </div>`;
  }
}

if (!customElements.get("by-sla-tracker")) {
  customElements.define("by-sla-tracker", BySlaTracker);
}

declare global {
  interface HTMLElementTagNameMap {
    "by-sla-tracker": BySlaTracker;
  }
}
