// Public entry of the core Dashboard web package. Importing it defines the custom elements
// `by-dashboard`, `by-grid-map`, `by-trace-pane`, `by-banner`, `by-judge-bar`, `by-estop-bar`,
// `by-incident-controls`, and `by-recovery-pending`.

export * from "./protocol.js";
export * from "./store.js";
export * from "./connection.js";
export { themeTokens } from "./theme.js";
export { ByBanner, FALLBACK_BANNER_TEXT } from "./by-banner.js";
export { ByEstopBar } from "./by-estop-bar.js";
export { ByIncidentControls } from "./by-incident-controls.js";
export { ByRecoveryPending } from "./by-recovery-pending.js";
export {
  SentTracker,
  canonicalJson,
  hasReason,
  toWireControl,
} from "./operator-controls.js";
export { ByGridMap } from "./by-grid-map.js";
export { ByTracePane } from "./by-trace-pane.js";
export {
  ByJudgeBar,
  JUDGE_BAR_CONTROLS,
  DEFAULT_OBSTACLE_LABEL,
  batteryValue,
  syncOptions,
} from "./by-judge-bar.js";
export {
  ByDashboard,
  type AppPanelElement,
  type ModuleLoader,
  type PanelDeclaration,
  type PanelSlot,
} from "./by-dashboard.js";
