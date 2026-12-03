// Shared helpers for the Operator-control components (`by-estop-bar`, `by-incident-controls`,
// `by-recovery-pending`, and the Operator groups of `by-judge-bar`). Every control is taken
// from the server-computed `view.controls` list (viewmodels.build_controls); the browser only
// strips the display fields before sending and decides nothing about safety.

import type { ClientControl, ControlResultMessage, ControlView, JsonValue } from "./protocol.js";

/** Display-only fields of a `ControlView`; everything else is a wire argument. */
const DISPLAY_FIELDS: ReadonlySet<string> = new Set([
  "label",
  "enabled",
  "requires_reason",
  "requires_node",
]);

/** The wire control for a server-provided control view, plus any user-entered arguments. */
export function toWireControl(
  view: ControlView,
  extra: Record<string, JsonValue> = {},
): ClientControl {
  const out: ClientControl = { type: view.type };
  for (const [k, v] of Object.entries(view)) {
    if (k === "type" || DISPLAY_FIELDS.has(k)) continue;
    out[k] = v;
  }
  return { ...out, ...extra };
}

/** True when a reason entry is filled in (the server still validates 1–200 chars, 24.7). */
export function hasReason(raw: string): boolean {
  return raw.trim().length > 0;
}

/** Stable JSON with sorted object keys, used to match a `control_result` echo. */
export function canonicalJson(value: JsonValue | undefined): string {
  if (value === undefined) return "undefined";
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map((v) => canonicalJson(v)).join(",")}]`;
  const keys = Object.keys(value).sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(value[k])}`).join(",")}}`;
}

/**
 * Remembers the controls one component sent, so the component shows a rejection only for its
 * own controls (13.9) when several components can send the same control type.
 */
export class SentTracker {
  private readonly sent: string[] = [];

  constructor(private readonly limit = 20) {}

  record(control: ClientControl): void {
    this.sent.push(canonicalJson(control as JsonValue));
    if (this.sent.length > this.limit) this.sent.shift();
  }

  /** The rejected `control_result` if it echoes a control this component sent, else null. */
  rejectionFor(result: ControlResultMessage | null): ControlResultMessage | null {
    if (result === null || result.accepted) return null;
    return this.sent.includes(canonicalJson(result.control)) ? result : null;
  }
}
