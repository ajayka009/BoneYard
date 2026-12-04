import { describe, expect, it } from "vitest";
import { ByJudgeBar, batteryValue } from "../src/by-judge-bar.js";
// Side-effect import registers `by-estop-bar`; the class is used only as a type below.
import "../src/by-estop-bar.js";
import type { ByEstopBar } from "../src/by-estop-bar.js";
import type { ClientControl, ControlsView, DashboardView } from "../src/protocol.js";

const view: DashboardView = {
  nodes: [
    { id: "A1", x: 0, y: 0, base: true, sector: false },
    { id: "A2", x: 0, y: 1, base: false, sector: false },
  ],
  edges: {
    A1_A2: { a: "A1", b: "A2", locked: true, lock_reason: "test" },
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

const controls: ControlsView = {
  estop: { type: "fleet.halt_all", label: "E-STOP", enabled: true },
  unit_halt: [],
  unit_recover: [],
  unit_restore: [],
  unit_release: [],
  release_all: null,
  incident_cancel: [],
  incident_retry: [],
  recovery_options: {},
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
    for (const id of ["alert-short", "alert-long", "place-obstacle", "clear-obstacle", "kill-unit", "set-battery", "reset"]) {
      q(bar, id)!.click();
    }
    expect(sent).toEqual([
      { type: "sim.trigger_alert", trigger: "SHORT" },
      { type: "sim.trigger_alert", trigger: "LONG" },
      { type: "sim.place_obstacle", edge_id: "A1_A2" },
      { type: "op.clear_obstacle", edge_id: "A1_A2" },
      { type: "sim.kill_unit", unit_id: "unit1" },
      { type: "sim.set_battery", unit_id: "unit1", level: 100 },
      { type: "sim.reset" },
    ]);
  });

  it("disables Kill and Set battery for a sim-killed Unit", async () => {
    const killed: DashboardView = {
      ...view,
      units: {
        unit1: { ...view.units.unit1, status: "OFFLINE", sim_killed: true },
      },
    };
    const { bar, sent } = await mount({ view: killed });
    expect(q(bar, "kill-unit")!.disabled).toBe(true);
    expect(q(bar, "set-battery")!.disabled).toBe(true);
    q(bar, "kill-unit")!.click();
    q(bar, "set-battery")!.click();
    expect(sent).toEqual([]);
  });

  it("disables Place obstacle on an Edge that already has one", async () => {
    const withObstacle: DashboardView = {
      ...view,
      edges: {
        ...view.edges,
        A1_A2: { a: "A1", b: "A2", locked: false, obstacle: true },
      },
    };
    const { bar } = await mount({ view: withObstacle });
    expect(q(bar, "place-obstacle")!.disabled).toBe(true);
    // An obstacle is clearable even when the Edge is not locked.
    expect(q(bar, "clear-obstacle")!.disabled).toBe(false);
  });

  it("disables Clear obstacle on an Edge with neither obstacle nor lock", async () => {
    const clear: DashboardView = {
      ...view,
      edges: {
        ...view.edges,
        A1_A2: { a: "A1", b: "A2", locked: false },
      },
    };
    const { bar } = await mount({ view: clear });
    expect(q(bar, "clear-obstacle")!.disabled).toBe(true);
    expect(q(bar, "place-obstacle")!.disabled).toBe(false);
  });

  it("renders unit_restore controls in the E-Stop bar and sends the control node", async () => {
    const restoreView: DashboardView = {
      ...view,
      controls: {
        ...controls,
        unit_restore: [
          {
            type: "op.restore_unit",
            label: "Restore Loco-02 at C3",
            enabled: true,
            unit_id: "unit2",
            node: "C3",
          },
        ],
      },
    };
    const sent: ClientControl[] = [];
    const bar = document.createElement("by-estop-bar") as ByEstopBar;
    Object.assign(bar, {
      view: restoreView,
      connected: true,
      send: (c: ClientControl) => (sent.push(c), true),
    });
    document.body.append(bar);
    await bar.updateComplete;
    const restore = bar.shadowRoot!.querySelector(
      '[data-testid="restore-unit2"]',
    ) as HTMLButtonElement | null;
    expect(restore).not.toBeNull();
    expect(restore!.classList.contains("recover")).toBe(true);
    expect(restore!.textContent).toContain("Restore Loco-02 at C3");
    restore!.click();
    expect(sent).toEqual([{ type: "op.restore_unit", unit_id: "unit2", node: "C3" }]);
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
