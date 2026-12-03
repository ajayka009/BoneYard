import { describe, expect, it } from "vitest";
import { ByJudgeBar, batteryValue } from "../src/by-judge-bar.js";
import type { ClientControl, DashboardView } from "../src/protocol.js";

const view: DashboardView = {
  nodes: [
    { id: "A1", x: 0, y: 0, base: true, sector: false },
    { id: "A2", x: 0, y: 1, base: false, sector: false },
  ],
  edges: {
    A1_A2: { a: "A1", b: "A2", locked: false },
    B2_C2: { a: "B2", b: "C2", locked: true, color: "red" },
  },
  units: {
    unit1: {
      unit_id: "unit1", alias: "Loco-01", status: "IDLE", stale: false, battery_pct: 90,
      node: "A1", halt_latched: false, badges: [],
    },
  },
  incidents: {},
  app: {},
};

async function mount(props: Partial<ByJudgeBar>): Promise<{ bar: ByJudgeBar; sent: ClientControl[] }> {
  const sent: ClientControl[] = [];
  const bar = document.createElement("by-judge-bar") as ByJudgeBar;
  Object.assign(bar, { runMode: "SIM", view, connected: true, send: (c: ClientControl) => (sent.push(c), true) }, props);
  document.body.append(bar);
  await bar.updateComplete;
  return { bar, sent };
}

const q = (bar: ByJudgeBar, id: string) =>
  bar.shadowRoot!.querySelector(`[data-testid="${id}"]`) as HTMLButtonElement | null;

describe("by-judge-bar base controls", () => {
  it("sends each Judge control with the selected arguments", async () => {
    const { bar, sent } = await mount({});
    for (const id of ["alert-short", "alert-long", "place-obstacle", "clear-obstacle", "kill-unit", "restore-unit", "set-battery", "reset"]) {
      q(bar, id)!.click();
    }
    expect(sent).toEqual([
      { type: "sim.trigger_alert", trigger: "SHORT" },
      { type: "sim.trigger_alert", trigger: "LONG" },
      { type: "sim.place_obstacle", edge_id: "A1_A2" },
      { type: "op.clear_obstacle", edge_id: "A1_A2" },
      { type: "sim.kill_unit", unit_id: "unit1" },
      { type: "op.restore_unit", unit_id: "unit1", node: "A1" },
      { type: "sim.set_battery", unit_id: "unit1", level: 100 },
      { type: "sim.reset" },
    ]);
  });

  it("uses the app obstacle label from hello and shows bar rejections", async () => {
    const { bar } = await mount({
      controlLabels: { "sim.place_obstacle": "Inject DAA conflict" },
      lastResult: {
        type: "control_result", accepted: false, control: { type: "sim.set_battery", unit_id: "unit1", level: 101 },
        reason_code: "BAD_ARGUMENT", message: "level must be at most 100",
      },
    });
    expect(q(bar, "place-obstacle")!.textContent!.trim()).toBe("Inject DAA conflict");
    expect(q(bar, "judge-rejection")!.textContent).toContain("BAD_ARGUMENT");
  });

  it("sends nothing while disconnected and renders nothing outside SIM", async () => {
    const { bar, sent } = await mount({ connected: false });
    expect(q(bar, "reset")!.disabled).toBe(true);
    q(bar, "reset")!.click();
    expect(sent).toEqual([]);
    const hw = await mount({ runMode: "HARDWARE" });
    expect(q(hw.bar, "reset")).toBeNull();
  });

  it("keeps non-integer battery input as typed for server validation", () => {
    expect(batteryValue(" 42 ")).toBe(42);
    expect(batteryValue("4.5")).toBe("4.5");
  });
});
