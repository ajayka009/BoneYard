// Fixed demo-testbed banner (Requirement 19.8). It sits in the shell header on every view in both
// Run_Modes, and it stays visible while the Dashboard is disconnected. The text is the server's
// `disclaimer` value. Before the first snapshot arrives, the banner shows the same text from the
// shared constant below, so the legal notice is never blank.
import { LitElement, css, html } from "lit";
import type { DroneView } from "./types.js";

export const FALLBACK_DISCLAIMER =
  "Demo testbed – not certified avionics; no real airspace authorization or CAD/UTM connection";

export class ByDisclaimerBanner extends LitElement {
  static override properties = {
    view: { attribute: false },
    connected: { type: Boolean },
  };

  declare view: Partial<DroneView> | null | undefined;
  declare connected: boolean;

  constructor() {
    super();
    this.view = null;
    this.connected = false;
  }

  static override styles = css`
    :host {
      display: block;
    }
    .banner {
      padding: 0.3rem 0.75rem;
      font-size: 0.8rem;
      font-weight: 700;
      letter-spacing: 0.04em;
      text-align: center;
      background: var(--by-warn, #facc15);
      color: #070d14;
    }
  `;

  override render() {
    const text = this.view?.disclaimer || FALLBACK_DISCLAIMER;
    return html`<div class="banner" role="note" data-testid="disclaimer">${text}</div>`;
  }
}

if (!customElements.get("by-disclaimer-banner")) {
  customElements.define("by-disclaimer-banner", ByDisclaimerBanner);
}

declare global {
  interface HTMLElementTagNameMap {
    "by-disclaimer-banner": ByDisclaimerBanner;
  }
}
