import { describe, expect, it } from "vitest";
// Side-effect import registers the `by-trace-pane` element. The class is only used as a type.
import "../src/by-trace-pane.js";
import type { ByTracePane } from "../src/by-trace-pane.js";
import type { TraceEntry } from "../src/protocol.js";

function entry(seq: number): TraceEntry {
  return { seq, kind: "model_text", at: seq, incident_id: null, data: { text: `t${seq}` } };
}

async function mount(entries: TraceEntry[]): Promise<ByTracePane> {
  const pane = document.createElement("by-trace-pane") as ByTracePane;
  Object.assign(pane, { entries, live: true });
  document.body.append(pane);
  await pane.updateComplete;
  return pane;
}

function setViewport(pane: ByTracePane, scrollHeight: number, clientHeight: number): void {
  Object.defineProperty(pane, "scrollHeight", { configurable: true, value: scrollHeight });
  Object.defineProperty(pane, "clientHeight", { configurable: true, value: clientHeight });
}

describe("by-trace-pane", () => {
  it("exposes the trace list as a polite log", async () => {
    const pane = await mount([entry(1)]);
    const list = pane.shadowRoot!.querySelector("ol")!;
    expect(list.getAttribute("role")).toBe("log");
    expect(list.getAttribute("aria-live")).toBe("polite");
  });

  it("follows new entries while the user is at or near the bottom", async () => {
    const pane = await mount([entry(1)]);
    setViewport(pane, 500, 100);
    pane.scrollTop = 500;
    pane.dispatchEvent(new Event("scroll"));

    pane.entries = [...pane.entries, entry(2)];
    await pane.updateComplete;
    expect(pane.scrollTop).toBe(500);

    // Within the near-bottom threshold still follows.
    pane.scrollTop = 390; // 500 - 390 - 100 = 10px from the bottom
    pane.dispatchEvent(new Event("scroll"));
    pane.entries = [...pane.entries, entry(3)];
    await pane.updateComplete;
    expect(pane.scrollTop).toBe(500);
  });

  it("does not force scrolling while the user has scrolled up", async () => {
    const pane = await mount([entry(1)]);
    setViewport(pane, 500, 100);
    pane.scrollTop = 0;
    pane.dispatchEvent(new Event("scroll"));

    pane.entries = [...pane.entries, entry(2)];
    await pane.updateComplete;
    expect(pane.scrollTop).toBe(0);
  });
});