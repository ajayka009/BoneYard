// App 1 panel module, served as `/app/panels.js` (Requirement 13.5). The Dashboard shell reads
// the `panels` export to place each custom element: the block-state layer under the map and the
// SLA tracker under the trace (see skeleton-core/ui_components/web/src/by-dashboard.ts).

import "./by-block-state.js";
import "./by-sla-tracker.js";

export const panels = [
  { tag: "by-block-state", slot: "left" },
  { tag: "by-sla-tracker", slot: "right" },
] as const;
