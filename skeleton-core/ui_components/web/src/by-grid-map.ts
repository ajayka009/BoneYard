// Map pane (13.1): the 16 Nodes and 24 Edges, each Unit at its Node or Edge with alias,
// Unit_Status, Stale indicator, battery, Flight_Level (when present), badges and
// Recovery_Pending, Locked_Edges in red, and every Open_Incident with its status (and
// Agent_Timeout_Cause). Everything shown comes from the server view model.

import { LitElement, css, html, nothing, svg } from "lit";
import { themeTokens } from "./theme.js";
import type { DashboardView, EdgeView, NodeView, UnitView } from "./protocol.js";

const CELL = 110;
const PAD = 60;
const SIZE = PAD * 2 + CELL * 3;

interface Point {
  x: number;
  y: number;
}

function nodePoint(n: NodeView): Point {
  // y grows North, SVG y grows down.
  return { x: PAD + n.x * CELL, y: PAD + (3 - n.y) * CELL };
}

export class ByGridMap extends LitElement {
  static override properties = {
    view: { attribute: false },
    live: { type: Boolean },
  };

  declare view: DashboardView | null;
  declare live: boolean;

  constructor() {
    super();
    this.view = null;
    this.live = false;
  }

  static override styles = [
    themeTokens,
    css`
      :host {
        display: block;
      }
      svg {
        width: 100%;
        max-width: 560px;
        height: auto;
        display: block;
      }
      .edge {
        stroke: var(--_edge);
        stroke-width: 6;
        stroke-linecap: round;
      }
      .edge.locked {
        stroke: var(--_fail);
        stroke-width: 9;
      }
      .edge.obstacle:not(.locked) {
        stroke: var(--_warn);
        stroke-width: 9;
        stroke-dasharray: 10 6;
      }
      .node {
        fill: var(--_panel);
        stroke: var(--_muted);
        stroke-width: 2;
      }
      .node.base {
        stroke: var(--_accent);
      }
      .node.sector {
        stroke: var(--_warn);
        stroke-width: 3;
      }
      .node-label {
        fill: var(--_muted);
        font-size: 13px;
        text-anchor: middle;
      }
      .unit {
        fill: var(--_accent);
        stroke: var(--_bg);
        stroke-width: 2;
      }
      .unit.FAULTED,
      .unit.OFFLINE {
        fill: var(--_fail);
      }
      .unit.AWAITING_RESTORE,
      .unit.stale {
        fill: var(--_warn);
      }
      .unit-label {
        fill: var(--_fg);
        font-size: 12px;
        font-weight: 600;
        text-anchor: middle;
      }
      .units,
      .incidents {
        list-style: none;
        margin: 0.5rem 0;
        padding: 0;
        display: grid;
        gap: 0.35rem;
      }
      .card {
        background: var(--_panel);
        border-radius: 6px;
        padding: 0.4rem 0.6rem;
        font-size: 0.85rem;
      }
      .badge {
        display: inline-block;
        margin-left: 0.4rem;
        padding: 0 0.35rem;
        border-radius: 4px;
        font-size: 0.72rem;
        font-weight: 700;
        background: var(--_fail);
        color: #fff;
      }
      .badge.stale {
        background: var(--_warn);
        color: var(--_bg);
      }
      .muted {
        color: var(--_muted);
      }
      h3 {
        margin: 0.75rem 0 0.25rem;
        font-size: 0.9rem;
        color: var(--_muted);
      }
    `,
  ];

  private unitPoint(u: UnitView, nodes: Map<string, NodeView>, edges: Record<string, EdgeView>): Point | null {
    if (u.edge) {
      const e = edges[u.edge];
      const a = e && nodes.get(e.a);
      const b = e && nodes.get(e.b);
      if (a && b) {
        const pa = nodePoint(a);
        const pb = nodePoint(b);
        return { x: (pa.x + pb.x) / 2, y: (pa.y + pb.y) / 2 };
      }
    }
    const n = nodes.get(u.node);
    return n ? nodePoint(n) : null;
  }

  private renderSvg(v: DashboardView) {
    const nodes = new Map(v.nodes.map((n) => [n.id, n]));
    const units = Object.values(v.units);
    const placed = new Map<string, number>(); // offset Units that share a spot
    return html`<svg
      viewBox="0 0 ${SIZE} ${SIZE}"
      role="img"
      aria-label=${this.svgLabel(v)}
    >
      ${Object.entries(v.edges).map(([id, e]) => {
        const a = nodes.get(e.a);
        const b = nodes.get(e.b);
        if (!a || !b) return nothing;
        const pa = nodePoint(a);
        const pb = nodePoint(b);
        const red = e.locked || e.color === "red";
        const label = `${id}${e.locked ? ` locked (${e.lock_reason ?? ""})` : ""}${e.obstacle ? " · obstacle" : ""}`;
        return svg`<line class="edge ${red ? "locked" : ""} ${e.obstacle ? "obstacle" : ""}" data-edge=${id}
          x1=${pa.x} y1=${pa.y} x2=${pb.x} y2=${pb.y}>
          <title>${label}</title></line>`;
      })}
      ${v.nodes.map((n) => {
        const p = nodePoint(n);
        return svg`<g data-node=${n.id}>
          <circle class="node ${n.base ? "base" : ""} ${n.sector ? "sector" : ""}" cx=${p.x} cy=${p.y} r="16"></circle>
          <text class="node-label" x=${p.x} y=${p.y + 34}>${n.id}</text></g>`;
      })}
      ${units.map((u) => {
        const p = this.unitPoint(u, nodes, v.edges);
        if (!p) return nothing;
        const key = `${Math.round(p.x)},${Math.round(p.y)}`;
        const k = placed.get(key) ?? 0;
        placed.set(key, k + 1);
        const x = p.x + (k === 0 ? 0 : 24 * k);
        const y = p.y - (k === 0 ? 0 : 24 * k);
        return svg`<g data-unit=${u.unit_id}>
          <circle class="unit ${u.status} ${u.stale ? "stale" : ""}" cx=${x} cy=${y} r="11"></circle>
          <text class="unit-label" x=${x} y=${y - 16}>${u.alias}</text></g>`;
      })}
    </svg>`;
  }

  /** Text equivalent of the map: locked Edges, obstacles and Unit states (13.1). */
  private svgLabel(v: DashboardView): string {
    const locked = Object.entries(v.edges)
      .filter(([, e]) => e.locked || e.color === "red")
      .map(([id]) => id);
    const obstacles = Object.entries(v.edges)
      .filter(([, e]) => e.obstacle === true)
      .map(([id]) => id);
    const units = Object.values(v.units).map(
      (u) => `${u.alias} ${u.status}${u.stale ? " STALE" : ""}`,
    );
    return [
      "Grid map",
      locked.length > 0 ? `Locked edges: ${locked.join(", ")}` : "No locked edges",
      obstacles.length > 0 ? `Obstacles: ${obstacles.join(", ")}` : "No obstacles",
      units.length > 0 ? `Units: ${units.join(", ")}` : "No units",
    ].join(". ");
  }

  private renderUnit(u: UnitView) {
    const rp = u.recovery_pending;
    return html`<li class="card" data-unit-card=${u.unit_id}>
      <strong>${u.alias}</strong>
      <span class="status">${u.status}</span>
      ${u.stale ? html`<span class="badge stale">STALE</span>` : nothing}
      ${u.badges.map((b) => html`<span class="badge">${b}</span>`)}
      <div class="muted">
        ${u.edge ? html`on ${u.edge}` : html`at ${u.node}`} · battery ${u.battery_pct}%
        ${u.flight_level_ft !== undefined && u.flight_level_ft !== null
          ? html`· ${u.flight_level_ft} ft`
          : nothing}
      </div>
      ${rp
        ? html`<div class="recovery">
            Recovery pending → ${rp.far_node} (${rp.causes.join(", ")})
            ${rp.blocking_alias ? html`blocked by ${rp.blocking_alias} ${rp.blocking_status ?? ""}` : nothing}
            ${rp.marker ? html`<span class="badge">${rp.marker}</span>` : nothing}
          </div>`
        : nothing}
      ${u.last_recover_rejection
        ? html`<div class="muted">RECOVER rejected (${u.last_recover_rejection})</div>`
        : nothing}
    </li>`;
  }

  override render() {
    const v = this.view;
    if (!v) return html`<p class="muted">Waiting for world state…</p>`;
    const incidents = Object.values(v.incidents);
    return html`<div class=${this.live ? "" : "not-live"}>
      ${this.live ? nothing : html`<span class="not-live-tag">not live</span>`}
      ${this.renderSvg(v)}
      <h3>Units</h3>
      <ul class="units">
        ${Object.values(v.units).map((u) => this.renderUnit(u))}
      </ul>
      <h3>Open incidents</h3>
      ${incidents.length === 0
        ? html`<p class="muted">None</p>`
        : html`<ul class="incidents">
            ${incidents.map(
              (i) => html`<li class="card" data-incident=${i.incident_id}>
                <strong>${i.incident_id}</strong> ${i.sector} ${i.trigger} ·
                <span class="status">${i.status}</span>
                ${i.timeout_cause ? html`<span class="badge">${i.timeout_cause}</span>` : nothing}
              </li>`,
            )}
          </ul>`}
    </div>`;
  }
}

if (!customElements.get("by-grid-map")) customElements.define("by-grid-map", ByGridMap);

declare global {
  interface HTMLElementTagNameMap {
    "by-grid-map": ByGridMap;
  }
}
