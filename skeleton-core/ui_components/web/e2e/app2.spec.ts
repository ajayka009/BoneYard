// App 2 Playwright smoke (task 41.1, Requirement 39.1-39.3).
//
// Loads the served Drone_DFR_UTM Dashboard, checks the Simulation banner, the fixed testbed
// disclaimer and the App 2 panels, starts the first preset from the Start here card, waits for
// the COMPLETED chip, and checks the preset evidence:
//   - the TFR polygon for B2_C2 is drawn;
//   - the trace holds an approved `handoff_overwatch_station`.

import { type Page, expect, test } from "@playwright/test";

import type { TraceEntry } from "../src/protocol.js";
import { serverFor } from "./servers.js";

const SERVER = serverFor("app2");
const FIRST_PRESET_TITLE = "DFR Sortie & DAA Conflict Failover";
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

test("App 2 dashboard runs the first preset to COMPLETED", async ({ page }) => {
  await page.goto("/");

  // Simulation banner and Run_Mode (13.4, 13.6).
  await expect(page.getByTestId("sim-banner")).toHaveText("Simulation");
  await expect(page.getByTestId("run-mode")).toHaveText("SIM");
  await expect(page.locator(".app-name")).toHaveText("Drone_DFR_UTM");

  // App 2 panels, including the fixed disclaimer (13.5, 19.8).
  await expect(page.locator("by-tactical-console")).toBeVisible();
  await expect(page.getByTestId("disclaimer")).toContainText("not certified avionics");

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

  // Preset evidence 1: the DAA conflict on B2_C2 is drawn as a TFR polygon.
  await expect(
    page.locator('by-tactical-console [data-tfr="B2_C2"] polygon.tfr'),
  ).toHaveCount(1);

  // Preset evidence 2: the overwatch station was handed over through the gated handoff.
  await expect(async () => {
    const entries = await traceEntries(page);
    expect(traceHasToolCall(entries, "handoff_overwatch_station")).toBe(true);
    expect(traceHasApproved(entries, "handoff_overwatch_station")).toBe(true);
  }).toPass({ timeout: 15_000 });
});