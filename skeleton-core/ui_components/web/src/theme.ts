import { css } from "lit";

// Core theme hooks. App theme CSS (loaded from `hello.theme_url`) overrides these custom
// properties on `:root`; they inherit into every component's shadow root (13.5).
export const themeTokens = css`
  :host {
    --_bg: var(--by-bg, #10141a);
    --_panel: var(--by-panel, #161b22);
    --_fg: var(--by-fg, #e6e9ef);
    --_muted: var(--by-muted, #8b949e);
    --_ok: var(--by-ok, #2ea043);
    --_warn: var(--by-warn, #d29922);
    --_fail: var(--by-fail, #f85149);
    --_edge: var(--by-edge, #3d4450);
    --_accent: var(--by-accent, #58a6ff);
    color: var(--_fg);
    font-family: var(--by-font, system-ui, sans-serif);
  }
  .not-live {
    opacity: 0.55;
  }
  .not-live-tag {
    color: var(--_warn);
    font-size: 0.75rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }
`;
