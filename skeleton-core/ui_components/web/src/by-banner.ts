// Banner strip: the disconnected indicator (13.8), the "Simulation" banner in SIM (13.6),
// "Scripted fallback active" while `engine_status.agent_mode == SCRIPTED_FALLBACK` (26.11), and
// "Agent: LLM (<provider>, <model>)" while the LLM mode has a provider configured (30.4).

import { LitElement, css, html, nothing } from "lit";
import { themeTokens } from "./theme.js";
import type { ConnectionState } from "./store.js";
import type { AgentMode, RunMode } from "./protocol.js";

export const FALLBACK_BANNER_TEXT = "Scripted fallback active";

/** Banner text for LLM mode; the model part is omitted when the model name is not known. */
export function llmBannerText(provider: string, model: string | null): string {
  return model ? `Agent: LLM (${provider}, ${model})` : `Agent: LLM (${provider})`;
}

export class ByBanner extends LitElement {
  static override properties = {
    runMode: { attribute: "run-mode" },
    connection: {},
    agentMode: { attribute: "agent-mode" },
    llmProvider: { attribute: "llm-provider" },
    llmModel: { attribute: "llm-model" },
  };

  declare runMode: RunMode | null;
  declare connection: ConnectionState;
  declare agentMode: AgentMode | null;
  declare llmProvider: string | null;
  declare llmModel: string | null;

  constructor() {
    super();
    this.runMode = null;
    this.connection = "connecting";
    this.agentMode = null;
    this.llmProvider = null;
    this.llmModel = null;
  }

  static override styles = [
    themeTokens,
    css`
      :host {
        display: block;
      }
      .banner {
        padding: 0.35rem 0.75rem;
        font-weight: 600;
        letter-spacing: 0.04em;
        text-align: center;
      }
      .sim {
        background: var(--_accent);
        color: var(--_bg);
      }
      .disconnected {
        background: var(--_fail);
        color: #fff;
      }
      .connecting {
        background: var(--_warn);
        color: var(--_bg);
      }
      .fallback {
        background: var(--_warn);
        color: var(--_bg);
      }
      .llm {
        background: var(--_ok);
        color: var(--_bg);
      }
    `,
  ];

  override render() {
    return html`
      ${this.connection === "disconnected"
        ? html`<div class="banner disconnected" role="alert" data-testid="disconnected">
            Disconnected from Core_Engine – reconnecting; values shown are not live
          </div>`
        : nothing}
      ${this.connection === "connecting"
        ? html`<div class="banner connecting" role="status">Connecting…</div>`
        : nothing}
      ${this.runMode === "SIM"
        ? html`<div class="banner sim" data-testid="sim-banner">Simulation</div>`
        : nothing}
      ${this.agentMode === "SCRIPTED_FALLBACK"
        ? html`<div class="banner fallback" role="status" data-testid="fallback-banner">
            ${FALLBACK_BANNER_TEXT}
          </div>`
        : nothing}
      ${this.agentMode === "LLM" && this.llmProvider
        ? html`<div class="banner llm" role="status" data-testid="llm-banner">
            ${llmBannerText(this.llmProvider, this.llmModel)}
          </div>`
        : nothing}
    `;
  }
}

if (!customElements.get("by-banner")) customElements.define("by-banner", ByBanner);

declare global {
  interface HTMLElementTagNameMap {
    "by-banner": ByBanner;
  }
}
