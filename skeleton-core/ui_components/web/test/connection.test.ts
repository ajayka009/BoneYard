import { describe, expect, it } from "vitest";
import {
  DashboardConnection,
  browserSessionId,
  RECONNECT_MAX_MS,
  reconnectDelay,
  type SocketLike,
  type TimerApi,
} from "../src/connection.js";

class FakeTimers implements TimerApi {
  t = 0;
  private next = 1;
  private pending = new Map<number, { at: number; fn: () => void }>();
  setTimeout(fn: () => void, ms: number): unknown {
    const id = this.next++;
    this.pending.set(id, { at: this.t + ms, fn });
    return id;
  }
  clearTimeout(h: unknown): void {
    this.pending.delete(h as number);
  }
  now(): number {
    return this.t;
  }
  advance(ms: number): void {
    const end = this.t + ms;
    for (;;) {
      const due = [...this.pending.entries()]
        .filter(([, p]) => p.at <= end)
        .sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      this.pending.delete(due[0]);
      this.t = due[1].at;
      due[1].fn();
    }
    this.t = end;
  }
}

class FakeSocket implements SocketLike {
  readyState = 0;
  sent: string[] = [];
  onopen: ((ev: unknown) => void) | null = null;
  onclose: ((ev: unknown) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  send(d: string) {
    this.sent.push(d);
  }
  close() {
    this.readyState = 3;
  }
  open() {
    this.readyState = 1;
    this.onopen?.({});
  }
  drop() {
    this.readyState = 3;
    this.onclose?.({});
  }
  receive(msg: object) {
    this.onmessage?.({ data: JSON.stringify(msg) });
  }
}

function setup(token?: string) {
  const timers = new FakeTimers();
  const sockets: FakeSocket[] = [];
  const conn = new DashboardConnection({
    url: "ws://test/ws",
    token,
    timers,
    socketFactory: () => {
      const s = new FakeSocket();
      sockets.push(s);
      return s;
    },
  });
  return { timers, sockets, conn };
}

describe("reconnectDelay", () => {
  it("retries after 2 s, then 4 s, and never waits more than 5 s", () => {
    expect([1, 2, 3, 10].map(reconnectDelay)).toEqual([2000, 4000, 5000, 5000]);
    expect(reconnectDelay(100)).toBeLessThanOrEqual(RECONNECT_MAX_MS);
  });
});

describe("DashboardConnection", () => {
  it("sends the auth handshake first when a token is configured", () => {
    const { sockets, conn } = setup("x".repeat(32));
    conn.start();
    sockets[0].open();
    expect(JSON.parse(sockets[0].sent[0])).toEqual({ type: "auth", token: "x".repeat(32) });
  });

  it("reports disconnected at once, refuses controls, and reconnects within 5 s", () => {
    const { timers, sockets, conn } = setup();
    conn.start();
    sockets[0].open();
    expect(conn.send({ type: "fleet.halt_all" })).toBe(true);
    sockets[0].drop();
    expect(conn.state.connection).toBe("disconnected");
    expect(conn.send({ type: "fleet.halt_all" })).toBe(false);
    timers.advance(2000);
    expect(sockets).toHaveLength(2);
    sockets[1].drop(); // failed attempt
    timers.advance(4000);
    expect(sockets).toHaveLength(3);
    sockets[2].drop();
    timers.advance(5000);
    expect(sockets).toHaveLength(4);
    sockets[3].open();
    expect(conn.state.connection).toBe("connected");
  });

  it("treats a silent socket as lost within 5 s", () => {
    const { timers, sockets, conn } = setup();
    conn.start();
    sockets[0].open();
    for (let i = 0; i < 5; i++) {
      timers.advance(1000);
      sockets[0].receive({ type: "tick", now: i, values: {} });
    }
    expect(conn.state.connection).toBe("connected");
    timers.advance(5000);
    expect(conn.state.connection).toBe("disconnected");
  });

  it("applies server messages and ignores unknown frames", () => {
    const { sockets, conn } = setup();
    conn.start();
    sockets[0].open();
    sockets[0].receive({ type: "tick", now: 42, values: {} });
    sockets[0].onmessage?.({ data: "not json" });
    sockets[0].receive({ type: "bogus" });
    expect(conn.state.now).toBe(42);
  });
});


describe("session key", () => {
  it("adds the per-tab key to the WebSocket URL", () => {
    const urls: string[] = [];
    const conn = new DashboardConnection({
      url: "ws://test/ws",
      sessionId: "tab-1",
      timers: new FakeTimers(),
      socketFactory: (u) => { urls.push(u); return new FakeSocket(); },
    });
    conn.start();
    expect(urls[0]).toBe("ws://test/ws?session=tab-1");
  });

  it("reuses a stored key and creates one when empty", () => {
    const data = new Map<string, string>();
    const storage = {
      getItem: (k: string) => data.get(k) ?? null,
      setItem: (k: string, v: string) => void data.set(k, v),
    } as unknown as Storage;
    const first = browserSessionId(storage);
    expect(browserSessionId(storage)).toBe(first);
    expect(data.get("boneyard.session")).toBe(first);
  });
});
