// View-model shapes produced by yard_dispatcher/viewmodels.py (`app` subtree of the view model).
// Panels render these values as given and compute nothing safety-relevant.

export type BlockColor = "red" | "cyan" | "emerald";

export interface BlockState {
  color: BlockColor;
  locked: boolean;
  reserved: boolean;
}

export interface ReservedRow {
  alias: string;
  edges: string[];
}

export interface CustodyRow {
  alias: string;
  manifest_id: string | null;
  label: string;
}

export interface SlaRow {
  manifest_id: string;
  incident_id: string;
  cls: "STANDARD" | "HEAVY";
  custody_unit: string | null;
  custody_label: string;
  elapsed_s: number;
  elapsed: string;
  target_s: number;
  target: string;
  over_target: boolean;
}

export interface HandoffRow {
  manifest_id: string;
  from_unit: string;
  from_label: string;
  to_unit: string;
  to_label: string;
  cause: "FAULT_OBSTACLE" | "STATUS_OFFLINE" | "STALE" | "HALT_LATCHED";
  at: number;
}

/** The App 1 view model. The shell passes `{}` until the first snapshot arrives. */
export interface YardView {
  blocks: Record<string, BlockState>;
  reserved: Record<string, ReservedRow>;
  custody: Record<string, CustodyRow>;
  sla_rows: SlaRow[];
  handoffs: HandoffRow[];
}

/** Properties the Dashboard shell sets on every app panel (see by-dashboard.ts). */
export interface PanelInputs {
  view: Partial<YardView> | null | undefined;
  live: boolean;
  connected: boolean;
}
