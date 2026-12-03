// App 2 panel module, served as `/app/panels.js` (Requirement 13.5). The Dashboard shell reads
// the `panels` export to place each custom element: the disclaimer banner in the fixed header
// (19.8) and the Tactical Aviation console under the trace (see
// skeleton-core/ui_components/web/src/by-dashboard.ts).
import "./by-disclaimer-banner.js";
import "./by-tactical-console.js";

export const panels = [
  { tag: "by-disclaimer-banner", slot: "header" },
  { tag: "by-tactical-console", slot: "right" },
] as const;
