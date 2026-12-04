import { describe, expect, it } from "vitest";
import { applyDelta, initialState, reduceMessage, withConnection } from "../src/store.js";
import type { DashboardView, HelloMessage, SnapshotMessage } from "../src/protocol.js";

const engine = { agent_mode: "LLM" as const, reason: "CONFIGURED" };
const idleScenario = {
  scenario_id: null,
  title: null,
  status: "IDLE" as const,
  step_index: 0,
  total_steps: 0,
  step_label: "",
};

function view(): DashboardView {
  return {
    nodes: [],
    edges: { A1_A2: { a: "A1", b: "A2", locked: false } },
    units: {
      unit1: {
        unit_id: "unit1",
        alias: "Loco-01",
        status: "MOVING",
        stale: false,
        battery_pct: 90,
        node: "A1",
        edge: "A1_A2",
        halt_latched: false,
        badges: [],
      },
    },
    incidents: {},
    app: {},
  };
}

const hello: HelloMessage = {
  type: "hello",
  app: "Yard_Dispatcher",
  run_mode: "SIM",
  aliases: { unit1: "Loco-01" },
  theme_url: null,
  panels: [],
  engine_status: engine,
  demo_scenarios: [],
  scenario_status: idleScenario,
};

const snapshot = (version: number): SnapshotMessage => ({
  type: "snapshot",
  version,
  view: view(),
  engine_status: engine,
  demo_scenarios: [],
  scenario_status: idleScenario,
});

describe("applyDelta", () => {
  it("patches nested keys without mutating the input", () => {
    const v = view();
    const out = applyDelta(v, [
      { path: ["edges", "A1_A2", "locked"], value: true },
      { path: ["edges", "A1_A2", "color"], value: "red" },
    ]);
    expect(out.edges.A1_A2).toEqual({ a: "A1", b: "A2", locked: true, color: "red" });
    expect(v.edges.A1_A2.locked).toBe(false);
  });

  it("removes a key whose value is null", () => {
    const out = applyDelta(view(), [{ path: ["units", "unit1", "edge"], value: null }]);
    expect("edge" in out.units.unit1).toBe(false);
  });

  it("adds new mapping entries and replaces lists whole", () => {
    const out = applyDelta(view(), [
      { path: ["incidents", "INC-1"], value: { incident_id: "INC-1", status: "OPEN" } },
      { path: ["units", "unit1", "badges"], value: ["HALT LATCHED"] },
    ]);
    expect(out.incidents["INC-1"]).toMatchObject({ status: "OPEN" });
    expect(out.units.unit1.badges).toEqual(["HALT LATCHED"]);
  });
});

describe("reduceMessage", () => {
  it("marks values live only after a snapshot on a connected session", () => {
    let s = withConnection(initialState(), "connected");
    s = reduceMessage(s, hello);
    expect(s.live).toBe(false);
    s = reduceMessage(s, snapshot(3));
    expect(s.live).toBe(true);
    expect(s.version).toBe(3);
  });

  it("keeps values but marks them not live on disconnect", () => {
    let s = reduceMessage(withConnection(initialState(), "connected"), snapshot(1));
    s = withConnection(s, "disconnected");
    expect(s.live).toBe(false);
    expect(s.view).not.toBeNull();
  });

  it("ignores deltas older than the snapshot and applies equal or newer ones", () => {
    let s = reduceMessage(withConnection(initialState(), "connected"), snapshot(5));
    s = reduceMessage(s, { type: "delta", version: 4, changes: [{ path: ["units", "unit1", "battery_pct"], value: 1 }] });
    expect(s.view!.units.unit1.battery_pct).toBe(90);
    s = reduceMessage(s, { type: "delta", version: 5, changes: [{ path: ["units", "unit1", "battery_pct"], value: 80 }] });
    expect(s.view!.units.unit1.battery_pct).toBe(80);
  });

  it("orders trace entries by seq, drops replayed duplicates, and resets on hello", () => {
    const entry = (seq: number) => ({
      type: "trace" as const,
      entry: { seq, kind: "model_text", at: seq, incident_id: null, data: { text: `t${seq}` } },
    });
    let s = reduceMessage(initialState(), entry(2));
    s = reduceMessage(s, entry(1));
    s = reduceMessage(s, entry(2));
    expect(s.trace.map((e) => e.seq)).toEqual([1, 2]);
    s = reduceMessage(s, hello);
    expect(s.trace).toEqual([]);
  });

  it("clears the trace on trace_reset and stale control results on hello", () => {
    const entry = {
      type: "trace" as const,
      entry: { seq: 1, kind: "model_text", at: 1, incident_id: null, data: { text: "t1" } },
    };
    let s = reduceMessage(initialState(), entry);
    s = reduceMessage(s, {
      type: "control_result",
      accepted: false,
      control: { type: "sim.reset" },
      reason_code: "BAD_ARGUMENT",
      message: "nope",
    });
    expect(s.lastControlResult).not.toBeNull();

    s = reduceMessage(s, { type: "trace_reset" });
    expect(s.trace).toEqual([]);

    s = reduceMessage(s, entry);
    expect(s.trace).toHaveLength(1);
    s = reduceMessage(s, hello);
    expect(s.trace).toEqual([]);
    expect(s.lastControlResult).toBeNull();
  });
});
