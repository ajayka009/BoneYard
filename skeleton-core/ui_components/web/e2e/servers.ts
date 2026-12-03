// Shared paths and state for the Playwright end-to-end suite (task 41.1).
//
// `global-setup.ts` starts one real Core_Engine per app on a free loopback port and writes
// `test-results/e2e-servers.json`. Spec files read that file, because Playwright's global setup
// runs in a different process from the workers, so environment variables cannot carry the
// chosen ports. The state file lives under `test-results/`, which is git-ignored.

import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export type AppId = "app1" | "app2";

export interface ServerInfo {
  app: AppId;
  url: string;
  port: number;
  pid: number;
  log: string;
}

export type ServerState = Record<AppId, ServerInfo>;

const HERE = path.dirname(fileURLToPath(import.meta.url));

/** `skeleton-core/ui_components/web`. */
export const WEB_ROOT = path.resolve(HERE, "..");
/** Repository root (the folder that holds `.venv` and the three workspace members). */
export const REPO_ROOT = path.resolve(HERE, "..", "..", "..", "..");
export const RESULTS_DIR = path.join(WEB_ROOT, "test-results");
export const STATE_FILE = path.join(RESULTS_DIR, "e2e-servers.json");

/** Read the server state written by `global-setup.ts`. Fails with a clear message when the
 *  suite is run without the Playwright global setup. */
export function readServers(): ServerState {
  let raw: string;
  try {
    raw = readFileSync(STATE_FILE, "utf8");
  } catch {
    throw new Error(
      `Playwright server state ${STATE_FILE} is missing. Run the suite through ` +
        "`npm --prefix skeleton-core/ui_components/web run e2e` so global-setup starts " +
        "the Core_Engine processes.",
    );
  }
  return JSON.parse(raw) as ServerState;
}

/** Connection details for one app's real Core_Engine process. */
export function serverFor(app: AppId): ServerInfo {
  const server = readServers()[app];
  if (!server) throw new Error(`no Playwright server state for ${app} in ${STATE_FILE}`);
  return server;
}