import { afterEach, describe, expect, it } from "vitest";
// Side-effect import registers the `by-banner` element. The class is only used as a type below.
import "../src/by-banner.js";
import { FALLBACK_BANNER_TEXT, type ByBanner } from "../src/by-banner.js";
import type { EngineStatusPayload } from "../src/protocol.js";

// Agent-mode banner (30.4). The dashboard passes `engine_status` fields to `by-banner` as
// properties; these tests mirror that binding with the wire fixtures.

async function mountFor(status: EngineStatusPayload): Promise<ByBanner> {
  const banner = document.createElement("by-banner") as ByBanner;
  Object.assign(banner, {
    runMode: "SIM",
    connection: "connected",
    agentMode: status.agent_mode,
    llmProvider: status.llm_provider ?? null,
    llmModel: status.llm_model ?? null,
  });
  document.body.append(banner);
  await banner.updateComplete;
  return banner;
}

const textOf = (banner: ByBanner, testid: string): string | null => {
  const el = banner.shadowRoot!.querySelector(`[data-testid="${testid}"]`);
  return el ? (el.textContent ?? "").trim() : null;
};

afterEach(() => {
  document.body.innerHTML = "";
});

describe("by-banner agent mode", () => {
  it("shows the provider and model in LLM mode", async () => {
    const banner = await mountFor({
      agent_mode: "LLM",
      reason: "CONFIGURED",
      llm_provider: "anthropic",
      llm_model: "claude-sonnet-4-5",
    });
    expect(textOf(banner, "llm-banner")).toBe("Agent: LLM (anthropic, claude-sonnet-4-5)");
    expect(textOf(banner, "fallback-banner")).toBeNull();
  });

  it("omits the model part when the model name is not known", async () => {
    const banner = await mountFor({
      agent_mode: "LLM",
      reason: "CONFIGURED",
      llm_provider: "anthropic",
      llm_model: null,
    });
    expect(textOf(banner, "llm-banner")).toBe("Agent: LLM (anthropic)");
  });

  it("shows the unchanged fallback text in SCRIPTED_FALLBACK mode", async () => {
    const banner = await mountFor({
      agent_mode: "SCRIPTED_FALLBACK",
      reason: "NO_LLM_CONFIGURED",
      llm_provider: null,
      llm_model: null,
    });
    expect(FALLBACK_BANNER_TEXT).toBe("Scripted fallback active");
    expect(textOf(banner, "fallback-banner")).toBe(FALLBACK_BANNER_TEXT);
    expect(textOf(banner, "llm-banner")).toBeNull();
  });

  it("adds nothing extra in LLM mode when no provider is set", async () => {
    const banner = await mountFor({
      agent_mode: "LLM",
      reason: "CONFIGURED",
      llm_provider: null,
      llm_model: null,
    });
    expect(textOf(banner, "llm-banner")).toBeNull();
    expect(textOf(banner, "fallback-banner")).toBeNull();
  });
});
