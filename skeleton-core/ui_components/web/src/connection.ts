// Dashboard WebSocket client (Requirements 13.7, 13.8, 11.9).
//
// - Talks only to the Core_Engine `/ws` endpoint; never to the Broker.
// - On close or error it reports `disconnected` at once and reconnects: first retry after 2 s,
//   then 4 s, then every 5 s (never longer than 5 s between attempts).
// - Liveness watchdog: the server sends a `tick` every second, so if no message arrives for
//   `staleAfterMs` (default 4.5 s) the socket is treated as lost. The disconnected indicator
//   therefore appears within 5 s even when the TCP connection hangs without closing.
// - `send()` refuses controls while not connected; components also disable controls then.

import { reduceMessage, initialState, withConnection, type DashboardState } from "./store.js";
import { decodeServerMessage, type ClientControl } from "./protocol.js";

export const RECONNECT_BASE_MS = 2000;
export const RECONNECT_MAX_MS = 5000;
export const STALE_AFTER_MS = 4500;
export const WATCHDOG_CHECK_MS = 250;

/** Delay before reconnect attempt `attempt` (1-based): 2 s, 4 s, then 5 s. */
export function reconnectDelay(attempt: number): number {
  return Math.min(RECONNECT_BASE_MS * 2 ** Math.max(0, attempt - 1), RECONNECT_MAX_MS);
}

/** Minimal WebSocket surface used here, so tests can pass a fake. */
export interface SocketLike {
  readonly readyState: number;
  onopen: ((ev: unknown) => void) | null;
  onclose: ((ev: unknown) => void) | null;
  onerror: ((ev: unknown) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  send(data: string): void;
  close(): void;
}

export type SocketFactory = (url: string) => SocketLike;

export interface TimerApi {
  setTimeout(fn: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
  now(): number;
}

const defaultTimers: TimerApi = {
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: (h) => globalThis.clearTimeout(h as ReturnType<typeof setTimeout>),
  now: () => Date.now(),
};

export interface ConnectionOptions {
  url?: string;
  /** HARDWARE-mode operator token, sent as the `auth` handshake right after open (11.6). */
  token?: string;
  socketFactory?: SocketFactory;
  timers?: TimerApi;
  staleAfterMs?: number;
  /** Per-tab key so the hosted demo resets a new browser session but not a reconnect. */
  sessionId?: string;
}

const OPEN = 1;

export function defaultWsUrl(loc: Pick<Location, "protocol" | "host"> = location): string {
  const scheme = loc.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${loc.host}/ws`;
}

export type StateListener = (state: DashboardState) => void;

export class DashboardConnection {
  private readonly url: string;
  private readonly token: string | undefined;
  private readonly sessionId: string | undefined;
  private readonly factory: SocketFactory;
  private readonly timers: TimerApi;
  private readonly staleAfterMs: number;
  private socket: SocketLike | null = null;
  private attempt = 0;
  private reconnectTimer: unknown = null;
  private watchdogTimer: unknown = null;
  private lastMessageAt = 0;
  private stopped = true;
  private listeners = new Set<StateListener>();
  private _state: DashboardState = initialState();

  constructor(opts: ConnectionOptions = {}) {
    this.url = opts.url ?? defaultWsUrl();
    this.token = opts.token;
    this.sessionId = opts.sessionId;
    this.factory = opts.socketFactory ?? ((u) => new WebSocket(u) as unknown as SocketLike);
    this.timers = opts.timers ?? defaultTimers;
    this.staleAfterMs = opts.staleAfterMs ?? STALE_AFTER_MS;
  }

  get state(): DashboardState {
    return this._state;
  }

  get connected(): boolean {
    return this._state.connection === "connected";
  }

  subscribe(fn: StateListener): () => void {
    this.listeners.add(fn);
    fn(this._state);
    return () => this.listeners.delete(fn);
  }

  start(): void {
    if (!this.stopped) return;
    this.stopped = false;
    this.open();
  }

  stop(): void {
    this.stopped = true;
    this.clearTimers();
    const s = this.socket;
    this.socket = null;
    if (s) {
      s.onopen = s.onclose = s.onerror = null;
      s.onmessage = null;
      s.close();
    }
    this.setState(withConnection(this._state, "disconnected"));
  }

  /** Send one control. Returns false (and sends nothing) while not connected. */
  send(control: ClientControl): boolean {
    const s = this.socket;
    if (!this.connected || s === null || s.readyState !== OPEN) return false;
    s.send(JSON.stringify(control));
    return true;
  }

  private setState(next: DashboardState): void {
    if (next === this._state) return;
    this._state = next;
    for (const fn of this.listeners) fn(next);
  }

  private clearTimers(): void {
    if (this.reconnectTimer !== null) this.timers.clearTimeout(this.reconnectTimer);
    if (this.watchdogTimer !== null) this.timers.clearTimeout(this.watchdogTimer);
    this.reconnectTimer = null;
    this.watchdogTimer = null;
  }

  private open(): void {
    if (this.stopped) return;
    this.setState(withConnection(this._state, this.attempt === 0 ? "connecting" : "disconnected"));
    let s: SocketLike;
    try {
      s = this.factory(this.connectUrl());
    } catch {
      this.lost();
      return;
    }
    this.socket = s;
    s.onopen = () => {
      if (this.socket !== s) return;
      this.attempt = 0;
      if (this.token !== undefined) s.send(JSON.stringify({ type: "auth", token: this.token }));
      this.lastMessageAt = this.timers.now();
      this.setState(withConnection(this._state, "connected"));
      this.armWatchdog();
    };
    s.onmessage = (ev) => {
      if (this.socket !== s) return;
      this.lastMessageAt = this.timers.now();
      const msg = typeof ev.data === "string" ? decodeServerMessage(ev.data) : null;
      if (msg !== null) this.setState(reduceMessage(this._state, msg));
    };
    s.onclose = () => {
      if (this.socket === s) this.lost();
    };
    s.onerror = () => {
      if (this.socket === s) this.lost();
    };
  }

  private connectUrl(): string {
    if (!this.sessionId) return this.url;
    const url = new URL(this.url);
    url.searchParams.set("session", this.sessionId);
    return url.toString();
  }

  private armWatchdog(): void {
    if (this.watchdogTimer !== null) this.timers.clearTimeout(this.watchdogTimer);
    this.watchdogTimer = this.timers.setTimeout(() => {
      this.watchdogTimer = null;
      if (!this.connected) return;
      const idle = this.timers.now() - this.lastMessageAt;
      if (idle >= this.staleAfterMs) this.lost();
      else this.armWatchdog();
    }, WATCHDOG_CHECK_MS); // detection by staleAfterMs + 250 ms, under 5 s at the default
  }

  private lost(): void {
    const s = this.socket;
    this.socket = null;
    if (s) {
      s.onopen = s.onclose = s.onerror = null;
      s.onmessage = null;
      try {
        s.close();
      } catch {
        /* already closed */
      }
    }
    this.clearTimers();
    this.setState(withConnection(this._state, "disconnected"));
    if (this.stopped) return;
    this.attempt += 1;
    this.reconnectTimer = this.timers.setTimeout(() => {
      this.reconnectTimer = null;
      this.open();
    }, reconnectDelay(this.attempt));
  }
}

/** Per-tab key: a new tab starts a fresh simulation; a reload keeps the same one. */
export function browserSessionId(storage?: Storage): string {
  try {
    const store = storage ?? globalThis.sessionStorage;
    const key = "boneyard.session";
    let id = store.getItem(key);
    if (!id) {
      id =
        globalThis.crypto?.randomUUID?.() ??
        `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
      store.setItem(key, id);
    }
    return id;
  } catch {
    return `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  }
}
