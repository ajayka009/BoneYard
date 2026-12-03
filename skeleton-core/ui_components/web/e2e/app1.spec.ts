// App 1 Playwright smoke (task 41.1, Requirement 39.1-39.3).
//
// Loads the served Yard_Dispatcher Dashboard, checks the Simulation banner and the App 1 panels,
// starts the first preset from the Start here card, waits for the COMPLETED chip, and checks the
// preset evidence:
//   - B2_C2 is drawn locked;
//   - the trace holds an approved `handoff_manifest`;
//   - the wayside LED is green: after completion a SHORT alert is accepted again, which the
//     simulated wayside does only while its LED is green (a press while red publishes nothing),
//     and the alert creates a new Open_Incident on the map.

import { type Page, expect, test } from "@playwright/test";

import type { TraceEntry } from "../src/protocol.js";
import { serverFor } from "./servers.js";

const SERVER = serverFor("app1");
const FIRST_PRESET_TITLE = "D2 Heavy Manifest & Obstacle Failover";
const RUN_TIMEOUT_MS = 90_000;

test.use({ baseURL: SERVER.url });
test.setTimeout(120_000);

async function traceEntries(page: Page): Promise<TraceEntry[]> {
  return page.locator("by-trace-pane").evaluate((element) => {
    const entries = (element as unknown as { entries?: TraceEntry[] }).entries;
    return Array.isArray(entries) ? entries : [];
  });
}

function traceHasToolCall(entries: TraceEntry[], tool: string): boolean {
  return entries.some((entry) => entry.kind === "tool_call" && entry.data.tool === tool);
}

function traceHasApproved(entries: TraceEntry[], tool: string): boolean {
  return entries.some(
    (entry) =>
      entry.kind === "validation_result" &&
      entry.data.tool === tool &&
      entry.data.approved === true,
  );
}

test("App 1 dashboard runs the first preset to COMPLETED", async ({ page }) => {
  await page.goto("/");

  // Simulation banner and Run_Mode (13.4, 13.6).
  await expect(page.getByTestId("sim-banner")).toHaveText("Simulation");
  await expect(page.getByTestId("run-mode")).toHaveText("SIM");
  await expect(page.locator(".app-name")).toHaveText("Yard_Dispatcher");

  // App 1 panels are served from `/app/panels.js` and placed by the shell (13.5).
  await expect(page.locator("by-block-state")).toBeVisible();
  await expect(page.locator("by-sla-tracker")).toBeVisible();

  // Start here guidance (37): the first registered preset is Recommended.
  const card = page.getByTestId("start-here");
  await expect(card).toBeVisible();
  await expect(card).toContainText(FIRST_PRESET_TITLE);
  await expect(page.getByTestId("scenario-recommended")).toHaveCount(1);
  await expect(page.getByTestId("scenario-launch").first()).toContainText("Recommended");

  // Launch the first preset.
  await page.getByTestId("start-here-launch").click();
  await expect(page.getByTestId("start-here")).toBeHidden();

  const chip = page.getByTestId("scenario-chip");
  await expect(chip).toBeVisible({ timeout: RUN_TIMEOUT_MS });
  await expect(chip).toHaveAttribute("data-status", "COMPLETED", { timeout: RUN_TIMEOUT_MS });
  await expect(chip).toContainText(FIRST_PRESET_TITLE);

  // Preset evidence 1: the obstacle locked B2_C2 on the map.
  await expect(page.locator('by-grid-map line[data-edge="B2_C2"].locked')).toHaveCount(1);

  // Preset evidence 2: custody failed over through the gated handoff.
  await expect(async () => {
    const entries = await traceEntries(page);
    expect(traceHasToolCall(entries, "handoff_manifest")).toBe(true);
    expect(traceHasApproved(entries, "handoff_manifest")).toBe(true);
  }).toPass({ timeout: 15_000 });

  // Preset evidence 3: the wayside LED is green again. `sim.trigger_alert` publishes only while
  // the simulated LED is green; a new alert then creates a new Manifest, which the fallback
  // assigns in the trace. The Incident itself completes too fast to stay in the "Open
  // incidents" list, so the trace is the durable evidence. Retried because the runner's
  // COMPLETED status can land just before the sector COMPLETE reaches the wayside.
  await expect
    .poll(
      async () => {
        const calls = await page.locator("by-trace-pane li.tool_call").allTextContents();
        const assignments = calls.filter((text) => text.includes("assign_manifest")).length;
        if (assignments >= 2) return true;
        await page.getByTestId("alert-short").click();
        return false;
      },
      {
        message: "no new Manifest after a SHORT alert: the wayside LED did not turn green",
        timeout: 20_000,
        intervals: [500, 1_000, 2_000],
      },
    )
    .toBe(true);
});