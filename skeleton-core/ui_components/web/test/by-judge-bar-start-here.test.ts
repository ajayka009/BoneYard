import { describe, expect, it } from "vitest";
// Side-effect import: registers the `by-judge-bar` element. The class is only used as a type
// below, and a type-only import would be dropped, leaving the element undefined.
import "../src/by-judge-bar.js";
import type { ByJudgeBar } from "../src/by-judge-bar.js";
import type {
  ClientControl,
  DashboardView,
  ScenarioCatalogueEntry,
  ScenarioStatusPayload,
} from "../src/protocol.js";

// Start here guidance (Requirements 37.1–37.5). The first registered catalogue entry carries a
// Recommended badge and a Start here card while no run has been observed in this component
// instance. Both controls send the first entry's `sim.run_scenario`; the card hides on the first
// status other than IDLE and returns once the observed status is IDLE again (a Judge reset), and
// both are disabled while the socket is closed. Only server-provided catalogue data is rendered:
// no app-specific ids.

const catalogue: ScenarioCatalogueEntry[] = [
  {
    id: "d2_obstacle_failover",
    title: "D2 Heavy Manifest & Obstacle Failover",
    description: "Long-press D2 alert creates a HEAVY manifest; an obstacle fails custody over.",
  },
  {
    id: "lwt_power_loss",
    title: "LWT Power-Loss Failover",
    description: "Loco-01 loses power en route; Loco-02 takes custody on a bypass route.",
  },
];

const view: DashboardView = {
  nodes: [{ id: "A1", x: 0, y: 0, base: true, sector: false }],
  edges: { A1_A2: { a: "A1", b: "A2", locked: false } },
  units: {
    unit1: {
      unit_id: "unit1", alias: "Loco-01", status: "IDLE", stale: false, battery_pct: 90,
      node: "A1", halt_latched: false, badges: [],
    },
  },
  incidents: {},
  app: {},
};

function idleStatus(): ScenarioStatusPayload {
  return {
    scenario_id: null,
    title: null,
    status: "IDLE",
    step_index: 0,
    total_steps: 0,
    step_label: "",
  };
}

function runningStatus(id = "d2_obstacle_failover", title = catalogue[0].title): ScenarioStatusPayload {
  return {
    scenario_id: id,
    title,
    status: "RUNNING",
    step_index: 2,
    total_steps: 4,
    step_label: "Trigger HEAVY manifest alert at D2",
  };
}

async function mount(
  props: Partial<ByJudgeBar> = {},
): Promise<{ bar: ByJudgeBar; sent: ClientControl[] }> {
  const sent: ClientControl[] = [];
  const bar = document.createElement("by-judge-bar") as ByJudgeBar;
  Object.assign(
    bar,
    {
      runMode: "SIM",
      view,
      connected: true,
      send: (c: ClientControl) => (sent.push(c), true),
      demoScenarios: catalogue,
      scenarioStatus: idleStatus(),
    },
    props,
  );
  document.body.append(bar);
  await bar.updateComplete;
  return { bar, sent };
}

const q = (bar: ByJudgeBar, testid: string) =>
  bar.shadowRoot!.querySelector(`[data-testid="${testid}"]`) as HTMLElement | null;

describe("by-judge-bar Start here guidance", () => {
  it("badges the first catalogue entry as Recommended and the card launches its id", async () => {
    const { bar, sent } = await mount();
    const badges = bar.shadowRoot!.querySelectorAll('[data-testid="scenario-recommended"]');
    expect(badges.length).toBe(1);
    const launches = bar.shadowRoot!.querySelectorAll('[data-testid="scenario-launch"]');
    expect(launches[0]!.textContent).toContain("Recommended");
    expect(launches[1]!.textContent).not.toContain("Recommended");

    const card = q(bar, "start-here")!;
    expect(card).not.toBeNull();
    expect(card.textContent).toContain(catalogue[0].title);
    expect(card.textContent).toContain(catalogue[0].description);
    (q(bar, "start-here-launch") as HTMLButtonElement).click();
    expect(sent).toEqual([{ type: "sim.run_scenario", scenario_id: catalogue[0].id }]);
  });

  it("hides the card during a run and shows it again when the status returns to IDLE", async () => {
    const { bar } = await mount();
    expect(q(bar, "start-here")).not.toBeNull();
    bar.scenarioStatus = runningStatus();
    await bar.updateComplete;
    expect(q(bar, "start-here")).toBeNull();
    // A Judge reset clears the run status; the card is offered again.
    bar.scenarioStatus = idleStatus();
    await bar.updateComplete;
    expect(q(bar, "start-here")).not.toBeNull();
    // A reconnect that reports IDLE also shows the card.
    bar.connected = false;
    await bar.updateComplete;
    bar.connected = true;
    await bar.updateComplete;
    expect(q(bar, "start-here")).not.toBeNull();
  });

  it("renders neither the card nor the badge for an empty catalogue", async () => {
    const { bar } = await mount({ demoScenarios: [] });
    expect(q(bar, "start-here")).toBeNull();
    expect(q(bar, "scenario-recommended")).toBeNull();
    expect(q(bar, "scenario-launch")).toBeNull();
  });

  it("disables both controls while disconnected", async () => {
    const { bar, sent } = await mount({ connected: false });
    const launch = q(bar, "start-here-launch") as HTMLButtonElement;
    const first = bar.shadowRoot!.querySelector('[data-testid="scenario-launch"]') as HTMLButtonElement;
    expect(launch.disabled).toBe(true);
    expect(first.disabled).toBe(true);
    launch.click();
    first.click();
    expect(sent).toEqual([]);
  });
});