// Playwright global setup (task 41.1, Requirement 39).
//
// Starts the real Core_Engine twice, once per Active_App, on free loopback ports:
//
//   .venv/bin/python -m core_engine --host 127.0.0.1 --port <free>
//
// Each child runs in SIM with the embedded broker and a 0.5 s step interval; App 2 also gets a
// 5 s Overwatch_Duration. The caller's BONEYARD_* variables are removed (so no real LLM
// credential or external broker can leak into a test) and no LLM provider is configured, so the
// app's Scripted_Fallback_Policy drives the presets. Nothing outside loopback is contacted.
//
// The chosen URLs are written to `test-results/e2e-servers.json` for the worker processes, and
// the returned teardown stops both children.

import { type ChildProcess, spawn } from "node:child_process";
import { once } from "node:events";
import {
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import http from "node:http";
import net from "node:net";
import path from "node:path";

import {
  REPO_ROOT,
  RESULTS_DIR,
  STATE_FILE,
  WEB_ROOT,
  type AppId,
  type ServerInfo,
  type ServerState,
} from "./servers.js";

const HOST = "127.0.0.1";
const READY_TIMEOUT_MS = 30_000;
const STOP_TIMEOUT_MS = 10_000;
const POLL_INTERVAL_MS = 250;
const HTTP_TIMEOUT_MS = 2_000;
const LOG_TAIL_LINES = 40;
const STEP_INTERVAL_S = "0.5";
const APP2_OVERWATCH_S = "5";

/** Build outputs the served Dashboard needs, with the command that produces each one. */
const REQUIRED_BUILDS: readonly { file: string; command: string }[] = [
  {
    file: "skeleton-core/ui_components/web/dist/index.html",
    command: "npm --prefix skeleton-core/ui_components/web run build",
  },
  {
    file: "skeleton-core/ui_components/web/dist/boneyard-ui.js",
    command: "npm --prefix skeleton-core/ui_components/web run build",
  },
  {
    file: "app1-yard-dispatcher/ui/dist/panels.js",
    command: "npm --prefix app1-yard-dispatcher/ui run build",
  },
  {
    file: "app1-yard-dispatcher/ui/dist/theme.css",
    command: "npm --prefix app1-yard-dispatcher/ui run build",
  },
  {
    file: "app2-drone-dfr-utm/ui/dist/panels.js",
    command: "npm --prefix app2-drone-dfr-utm/ui run build",
  },
  {
    file: "app2-drone-dfr-utm/ui/dist/theme.css",
    command: "npm --prefix app2-drone-dfr-utm/ui run build",
  },
];

const children = new Map<AppId, ChildProcess>();

function checkBuilds(): void {
  const missing = REQUIRED_BUILDS.filter(({ file }) => !existsSync(path.join(REPO_ROOT, file)));
  if (missing.length === 0) return;
  const commands = [...new Set(missing.map(({ command }) => command))];
  throw new Error(
    "Playwright e2e needs the Dashboard builds. Missing:\n" +
      missing.map(({ file }) => `  - ${file}`).join("\n") +
      "\nBuild them first:\n" +
      commands.map((command) => `  ${command}`).join("\n") +
      "\n(run `npm ci` in an app ui folder first when its node_modules is missing)",
  );
}

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, HOST, () => {
      const address = server.address();
      if (address === null || typeof address === "string") {
        reject(new Error("could not allocate a loopback port"));
        return;
      }
      const { port } = address;
      server.close(() => resolve(port));
    });
  });
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function tail(logPath: string, lines = LOG_TAIL_LINES): string {
  try {
    return readFileSync(logPath, "utf8").split("\n").slice(-lines).join("\n");
  } catch {
    return "(no server output)";
  }
}

function childEnvironment(app: AppId, extra: Record<string, string>): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {};
  for (const [key, value] of Object.entries(process.env)) {
    // No BONEYARD_* value (LLM key, external broker, Run_Mode) and no Python import override
    // from the caller reaches a test server.
    if (value === undefined) continue;
    if (key.startsWith("BONEYARD_") || key === "PYTHONPATH" || key === "PYTHONHOME") continue;
    env[key] = value;
  }
  env.BONEYARD_RUN_MODE = "SIM";
  env.BONEYARD_APP = app;
  env.BONEYARD_BROKER_MODE = "embedded";
  env.BONEYARD_SIM_STEP_INTERVAL_S = STEP_INTERVAL_S;
  env.PYTHONUNBUFFERED = "1";
  return Object.assign(env, extra);
}

function getStatus(url: string): Promise<number> {
  return new Promise((resolve, reject) => {
    const request = http.get(url, { timeout: HTTP_TIMEOUT_MS }, (response) => {
      response.resume();
      resolve(response.statusCode ?? 0);
    });
    request.on("timeout", () => request.destroy(new Error("timeout")));
    request.on("error", reject);
  });
}

async function waitReady(
  url: string,
  child: ChildProcess,
  logPath: string,
  spawnFailure: () => Error | null,
): Promise<void> {
  const deadline = Date.now() + READY_TIMEOUT_MS;
  while (Date.now() < deadline) {
    const failure = spawnFailure();
    if (failure !== null) {
      throw new Error(`could not start Core_Engine for ${url}: ${failure.message}`);
    }
    if (child.exitCode !== null) {
      throw new Error(
        `Core_Engine for ${url} exited with code ${child.exitCode} before serving GET /.\n` +
          tail(logPath),
      );
    }
    try {
      if ((await getStatus(url)) === 200) return;
    } catch {
      // Not listening yet.
    }
    await delay(POLL_INTERVAL_MS);
  }
  throw new Error(
    `Core_Engine did not answer GET ${url} with 200 within ${READY_TIMEOUT_MS / 1000} s.\n` +
      tail(logPath),
  );
}

async function startApp(app: AppId, extra: Record<string, string>): Promise<ServerInfo> {
  const port = await freePort();
  const url = `http://${HOST}:${port}`;
  const log = path.join(RESULTS_DIR, `core-${app}.log`);
  const fd = openSync(log, "a");
  let spawnError: Error | null = null;

  const child = spawn(
    path.join(REPO_ROOT, ".venv", "bin", "python"),
    ["-m", "core_engine", "--host", HOST, "--port", String(port)],
    {
      cwd: REPO_ROOT,
      env: childEnvironment(app, extra),
      stdio: ["ignore", fd, fd],
    },
  );
  closeSync(fd);
  child.on("error", (error) => {
    spawnError = error;
  });
  children.set(app, child);

  await waitReady(url, child, log, () => spawnError);
  if (child.pid === undefined) throw new Error(`Core_Engine for ${app} has no pid`);
  return { app, url, port, pid: child.pid, log };
}

async function stopChild(child: ChildProcess): Promise<void> {
  if (child.exitCode !== null || child.signalCode !== null) return;
  child.kill("SIGINT");
  const exited = await Promise.race([
    once(child, "exit").then(() => true),
    delay(STOP_TIMEOUT_MS).then(() => false),
  ]);
  if (!exited && child.exitCode === null && child.signalCode === null) {
    child.kill("SIGKILL");
    await once(child, "exit").catch(() => undefined);
  }
}

export default async function globalSetup(): Promise<() => Promise<void>> {
  checkBuilds();
  mkdirSync(RESULTS_DIR, { recursive: true });

  try {
    const [app1, app2] = await Promise.all([
      startApp("app1", {}),
      startApp("app2", { BONEYARD_OVERWATCH_DURATION_S: APP2_OVERWATCH_S }),
    ]);
    const state: ServerState = { app1, app2 };
    writeFileSync(STATE_FILE, JSON.stringify(state, null, 2), "utf8");
    console.log(`Playwright e2e: App 1 Dashboard ${app1.url} (log ${app1.log})`);
    console.log(`Playwright e2e: App 2 Dashboard ${app2.url} (log ${app2.log})`);
  } catch (error) {
    await Promise.all([...children.values()].map(stopChild));
    children.clear();
    throw error;
  }

  return async () => {
    await Promise.all([...children.values()].map(stopChild));
    children.clear();
  };
}

// Keep the web package path referenced here: the config and this file both live in it.
void WEB_ROOT;