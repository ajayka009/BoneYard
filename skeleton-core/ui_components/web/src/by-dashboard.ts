// Split-screen shell: header with Active_App name and Run_Mode (13.4), banners, the map pane
// and the trace pane side by side (13.1). It loads the app theme CSS and panel modules listed
// in `hello` (13.5), so apps extend the Dashboard without editing core files.
//
// App panel convention: a panel module is an ES module served by the Core_Engine under
// `/app/`. It defines its own custom elements and may export
//   export const panels = [{ tag: "by-sla-tracker", slot: "right" }];
// with slot "left" (under the map), "right" (under the trace), or "header". The shell creates
// each element and sets these properties on every state change:
//   view     – the `app` subtree of the view model (server-computed)
//   fullView – the whole view model
//   live     – false while values may be out of date
//   connected – false while disconnected; panels must disable their controls then (13.8)
//   send     – (control) => boolean, refuses while disconnected

import { LitElement, css, html, nothing } from "lit";
import { DashboardConnection, browserSessionId, type ConnectionOptions } from "./connection.js";
import { initialState, type DashboardState } from "./store.js";
import { themeTokens } from "./theme.js";
import type { ClientControl } from "./protocol.js";
import "./by-banner.js";
import "./by-grid-map.js";
import "./by-trace-pane.js";
import "./by-judge-bar.js";
import "./by-estop-bar.js";
import "./by-incident-controls.js";
import "./by-recovery-pending.js";

export type PanelSlot = "left" | "right" | "header";

export interface PanelDeclaration {
  tag: string;
  slot?: PanelSlot;
}

export interface AppPanelElement extends HTMLElement {
  view?: unknown;
  fullView?: unknown;
  live?: boolean;
  connected?: boolean;
  send?: (control: ClientControl) => boolean;
}

const TAG_RE = /^[a-z][a-z0-9]*(-[a-z0-9]+)+$/;

export type ModuleLoader = (url: string) => Promise<Record<string, unknown>>;

const defaultLoader: ModuleLoader = (url) => import(/* @vite-ignore */ url);

export class ByDashboard extends LitElement {
  static override properties = {
    state: { state: true },
    controlsOpen: { state: true },
  };

  declare state: DashboardState;
  /** Mobile-only: whether the Judge controls drawer is expanded. */
  declare controlsOpen: boolean;

  /** Created on connect unless set before; tests can inject one. */
  connection: DashboardConnection | null = null;
  connectionOptions: ConnectionOptions = { sessionId: browserSessionId() };
  moduleLoader: ModuleLoader = defaultLoader;

  private unsubscribe: (() => void) | null = null;
  private loadedTheme: string | null = null;
  private loadedPanels = new Set<string>();
  private panelElements: { el: AppPanelElement; slot: PanelSlot }[] = [];

  /** Panel module URLs whose last load failed; shown in the error banner, never auto-retried. */
  readonly panelErrors = new Set<string>();

  constructor() {
    super();
    this.state = initialState();
    this.controlsOpen = false;
  }

  static override styles = [
    themeTokens,
    css`
      :host {
        display: flex;
        flex-direction: column;
        height: 100vh;
        background: var(--_bg);
      }
      header {
        position: sticky;
        top: 0;
        z-index: 10;
        background: var(--_bg);
        border-bottom: 1px solid var(--_edge);
      }
      .titlebar {
        display: flex;
        align-items: baseline;
        gap: 0.75rem;
        padding: 0.5rem 0.75rem;
      }
      .app-name {
        font-size: 1.1rem;
        font-weight: 700;
      }
      .run-mode {
        font-size: 0.8rem;
        padding: 0.1rem 0.45rem;
        border-radius: 4px;
        border: 1px solid var(--_muted);
        color: var(--_muted);
      }
      main {
        flex: 1;
        display: grid;
        grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
        gap: 0.75rem;
        padding: 0.75rem;
        min-height: 0;
      }
      section {
        display: flex;
        flex-direction: column;
        gap: 0.5rem;
        min-height: 0;
        overflow-y: auto;
      }
      h2 {
        margin: 0;
        font-size: 0.95rem;
        color: var(--_muted);
      }
      by-trace-pane {
        flex: 1;
        min-height: 0;
      }
      .skip-link {
        position: absolute;
        left: -9999px;
        top: 0;
        z-index: 100;
        padding: 0.5rem 0.75rem;
        background: var(--_accent);
        color: var(--_bg);
        font-weight: 700;
      }
      .skip-link:focus {
        left: 0;
      }
      .error-banner {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.4rem 0.75rem;
        padding: 0.4rem 0.75rem;
        background: var(--_fail);
        color: #fff;
        font-weight: 600;
      }
      .error-banner button {
        font: inherit;
        font-weight: 700;
        color: #fff;
        background: transparent;
        border: 1px solid #fff;
        border-radius: 4px;
        padding: 0.15rem 0.55rem;
        cursor: pointer;
      }
      .controls-toggle {
        display: none;
      }
      .controls-drawer {
        display: block;
      }
      @media (max-width: 900px) {
        :host {
          height: auto;
          min-height: 100vh;
        }
        header {
          position: static;
        }
        main {
          grid-template-columns: minmax(0, 1fr);
        }
        section {
          overflow-y: visible;
        }
        .controls-toggle {
          display: inline-flex;
          align-items: center;
          gap: 0.35rem;
          margin: 0.25rem 0.75rem 0.5rem;
          padding: 0.35rem 0.7rem;
          font: inherit;
          color: var(--_fg);
          background: var(--_panel);
          border: 1px solid var(--_edge);
          border-radius: 4px;
          cursor: pointer;
        }
        .controls-toggle[aria-expanded="true"] {
          border-color: var(--_accent);
        }
        .controls-drawer {
          display: none;
        }
        .controls-drawer.open {
          display: block;
        }
      }
    `,
  ];

  override connectedCallback(): void {
    super.connectedCallback();
    if (this.connection === null) this.connection = new DashboardConnection(this.connectionOptions);
    this.unsubscribe = this.connection.subscribe((s) => {
      this.state = s;
      this.syncHello();
    });
    this.connection.start();
  }

  override disconnectedCallback(): void {
    super.disconnectedCallback();
    this.unsubscribe?.();
    this.unsubscribe = null;
    this.connection?.stop();
  }

  /** Send a control through the connection; false while disconnected. */
  send(control: ClientControl): boolean {
    return this.connection?.send(control) ?? false;
  }

  private syncHello(): void {
    const hello = this.state.hello;
    if (!hello) return;
    if (hello.theme_url && hello.theme_url !== this.loadedTheme) {
      this.loadedTheme = hello.theme_url;
      const link = document.createElement("link");
      link.rel = "stylesheet";
      link.href = hello.theme_url;
      link.dataset.byTheme = "app";
      document.head.querySelector('link[data-by-theme="app"]')?.remove();
      document.head.append(link);
    }
    for (const url of hello.panels) {
      if (this.loadedPanels.has(url)) continue;
      this.loadedPanels.add(url);
      void this.loadPanelModule(url);
    }
  }

  private async loadPanelModule(url: string): Promise<void> {
    let mod: Record<string, unknown>;
    try {
      mod = await this.moduleLoader(url);
    } catch (err) {
      // Keep the URL in `loadedPanels` so a failing module is not retried on every snapshot.
      console.error(`BONE-YARD: failed to load panel module ${url}`, err);
      this.panelErrors.add(url);
      this.requestUpdate();
      return;
    }
    if (this.panelErrors.delete(url)) this.requestUpdate();
    const decls = Array.isArray(mod.panels) ? (mod.panels as PanelDeclaration[]) : [];
    for (const d of decls) {
      if (typeof d?.tag !== "string" || !TAG_RE.test(d.tag)) continue;
      const slot: PanelSlot = d.slot === "left" || d.slot === "header" ? d.slot : "right";
      this.panelElements.push({ el: document.createElement(d.tag) as AppPanelElement, slot });
    }
    this.requestUpdate();
  }

  /** Move keyboard focus to the main region from the skip link. */
  private focusMain(event: Event): void {
    event.preventDefault();
    this.renderRoot.querySelector<HTMLElement>("main")?.focus();
  }

  private reload(): void {
    globalThis.location?.reload();
  }

  /** App view-model failure: the hub keeps the last good `app` subtree and flags it. */
  private appErrorBanner() {
    if (this.state.view?.app_error !== true) return nothing;
    return html`<div class="error-banner" role="alert" data-testid="app-panel-error">
      <span>App panel error: the app view could not be updated; showing the last good data.</span>
      <button type="button" data-testid="app-panel-reload" @click=${() => this.reload()}>
        Reload
      </button>
    </div>`;
  }

  /** Failed panel module loads (13.5): stay visible until a reload; no automatic retry. */
  private panelErrorBanner() {
    if (this.panelErrors.size === 0) return nothing;
    return html`<div class="error-banner" role="alert" data-testid="panel-load-error">
      <span>
        Failed to load app panel module${this.panelErrors.size === 1 ? "" : "s"}:
        ${[...this.panelErrors].join(", ")}
      </span>
      <button type="button" data-testid="panel-load-reload" @click=${() => this.reload()}>
        Reload
      </button>
    </div>`;
  }

  private panelsFor(slot: PanelSlot) {
    const s = this.state;
    return this.panelElements
      .filter((p) => p.slot === slot)
      .map(({ el }) => {
        el.view = s.view?.app ?? {};
        el.fullView = s.view;
        el.live = s.live;
        el.connected = s.connection === "connected";
        el.send = (c) => this.send(c);
        return el;
      });
  }

  override render() {
    const s = this.state;
    const hello = s.hello;
    const connected = s.connection === "connected";
    const send = (c: ClientControl) => this.send(c);
    // The E-Stop bar and banners sit in the fixed header so they are visible without
    // scrolling on every view, in both Run_Modes (25.6).
    return html`
      <header>
        <a
          class="skip-link"
          href="#main-content"
          data-testid="skip-to-content"
          @click=${(e: Event) => this.focusMain(e)}
          >Skip to content</a
        >
        <div class="titlebar">
          <span class="app-name">${hello?.app ?? "BONE-YARD"}</span>
          ${hello ? html`<span class="run-mode" data-testid="run-mode">${hello.run_mode}</span>` : nothing}
        </div>
        <by-banner
          .runMode=${hello?.run_mode ?? null}
          .connection=${s.connection}
          .agentMode=${s.engineStatus?.agent_mode ?? null}
          .llmProvider=${s.engineStatus?.llm_provider ?? null}
          .llmModel=${s.engineStatus?.llm_model ?? null}
        ></by-banner>
        ${this.appErrorBanner()}
        ${this.panelErrorBanner()}
        <by-estop-bar
          .view=${s.view}
          .connected=${connected}
          .send=${send}
          .lastResult=${s.lastControlResult}
        ></by-estop-bar>
        ${hello?.run_mode === "SIM"
          ? html`<button
                class="controls-toggle"
                type="button"
                data-testid="controls-toggle"
                aria-expanded=${this.controlsOpen ? "true" : "false"}
                aria-controls="controls-drawer"
                @click=${() => (this.controlsOpen = !this.controlsOpen)}
              >
                ${this.controlsOpen ? "Hide controls" : "Show controls"}
              </button>
              <div
                class="controls-drawer ${this.controlsOpen ? "open" : ""}"
                id="controls-drawer"
                data-testid="controls-drawer"
              >
                <by-judge-bar
                  .runMode=${hello.run_mode}
                  .view=${s.view}
                  .connected=${s.connection === "connected"}
                  .send=${(c: ClientControl) => this.send(c)}
                  .controlLabels=${hello.control_labels ?? {}}
                  .lastResult=${s.lastControlResult}
                  .demoScenarios=${s.demoScenarios}
                  .scenarioStatus=${s.scenarioStatus}
                ></by-judge-bar>
              </div>`
          : nothing}
        ${this.panelsFor("header")}
      </header>
      <main id="main-content" tabindex="-1">
        <section aria-label="Map">
          <h2>Map</h2>
          <by-grid-map .view=${s.view} .live=${s.live}></by-grid-map>
          <by-recovery-pending
            .view=${s.view}
            .connected=${connected}
            .send=${send}
            .lastResult=${s.lastControlResult}
          ></by-recovery-pending>
          <h2>Incidents</h2>
          <by-incident-controls
            .view=${s.view}
            .connected=${connected}
            .send=${send}
            .lastResult=${s.lastControlResult}
          ></by-incident-controls>
          ${this.panelsFor("left")}
        </section>
        <section aria-label="Reasoning trace">
          <h2>Foreman trace</h2>
          <by-trace-pane .entries=${s.trace} .live=${s.live}></by-trace-pane>
          ${this.panelsFor("right")}
        </section>
      </main>
    `;
  }
}

if (!customElements.get("by-dashboard")) customElements.define("by-dashboard", ByDashboard);

declare global {
  interface HTMLElementTagNameMap {
    "by-dashboard": ByDashboard;
  }
}
