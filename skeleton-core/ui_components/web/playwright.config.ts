// Playwright end-to-end suite (task 41.1, Requirement 39.1-39.3).
//
// One `chromium` project runs both app specs. `global-setup.ts` starts one real Core_Engine per
// app on a free loopback port (embedded broker, SIM, 0.5 s step interval, 5 s Overwatch_Duration
// for App 2) and stops them in the teardown it returns. `npm test` stays Vitest only:
// Vitest includes `test/**/*.test.ts`, so it never picks up `e2e/*.spec.ts`.
//
// Failures keep a screenshot and a trace under `test-results/` (git-ignored).

import path from "node:path";
import { fileURLToPath } from "node:url";

import { defineConfig } from "@playwright/test";

const HERE = path.dirname(fileURLToPath(import.meta.url));

export default defineConfig({
  testDir: path.join(HERE, "e2e"),
  testMatch: "**/*.spec.ts",
  outputDir: path.join(HERE, "test-results", "artifacts"),
  timeout: 120_000,
  expect: { timeout: 15_000 },
  // One shared Core_Engine per app and one shared simulation per Core_Engine: run serially.
  fullyParallel: false,
  workers: 1,
  forbidOnly: Boolean(process.env.CI),
  reporter: [
    ["list"],
    [
      "html",
      { outputFolder: path.join(HERE, "test-results", "html"), open: "never" },
    ],
  ],
  globalSetup: path.join(HERE, "e2e", "global-setup.ts"),
  use: {
    browserName: "chromium",
    headless: true,
    viewport: { width: 1440, height: 1000 },
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium" }],
});