// Wire types of the Dashboard WebSocket protocol. They mirror `ui_components/protocol.py`
// (messages) and `ui_components/viewmodels.py` (the `view` payload). The browser renders what
// these carry and computes no safety-relevant value.

export type RunMode = "SIM" | "HARDWARE";
export type AgentMode = "LLM" | "SCRIPTED_FALLBACK";
export type UnitStatus = "IDLE" | "MOVING" | "FAULTED" | "OFFLINE" | "AWAITING_RESTORE";

export type JsonValue =
  | null
  | boolean
  | number
  | string
  | JsonValue[]
  | { [key: string]: JsonValue };

export interface EngineStatusPayload {
  agent_mode: AgentMode;
  reason: string;
  /** Set only in LLM mode with a chat model (30.4); null otherwise. Never carries a credential. */
  llm_provider?: string | null;
  llm_model?: string | null;
}

// --- view model (viewmodels.build_view) --------------------------------------------

export interface NodeView {
  id: string;
  x: number; // column index, increasing East
  y: number; // row index, increasing North
  base: boolean;
  sector: boolean;
}

export interface EdgeView {
  a: string;
  b: string;
  locked: boolean;
  lock_reason?: string;
  color?: string; // "red" when locked (13.1)
  obstacle?: boolean; // a simulated obstacle is placed on this Edge
}

export interface RecoveryPendingView {
  far_node: string;
  causes: string[];
  since: number;
  timed_out: boolean;
  halt_latched: boolean;
  blocking_unit?: string;
  blocking_alias?: string;
  blocking_status?: string;
  marker?: string; // "RECOVERY_TIMEOUT"
}

export interface UnitView {
  unit_id: string;
  alias: string;
  status: UnitStatus;
  stale: boolean;
  battery_pct: number;
  node: string;
  edge?: string | null; // a null value arrives as a removed key in deltas
  halt_latched: boolean;
  badges: string[];
  /** True while the simulator has killed this Unit; the Judge bar offers Reconnect (34.4). */
  sim_killed?: boolean;
  flight_level_ft?: number; // present only when not null
  recovery_pending?: RecoveryPendingView;
  last_recover_rejection?: string;
}

export interface IncidentView {
  incident_id: string;
  sector: string;
  trigger: string;
  status: string;
  created_at: number;
  timeout_cause?: string;
}

export interface ControlView {
  type: string;
  label: string;
  enabled: boolean;
  [arg: string]: JsonValue;
}

export interface ControlsView {
  estop: ControlView;
  unit_halt: ControlView[];
  unit_recover: ControlView[];
  unit_restore: ControlView[];
  unit_release: ControlView[];
  release_all: ControlView | null;
  incident_cancel: ControlView[];
  incident_retry: ControlView[];
  recovery_options: Record<string, ControlView[]>;
}

export interface DashboardView {
  nodes: NodeView[];
  edges: Record<string, EdgeView>;
  units: Record<string, UnitView>;
  incidents: Record<string, IncidentView>;
  controls?: ControlsView;
  app: Record<string, JsonValue>;
  /** True when the app view-model extension failed; the last good `app` view is kept. */
  app_error?: boolean;
}

// --- server -> client --------------------------------------------------------------

export interface HelloMessage {
  type: "hello";
  app: string;
  run_mode: RunMode;
  aliases: Record<string, string>;
  theme_url: string | null;
  panels: string[];
  engine_status: EngineStatusPayload;
  /** App labels for core controls keyed by control type, e.g. App 2's "Inject DAA conflict". */
  control_labels?: Record<string, string>;
  /** Registered Demo_Scenario_Specs in registration order (22.13); sent in both Run_Modes. */
  demo_scenarios: ScenarioCatalogueEntry[];
  scenario_status: ScenarioStatusPayload;
}

export interface SnapshotMessage {
  type: "snapshot";
  version: number;
  view: DashboardView;
  engine_status: EngineStatusPayload;
  demo_scenarios: ScenarioCatalogueEntry[];
  scenario_status: ScenarioStatusPayload;
}

// --- demo scenarios (Requirement 22) -------------------------------------------------

export type ScenarioRunStatus = "IDLE" | "RUNNING" | "COMPLETED" | "CANCELLED" | "FAILED";

export interface ScenarioCatalogueEntry {
  id: string;
  title: string;
  description: string;
}

export interface ScenarioStatusPayload {
  scenario_id: string | null; // null when IDLE
  title: string | null; // null when IDLE
  status: ScenarioRunStatus;
  step_index: number; // 1-based; 0 when IDLE
  total_steps: number; // 0 when IDLE
  step_label: string;
  error?: string; // present only when FAILED
}

export interface ScenarioStatusMessage {
  type: "scenario_status";
  scenario_status: ScenarioStatusPayload;
}

export interface DeltaChange {
  path: (string | number)[];
  value: JsonValue; // null removes the value
}

export interface DeltaMessage {
  type: "delta";
  version: number;
  changes: DeltaChange[];
}

export type TraceEntryKind =
  | "model_text"
  | "tool_call"
  | "validation_result"
  | "tool_result"
  | "cycle_end"
  | "halt"
  | "recovery_pending"
  | "recover_rejected";

export interface TraceEntry {
  seq: number;
  kind: TraceEntryKind | string;
  at: number;
  incident_id: string | null;
  data: Record<string, JsonValue>;
}

export interface TraceMessage {
  type: "trace";
  entry: TraceEntry;
}

/** The trace history was cleared (Judge reset, 12.7); clients drop every entry they hold. */
export interface TraceResetMessage {
  type: "trace_reset";
}

export interface ControlResultMessage {
  type: "control_result";
  accepted: boolean;
  control: JsonValue;
  reason_code: string;
  message: string;
  /** Present when the control reports a Scenario_Status (`sim.cancel_scenario`, 22.12). */
  scenario_status?: ScenarioStatusPayload;
}

export interface EngineStatusMessage {
  type: "engine_status";
  engine_status: EngineStatusPayload;
}

export interface TickMessage {
  type: "tick";
  now: number;
  values: Record<string, JsonValue>;
}

export type ServerMessage =
  | HelloMessage
  | SnapshotMessage
  | DeltaMessage
  | TraceMessage
  | TraceResetMessage
  | ControlResultMessage
  | EngineStatusMessage
  | ScenarioStatusMessage
  | TickMessage;

// --- client -> server --------------------------------------------------------------

/** Any allow-listed control (`{type, ...args}`); the server validates every field. */
export interface ClientControl {
  type: string;
  [arg: string]: JsonValue;
}

export const SERVER_MESSAGE_TYPES: ReadonlySet<string> = new Set([
  "hello",
  "snapshot",
  "delta",
  "trace",
  "trace_reset",
  "control_result",
  "engine_status",
  "scenario_status",
  "tick",
]);

/** Decode one WebSocket frame; returns null for anything that is not a known server message. */
export function decodeServerMessage(raw: string): ServerMessage | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (
    typeof parsed !== "object" ||
    parsed === null ||
    Array.isArray(parsed) ||
    typeof (parsed as { type?: unknown }).type !== "string" ||
    !SERVER_MESSAGE_TYPES.has((parsed as { type: string }).type)
  ) {
    return null;
  }
  return parsed as ServerMessage;
}
