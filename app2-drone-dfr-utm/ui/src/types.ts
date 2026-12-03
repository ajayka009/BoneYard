// View-model shapes produced by drone_dfr_utm/viewmodels.py (the `app` subtree of the view model)
// and the core view-model fields the console reads for node and edge geometry. Panels render
// these values as given and compute nothing safety-relevant.

export interface PolygonPoint {
  x: number;
  y: number;
}

export interface FlightPlanView {
  unit_id: string;
  alias: string;
  nodes: string[];
  edges: string[];
  flight_level_ft: number;
  flight_level_badge: string;
  command_id: string;
}

export interface UnitRow {
  unit_id: string;
  alias: string;
  status: string;
  stale: boolean;
  halt_latched: boolean;
  battery_pct: number;
  bingo: boolean;
  flight_level_ft: number | null;
  flight_level_badge: string;
  flight_plan: FlightPlanView | null;
}

export interface TfrRow {
  edge_id: string;
  reason: string;
  declared_at: number;
  polygon: PolygonPoint[];
}

export interface StopwatchRow {
  incident_id: string;
  status: string;
  classification: string | null;
  elapsed_s: number;
  elapsed: string;
  running: boolean;
}

export interface OverwatchRow {
  incident_id: string;
  status: string;
  assigned_unit: string | null;
  assigned_alias: string;
  established: boolean;
  accumulated_s: number;
  accumulated: string;
  duration_s: number;
  duration: string;
  flight_level_badge?: string;
}

/** The App 2 view model. The shell passes `{}` until the first snapshot arrives. */
export interface DroneView {
  disclaimer: string;
  units: Record<string, UnitRow>;
  flight_plans: Record<string, FlightPlanView | null>;
  tfrs: TfrRow[];
  stopwatches: StopwatchRow[];
  overwatch: OverwatchRow[];
}

/** Core view-model fields used for map geometry (skeleton-core ui_components/viewmodels.py). */
export interface GridNode {
  id: string;
  x: number;
  y: number;
}

export interface GridEdge {
  a: string;
  b: string;
  locked: boolean;
}

export interface CoreUnit {
  unit_id: string;
  node: string;
  edge: string | null;
}

export interface FullView {
  nodes?: GridNode[];
  edges?: Record<string, GridEdge>;
  units?: Record<string, CoreUnit>;
}

/** Properties the Dashboard shell sets on every app panel (see by-dashboard.ts). */
export interface PanelInputs {
  view: Partial<DroneView> | null | undefined;
  fullView?: FullView | null | undefined;
  live: boolean;
  connected: boolean;
}
