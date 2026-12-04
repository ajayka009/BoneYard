// Client-side Dashboard state: the last `hello`, the view model (replaced by `snapshot`,
// patched by `delta`), the trace, engine status, Core Clock tick, and the connection state.
// All updates are immutable so Lit sees new references.

import type {
  ControlResultMessage,
  DashboardView,
  DeltaChange,
  EngineStatusPayload,
  HelloMessage,
  JsonValue,
  ScenarioCatalogueEntry,
  ScenarioStatusPayload,
  ServerMessage,
  TraceEntry,
} from "./protocol.js";

export const TRACE_LIMIT = 500; // same ring size as the server's trace buffer

export type ConnectionState = "connecting" | "connected" | "disconnected";

export interface DashboardState {
  connection: ConnectionState;
  /** False when the shown values may be out of date (disconnected or not yet received). */
  live: boolean;
  hello: HelloMessage | null;
  version: number;
  view: DashboardView | null;
  engineStatus: EngineStatusPayload | null;
  trace: TraceEntry[];
  now: number | null; // last Core Clock value from `tick`
  lastControlResult: ControlResultMessage | null;
  /** Demo_Scenario_Spec catalogue from the last `hello` / `snapshot` (22.13). */
  demoScenarios: ScenarioCatalogueEntry[];
  /** Last Scenario_Status received (`hello`, `snapshot`, `scenario_status`, 22.14). */
  scenarioStatus: ScenarioStatusPayload | null;
}

export function initialState(): DashboardState {
  return {
    connection: "connecting",
    live: false,
    hello: null,
    version: -1,
    view: null,
    engineStatus: null,
    trace: [],
    now: null,
    lastControlResult: null,
    demoScenarios: [],
    scenarioStatus: null,
  };
}

type Json = JsonValue | undefined;

function setPath(target: Json, path: (string | number)[], value: JsonValue): Json {
  if (path.length === 0) {
    return value === null ? undefined : value;
  }
  const [head, ...rest] = path;
  if (Array.isArray(target) && typeof head === "number") {
    const copy = target.slice();
    const next = setPath(copy[head], rest, value);
    if (next === undefined) copy.splice(head, 1);
    else copy[head] = next;
    return copy;
  }
  const base: Record<string, JsonValue> =
    target !== null && typeof target === "object" && !Array.isArray(target) ? { ...target } : {};
  const key = String(head);
  const next = setPath(base[key], rest, value);
  if (next === undefined) delete base[key];
  else base[key] = next;
  return base;
}

/**
 * Apply delta changes to a view. Mappings are patched key by key; a `null` value removes the
 * key (the server sends removed keys and values that became null the same way, and the
 * components treat a missing key as null). An empty path replaces the whole view.
 */
export function applyDelta<T extends object>(view: T, changes: readonly DeltaChange[]): T {
  let out: Json = view as unknown as JsonValue;
  for (const c of changes) {
    out = setPath(out, c.path, c.value);
  }
  return (out ?? {}) as unknown as T;
}

function appendTrace(trace: TraceEntry[], entry: TraceEntry): TraceEntry[] {
  if (trace.some((e) => e.seq === entry.seq)) return trace; // replay overlap
  const next = [...trace, entry].sort((a, b) => a.seq - b.seq);
  return next.length > TRACE_LIMIT ? next.slice(next.length - TRACE_LIMIT) : next;
}

/** Pure reducer for one server message. */
export function reduceMessage(state: DashboardState, msg: ServerMessage): DashboardState {
  switch (msg.type) {
    case "hello":
      // A new hello starts a (re)connected session; the server replays the trace after it.
      return {
        ...state,
        hello: msg,
        engineStatus: msg.engine_status,
        trace: [],
        // A reconnect starts a fresh session: a rejection from the previous socket is stale.
        lastControlResult: null,
        demoScenarios: msg.demo_scenarios ?? [],
        scenarioStatus: msg.scenario_status ?? state.scenarioStatus,
      };
    case "snapshot":
      // Replaces every displayed map value (13.7).
      return {
        ...state,
        version: msg.version,
        view: msg.view,
        engineStatus: msg.engine_status,
        live: state.connection === "connected",
        demoScenarios: msg.demo_scenarios ?? state.demoScenarios,
        scenarioStatus: msg.scenario_status ?? state.scenarioStatus,
      };
    case "scenario_status":
      return { ...state, scenarioStatus: msg.scenario_status };
    case "delta":
      if (state.view === null || msg.version < state.version) return state;
      return { ...state, version: msg.version, view: applyDelta(state.view, msg.changes) };
    case "trace":
      return { ...state, trace: appendTrace(state.trace, msg.entry) };
    case "trace_reset":
      // The server cleared its trace history (12.7); the sequence counter continues.
      return { ...state, trace: [] };
    case "engine_status":
      return { ...state, engineStatus: msg.engine_status };
    case "tick":
      return { ...state, now: msg.now };
    case "control_result":
      return {
        ...state,
        lastControlResult: msg,
        scenarioStatus: msg.scenario_status ?? state.scenarioStatus,
      };
    default:
      return state;
  }
}

export function withConnection(state: DashboardState, connection: ConnectionState): DashboardState {
  // Values stay displayed but are marked not live until a fresh snapshot arrives (13.7, 13.8).
  return { ...state, connection, live: connection === "connected" ? state.live : false };
}
