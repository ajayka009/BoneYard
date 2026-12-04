// Yard Control Tower block-state layer (Requirements 15.2, 15.3, 15.6). Each Grid Edge is a tile
// colored by its server-computed block state: locked red over reserved cyan over free emerald.
// Below the tiles, each Unit's Reserved_Edges. Every value comes from the server view model.

import { LitElement, css, html, nothing } from "lit";
import type { BlockState, ReservedRow, YardView } from "./types.js";

export class ByBlockState extends LitElement {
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
    .legend {
      display: flex;
      gap: 0.75rem;
      font-size: 0.75rem;
      color: var(--by-muted, #8795a6);
      margin-bottom: 0.5rem;
    }
    .swatch {
      display: inline-block;
      width: 0.7rem;
      height: 0.7rem;
      border-radius: 2px;
      margin-right: 0.25rem;
      vertical-align: middle;
    }
    .tiles {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(4.6rem, 1fr));
      gap: 0.3rem;
    }
    .tile {
      border-radius: 4px;
      padding: 0.25rem 0.3rem;
      font-size: 0.72rem;
      font-weight: 700;
      color: #0b1117;
      text-align: center;
      white-space: nowrap;
    }
    .tile.red {
      background: var(--yard-block-locked, #ef4444);
      color: #fff;
    }
    .tile.cyan {
      background: var(--yard-block-reserved, #22d3ee);
    }
    .tile.emerald {
      background: var(--yard-block-free, #10b981);
    }
    .reserved {
      margin-top: 0.6rem;
      display: grid;
      gap: 0.2rem;
      font-size: 0.85rem;
    }
    .muted {
      color: var(--by-muted, #8795a6);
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

  private renderTile(edge: string, b: BlockState) {
    const title = `${edge}: ${b.color}${b.locked ? " (locked)" : ""}${b.reserved ? " (reserved)" : ""}`;
    return html`<div
      class="tile ${b.color}"
      data-edge=${edge}
      title=${title}
      role="img"
      aria-label=${title}
    >
      ${edge}
    </div>`;
  }

  private renderReserved(unit: string, r: ReservedRow) {
    return html`<div data-reserved=${unit}>
      <strong>${r.alias}</strong>
      ${r.edges.length === 0
        ? html`<span class="muted">none reserved</span>`
        : html`<span>${r.edges.join(", ")}</span>`}
    </div>`;
  }

  override render() {
    const v = this.view ?? {};
    const blocks = Object.entries(v.blocks ?? {});
    const reserved = Object.entries(v.reserved ?? {});
    return html`<div class="panel ${this.live ? "" : "not-live"}">
      ${!this.connected ? html`<div class="tag">disconnected</div>` : nothing}
      ${this.connected && !this.live ? html`<div class="tag">not live</div>` : nothing}
      <h3>Block state</h3>
      <div class="legend">
        <span><span class="swatch" style="background: var(--yard-block-free, #10b981)"></span>free</span>
        <span><span class="swatch" style="background: var(--yard-block-reserved, #22d3ee)"></span>reserved</span>
        <span><span class="swatch" style="background: var(--yard-block-locked, #ef4444)"></span>locked</span>
      </div>
      ${blocks.length === 0
        ? html`<p class="muted">No block data</p>`
        : html`<div class="tiles">
            ${blocks.map(([edge, b]) => this.renderTile(edge, b))}
          </div>`}
      <div class="reserved">
        ${reserved.map(([unit, r]) => this.renderReserved(unit, r))}
      </div>
    </div>`;
  }
}

if (!customElements.get("by-block-state")) {
  customElements.define("by-block-state", ByBlockState);
}

declare global {
  interface HTMLElementTagNameMap {
    "by-block-state": ByBlockState;
  }
}
