// Tactical Aviation UTM & DFR Dispatch Console (Requirement 19). Shows the airspace with each
// active TFR as a red polygon over its Edge (19.2), one flight-level badge and Bingo-Fuel gauge
// per Unit (19.1, 19.3), one response stopwatch per Incident (19.4-19.6, 19.9), and the
// overwatch rows of the Open_Incidents with accumulated time against the Overwatch_Duration
// (19.7). Every value comes from the server view model. The only computed values are SVG
// coordinates from the server-provided Grid geometry, so nothing safety-relevant is calculated
// in the browser.
import { LitElement, css, html, nothing, svg, type TemplateResult } from "lit";
import type {
  DroneView,
  FlightPlanView,
  FullView,
  OverwatchRow,
  PolygonPoint,
  StopwatchRow,
  TfrRow,
  UnitRow,
} from "./types.js";

/** Grid extent in Grid units: columns 0..3 and rows 0..3 (D1). */
const GRID_MAX = 3;

type Point = { x: number; y: number };

export class ByTacticalConsole extends LitElement {
  static override properties = {
    view: { attribute: false },
    fullView: { attribute: false },
    live: { type: Boolean },
    connected: { type: Boolean },
  };

  declare view: Partial<DroneView> | null | undefined;
  declare fullView: FullView | null | undefined;
  declare live: boolean;
  declare connected: boolean;

  constructor() {
    super();
    this.view = null;
    this.fullView = null;
    this.live = false;
    this.connected = false;
  }

  static override styles = css`
    :host {
      display: block;
      color: var(--by-fg, #dfe9f3);
      font-family: var(--by-font, monospace);
    }
    .panel {
      background: var(--by-panel, #0f1a26);
      border-radius: 6px;
      padding: 0.6rem 0.75rem;
      display: grid;
      gap: 0.75rem;
    }
    h3 {
      margin: 0 0 0.35rem;
      font-size: 0.8rem;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      color: var(--by-muted, #7f90a3);
    }
    svg {
      width: 100%;
      max-height: 22rem;
      background: var(--by-bg, #070d14);
      border: 1px solid var(--by-edge, #1f2e3f);
      border-radius: 4px;
    }
    .grid-edge {
      stroke: var(--by-edge, #1f2e3f);
      stroke-width: 0.04;
    }
    .node {
      fill: var(--by-muted, #7f90a3);
    }
    .node-label {
      font-size: 0.14px;
      fill: var(--by-muted, #7f90a3);
    }
    .tfr {
      fill: var(--tac-tfr-fill, rgba(255, 77, 79, 0.22));
      stroke: var(--tac-tfr, #ff4d4f);
      stroke-width: 0.03;
    }
    .tfr-label {
      font-size: 0.16px;
      fill: var(--tac-tfr, #ff4d4f);
    }
    .unit-dot {
      stroke: #000;
      stroke-width: 0.02;
    }
    .unit-label {
      font-size: 0.17px;
      fill: var(--by-fg, #dfe9f3);
      font-weight: 700;
    }
    .fl150 {
      fill: var(--tac-fl150, #38bdf8);
    }
    .fl300 {
      fill: var(--tac-fl300, #a78bfa);
    }
    .gnd {
      fill: var(--tac-gnd, #7f90a3);
    }
    .pill {
      display: inline-block;
      font-size: 0.72rem;
      padding: 0 0.35rem;
      border-radius: 4px;
      border: 1px solid currentColor;
      white-space: nowrap;
    }
    .fl-150 {
      color: var(--tac-fl150, #38bdf8);
    }
    .fl-300 {
      color: var(--tac-fl300, #a78bfa);
    }
    .fl-gnd,
    .fl-other {
      color: var(--tac-gnd, #7f90a3);
    }
    .bingo {
      color: var(--tac-bingo, #ff4d4f);
      font-weight: 700;
    }
    .gauge {
      position: relative;
      height: 0.7rem;
      background: var(--by-edge, #1f2e3f);
      border-radius: 3px;
      overflow: hidden;
    }
    .gauge-fill {
      position: absolute;
      inset: 0 auto 0 0;
      background: var(--tac-ok, #22c55e);
    }
    .gauge-fill.bingo-fill {
      background: var(--tac-bingo, #ff4d4f);
    }
    .gauge-threshold {
      position: absolute;
      top: 0;
      bottom: 0;
      width: 2px;
      background: var(--by-warn, #facc15);
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.82rem;
    }
    .table-wrap {
      overflow-x: auto;
    }
    th,
    td {
      text-align: left;
      padding: 0.2rem 0.3rem;
      border-bottom: 1px solid var(--by-edge, #1f2e3f);
      vertical-align: middle;
    }
    th {
      color: var(--by-muted, #7f90a3);
      font-weight: 600;
    }
    .muted {
      color: var(--by-muted, #7f90a3);
    }
    .stopped {
      color: var(--by-ok, #22c55e);
    }
    .running {
      color: var(--by-warn, #facc15);
    }
    .over {
      color: var(--by-fail, #ff4d4f);
    }
    .tag {
      color: var(--by-warn, #facc15);
      font-size: 0.72rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
    }
    .not-live {
      opacity: 0.55;
    }
    ul {
      list-style: none;
      margin: 0;
      padding: 0;
      display: grid;
      gap: 0.2rem;
      font-size: 0.82rem;
    }
  `;

  /** Grid geometry from the core view model, keyed by Node name. */
  private nodePositions(): Map<string, Point> {
    const out = new Map<string, Point>();
    for (const n of this.fullView?.nodes ?? []) out.set(n.id, { x: n.x, y: n.y });
    return out;
  }

  /** Map a Grid point to SVG space: North (row) is up, so y is flipped. */
  private svgPoint(p: Point): Point {
    return { x: p.x, y: GRID_MAX - p.y };
  }

  /** Where a Unit is drawn: its Node, or the midpoint of its Edge when it is on one. */
  private unitPosition(unitId: string, nodes: Map<string, Point>): Point | null {
    const core = this.fullView?.units?.[unitId];
    if (!core) return null;
    if (core.edge) {
      const e = this.fullView?.edges?.[core.edge];
      const a = e ? nodes.get(e.a) : undefined;
      const b = e ? nodes.get(e.b) : undefined;
      if (a && b) return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
    }
    return nodes.get(core.node) ?? null;
  }

  private polygonPoints(poly: PolygonPoint[]): string {
    return poly.map((p) => {
      const s = this.svgPoint(p);
      return `${s.x},${s.y}`;
    }).join(" ");
  }

  private flClass(badge: string): string {
    if (badge === "FL150") return "fl-150";
    if (badge === "FL300") return "fl-300";
    if (badge === "GND") return "fl-gnd";
    return "fl-other";
  }

  private renderMap(view: Partial<DroneView>): TemplateResult {
    const nodes = this.nodePositions();
    const edges = Object.entries(this.fullView?.edges ?? {});
    const tfrs: TfrRow[] = view.tfrs ?? [];
    const units = Object.keys(this.fullView?.units ?? {}).sort();
    // Grid spans 0..GRID_MAX; pad by half a cell so Node labels and polygons are not clipped.
    const origin = -0.5;
    const size = GRID_MAX + 1;
    return html`<svg
      viewBox="${origin} ${origin} ${size} ${size}"
      role="img"
      aria-label="Airspace with ${tfrs.length} active TFR${tfrs.length === 1 ? "" : "s"} and Unit flight levels"
      data-testid="airspace"
    >
      ${edges.map(([id, e]) => {
        const a = nodes.get(e.a);
        const b = nodes.get(e.b);
        if (!a || !b) return nothing;
        const sa = this.svgPoint(a);
        const sb = this.svgPoint(b);
        return svg`<line class="grid-edge" data-edge=${id} x1=${sa.x} y1=${sa.y} x2=${sb.x} y2=${sb.y}></line>`;
      })}
      ${[...nodes.entries()].map(([id, p]) => {
        const s = this.svgPoint(p);
        return svg`<g data-node=${id}>
          <circle class="node" cx=${s.x} cy=${s.y} r="0.06"></circle>
          <text class="node-label" x=${s.x + 0.08} y=${s.y - 0.08}>${id}</text>
        </g>`;
      })}
      ${tfrs.map(
        (t) => svg`<g data-tfr=${t.edge_id}>
          <polygon class="tfr" points=${this.polygonPoints(t.polygon)}>
            <title>${t.edge_id}: ${t.reason}</title>
          </polygon>
        </g>`,
      )}
      ${units.map((uid) => {
        const pos = this.unitPosition(uid, nodes);
        const row: UnitRow | undefined = view.units?.[uid];
        if (!pos || !row) return nothing;
        const s = this.svgPoint(pos);
        const dotClass =
          row.flight_level_ft === 150 ? "fl150" : row.flight_level_ft === 300 ? "fl300" : "gnd";
        return svg`<g data-unit=${uid}>
          <circle class="unit-dot ${dotClass}" cx=${s.x} cy=${s.y} r="0.11"></circle>
          <text class="unit-label" x=${s.x + 0.14} y=${s.y + 0.05}>${row.alias} ${row.flight_level_badge}</text>
        </g>`;
      })}
    </svg>`;
  }

  private renderTfrList(tfrs: TfrRow[]): TemplateResult | typeof nothing {
    if (tfrs.length === 0) return html`<p class="muted">No active TFRs</p>`;
    return html`<ul data-testid="tfr-list">
      ${tfrs.map(
        (t) => html`<li data-tfr-row=${t.edge_id}>
          <span class="pill" style="color: var(--tac-tfr, #ff4d4f)">TFR ${t.edge_id}</span>
          ${t.reason}
        </li>`,
      )}
    </ul>`;
  }

  private renderPlan(plan: FlightPlanView | null): TemplateResult {
    if (!plan) return html`<span class="muted">no plan</span>`;
    return html`<span data-plan=${plan.unit_id}>${plan.nodes.join("→")}</span>`;
  }

  private renderGauge(row: UnitRow): TemplateResult {
    const pct = Math.max(0, Math.min(100, row.battery_pct));
    return html`<div
      class="gauge"
      role="progressbar"
      aria-valuemin="0"
      aria-valuemax="100"
      aria-valuenow=${pct}
      aria-label="${row.alias} battery"
    >
      <div class="gauge-fill ${row.bingo ? "bingo-fill" : ""}" style="width: ${pct}%"></div>
      <div class="gauge-threshold" style="left: 35%" title="Bingo_Threshold 35%"></div>
    </div>`;
  }

  private renderUnits(units: Record<string, UnitRow>): TemplateResult {
    const rows = Object.values(units);
    if (rows.length === 0) return html`<p class="muted">No Unit data</p>`;
    return html`<div class="table-wrap">
      <table data-testid="unit-table">
        <thead>
          <tr>
            <th scope="col">Unit</th>
            <th scope="col">FL</th>
            <th scope="col">Battery</th>
            <th scope="col">Status</th>
            <th scope="col">Flight plan</th>
          </tr>
        </thead>
        <tbody>
          ${rows.map(
            (r) => html`<tr data-unit-row=${r.unit_id}>
              <td>${r.alias}</td>
              <td><span class="pill ${this.flClass(r.flight_level_badge)}">${r.flight_level_badge}</span></td>
              <td>
                ${this.renderGauge(r)} ${r.battery_pct}%
                ${r.bingo ? html`<span class="bingo" data-bingo=${r.unit_id}>BINGO</span>` : nothing}
              </td>
              <td>
                ${r.status}${r.stale ? html` <span class="tag">stale</span>` : nothing}${r.halt_latched
                  ? html` <span class="tag">HALT LATCHED</span>`
                  : nothing}
              </td>
              <td>${this.renderPlan(r.flight_plan)}</td>
            </tr>`,
          )}
        </tbody>
      </table>
    </div>`;
  }

  private renderStopwatches(rows: StopwatchRow[]): TemplateResult {
    if (rows.length === 0) return html`<p class="muted">No Incidents</p>`;
    return html`<div class="table-wrap">
      <table data-testid="stopwatches">
        <thead>
          <tr>
            <th scope="col">Incident</th>
            <th scope="col">Class</th>
            <th scope="col">Status</th>
            <th scope="col">Response MM:SS</th>
          </tr>
        </thead>
        <tbody>
          ${rows.map(
            (s) => html`<tr data-stopwatch=${s.incident_id}>
              <td>${s.incident_id}</td>
              <td>${s.classification ?? "—"}</td>
              <td>${s.status}</td>
              <td class=${s.running ? "running" : "stopped"}>${s.elapsed}${s.running ? "" : " (stopped)"}</td>
            </tr>`,
          )}
        </tbody>
      </table>
    </div>`;
  }

  private renderOverwatch(rows: OverwatchRow[]): TemplateResult {
    if (rows.length === 0) return html`<p class="muted">No open Incidents</p>`;
    return html`<div class="table-wrap">
      <table data-testid="overwatch">
        <thead>
          <tr>
            <th scope="col">Incident</th>
            <th scope="col">Station</th>
            <th scope="col">Overwatch</th>
          </tr>
        </thead>
        <tbody>
          ${rows.map(
            (o) => html`<tr data-overwatch=${o.incident_id}>
              <td>${o.incident_id}</td>
              <td>
                ${o.assigned_alias}
                ${o.flight_level_badge
                  ? html`<span class="pill ${this.flClass(o.flight_level_badge)}">${o.flight_level_badge}</span>`
                  : nothing}
              </td>
              <td class=${o.accumulated_s >= o.duration_s ? "over" : ""}>
                ${o.accumulated} / ${o.duration}
                ${o.established ? nothing : html`<span class="muted">(not established)</span>`}
              </td>
            </tr>`,
          )}
        </tbody>
      </table>
    </div>`;
  }

  override render() {
    const v: Partial<DroneView> = this.view ?? {};
    return html`<div class="panel ${this.live ? "" : "not-live"}" data-testid="tactical-console">
      ${!this.connected ? html`<div class="tag">disconnected</div>` : nothing}
      ${this.connected && !this.live ? html`<div class="tag">not live</div>` : nothing}
      <div>
        <h3>Airspace</h3>
        ${this.renderMap(v)}
        ${this.renderTfrList(v.tfrs ?? [])}
      </div>
      <div>
        <h3>Units</h3>
        ${this.renderUnits(v.units ?? {})}
      </div>
      <div>
        <h3>Response stopwatch</h3>
        ${this.renderStopwatches(v.stopwatches ?? [])}
      </div>
      <div>
        <h3>Overwatch</h3>
        ${this.renderOverwatch(v.overwatch ?? [])}
      </div>
    </div>`;
  }
}

if (!customElements.get("by-tactical-console")) {
  customElements.define("by-tactical-console", ByTacticalConsole);
}

declare global {
  interface HTMLElementTagNameMap {
    "by-tactical-console": ByTacticalConsole;
  }
}
