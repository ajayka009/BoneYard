import { describe, expect, it } from "vitest";
// Side-effect import: registers the `by-judge-bar` element. The class is only used as a type
// below, and a type-only import would be dropped, leaving the element undefined.
import "../src/by-judge-bar.js";
import type { ByJudgeBar } from "../src/by-judge-bar.js";
import type { ClientControl, DashboardView, UnitView } from "../src/protocol.js";

// Reconnect control for killed simulated Units (Requirement 34.4). The Judge bar shows one
// button per Unit the server marks `sim_killed`, sends `sim.reconnect_unit` for it, and disables
// it while the socket is closed.

function unit(id: string, alias: string, killed: boolean): UnitView {
  return {
    unit_id: id,
    alias,
    status: killed ? "OFFLINE" : "IDLE",
    stale: false,
    battery_pct: 90,
    node: "A1",
    halt_latched: false,
    badges: [],
    sim_killed: killed,
  };
}

function viewWith(killed: string[]): DashboardView {
  return {
    nodes: [{ id: "A1", x: 0, y: 0, base: true, sector: false }],
    edges: { A1_A2: { a: "A1", b: "A2", locked: false } },
    units: {
      unit1: unit("unit1", "Loco-01", killed.includes("unit1")),
      unit2: unit("unit2", "Loco-02", killed.includes("unit2")),
    },
    incidents: {},
    app: {},
  };
}

async function mount(
  view: DashboardView,
  props: Partial<ByJudgeBar> = {},
): Promise<{ bar: ByJudgeBar; sent: ClientControl[] }> {
  const sent: ClientControl[] = [];
  const bar = document.createElement("by-judge-bar") as ByJudgeBar;
  Object.assign(
    bar,
    { runMode: "SIM", view, connected: true, send: (c: ClientControl) => (sent.push(c), true) },
    props,
  );
  document.body.append(bar);
  await bar.updateComplete;
  return { bar, sent };
}

const button = (bar: ByJudgeBar, testid: string) =>
  bar.shadowRoot!.querySelector(`[data-testid="${testid}"]`) as HTMLButtonElement | null;

describe("by-judge-bar Reconnect control", () => {
  it("shows a Reconnect button only for Units the server marks killed", async () => {
    const { bar } = await mount(viewWith(["unit2"]));
    expect(button(bar, "reconnect-unit2")).not.toBeNull();
    expect(button(bar, "reconnect-unit2")!.textContent!.trim()).toBe("Reconnect Loco-02");
    expect(button(bar, "reconnect-unit1")).toBeNull();
    expect(button(bar, "reconnect-group")).not.toBeNull();
  });

  it("renders no Reconnect group when no Unit is killed", async () => {
    const { bar } = await mount(viewWith([]));
    expect(bar.shadowRoot!.querySelector('[data-testid="reconnect-group"]')).toBeNull();
  });

  it("sends sim.reconnect_unit with the Unit id when clicked", async () => {
    const { bar, sent } = await mount(viewWith(["unit1", "unit2"]));
    button(bar, "reconnect-unit1")!.click();
    expect(sent).toEqual([{ type: "sim.reconnect_unit", unit_id: "unit1" }]);
  });

  it("disables the button after the socket closes and sends nothing", async () => {
    const { bar, sent } = await mount(viewWith(["unit1"]));
    bar.connected = false;
    await bar.updateComplete;
    const b = button(bar, "reconnect-unit1")!;
    expect(b.disabled).toBe(true);
    b.click();
    expect(sent).toEqual([]);
  });

  it("removes the button once the server reports the Unit reconnected", async () => {
    const { bar } = await mount(viewWith(["unit1"]));
    bar.view = viewWith([]);
    await bar.updateComplete;
    expect(button(bar, "reconnect-unit1")).toBeNull();
  });
});
