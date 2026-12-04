"""Dashboard server tests (task 10.3): rate limiter, staged control handling, and the `/ws`
endpoint through FastAPI's in-process TestClient (no real sockets)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, SecretStr

from boneyard_testkit.fake_clock import FakeClock
from core_engine.actions.models import ReasonCode
from core_engine.agent.fallback import AgentMode, EngineStatus, ModeReason
from core_engine.agent.graph import TraceItem
from core_engine.settings import AppId, BoneyardSettings, RunMode
from core_engine.world_state.graph import WorldStateGraph
from ui_components.hub import DashboardHub, HubConfig
from ui_components.protocol import ControlResultMessage, TraceResetMessage
from ui_components.ratelimit import SessionRateLimiter
from ui_components.server import (
    ControlOutcome,
    ControlPipeline,
    ControlSession,
    SessionState,
    create_dashboard_app,
)

TOKEN = "t" * 40
ALIASES = {"unit1": "Loco-01", "unit2": "Loco-02"}


# --- SessionRateLimiter --------------------------------------------------------------------


def test_rate_limiter_sliding_window_and_estop_exemption() -> None:
    rl = SessionRateLimiter(3)
    assert [rl.admit("s", "sim.reset", 0.0) for _ in range(3)] == [True] * 3
    assert rl.admit("s", "sim.reset", 0.5) is False  # 3 counted in (now-1, now]
    assert rl.admit("s", "unit.halt", 0.5) is True  # E_Stop never limited
    assert rl.admit("s", "fleet.halt_all", 0.5) is True
    assert rl.admit("other", "sim.reset", 0.5) is True  # per session
    # At t=1.0 the messages at 0 have left the window (only t > 0.0 counts).
    assert rl.admit("s", None, 1.0) is True
    assert rl.admit("s", "auth", 1.2) is True
    # The rate-limited message at 0.5 still counts: 0.5, 1.0, 1.2 are in (0.3, 1.3].
    assert rl.admit("s", "auth", 1.3) is False


def test_rate_limiter_exact_counting_matches_definition() -> None:
    limit = 2
    rl = SessionRateLimiter(limit)
    times = [0.0, 0.2, 0.4, 1.1, 1.3, 2.5, 2.6, 2.65]
    sent: list[float] = []
    for t in times:
        expected_limited = sum(1 for s in sent if s > t - 1.0) >= limit
        assert rl.admit("s", "op.clear_obstacle", t) is (not expected_limited)
        sent.append(t)  # every non-E_Stop message counts, limited or not


def test_rate_limiter_rejects_bad_limit() -> None:
    for bad in (0, 101, True):
        with pytest.raises(ValueError):
            SessionRateLimiter(bad)  # type: ignore[arg-type]


# --- ControlPipeline -----------------------------------------------------------------------


def _pipeline(mode: RunMode, limit: int = 100) -> ControlPipeline:
    return ControlPipeline(
        run_mode=mode,
        operator_token=SecretStr(TOKEN) if mode is RunMode.HARDWARE else None,
        limiter=SessionRateLimiter(limit),
        clock=FakeClock(),
    )


def _code(p: ControlPipeline, msg: Any, state: SessionState | None = None) -> ReasonCode | None:
    frame = msg if isinstance(msg, str) else json.dumps(msg)
    s = p.screen(frame, state or SessionState("s"))
    return None if s.result is None else s.result.reason_code


def test_pipeline_stage1_not_allowed_cases() -> None:
    p = _pipeline(RunMode.SIM)
    for bad in ("not json", "[1,2]", '{"x":1}', '{"type":5}', '{"type":"op.unknown"}',
                '{"type":"unit.halt","level":NaN}', "x" * 9000):
        assert _code(p, bad) is ReasonCode.NOT_ALLOWED, bad
    assert p.screen(b"\x00", SessionState("s")).result.reason_code is ReasonCode.NOT_ALLOWED


def test_pipeline_sim_mode_allows_sim_and_operator_controls() -> None:
    p = _pipeline(RunMode.SIM)
    s = p.screen(json.dumps({"type": "sim.set_battery", "unit_id": "unit1", "level": 50}),
                 SessionState("s"))
    assert s.result is None and s.control is not None and s.control_type == "sim.set_battery"
    assert _code(p, {"type": "unit.halt", "unit_id": "unit2"}) is None
    assert _code(p, {"type": "sim.set_battery", "unit_id": "unit1", "level": 101}) \
        is ReasonCode.BAD_ARGUMENT
    assert _code(p, {"type": "unit.release", "unit_id": "unit9"}) is ReasonCode.BAD_ARGUMENT


def test_pipeline_hardware_sim_disabled_and_auth() -> None:
    p = _pipeline(RunMode.HARDWARE)
    st = SessionState("s")
    assert _code(p, {"type": "sim.reset"}, st) is ReasonCode.SIM_DISABLED
    # E_Stop controls still need the token in HARDWARE (25.7).
    assert _code(p, {"type": "unit.halt", "unit_id": "unit1"}, st) is ReasonCode.UNAUTHORIZED
    bad = p.screen(json.dumps({"type": "auth", "token": "wrong"}), st)
    assert bad.result.reason_code is ReasonCode.UNAUTHORIZED and not st.authenticated
    assert bad.result.control == {"type": "auth", "token": "<redacted>"}
    ok = p.screen(json.dumps({"type": "auth", "token": TOKEN}), st)
    assert ok.result.accepted and st.authenticated
    assert TOKEN not in ok.result.model_dump_json()
    assert _code(p, {"type": "unit.halt", "unit_id": "unit1"}, st) is None
    assert _code(p, {"type": "sim.reset"}, st) is ReasonCode.SIM_DISABLED
    # A later wrong token drops the authentication.
    p.screen(json.dumps({"type": "auth", "token": "x" * 40}), st)
    assert _code(p, {"type": "fleet.release_all"}, st) is ReasonCode.UNAUTHORIZED


def test_pipeline_rate_limit_counts_rejected_but_not_estop() -> None:
    p = _pipeline(RunMode.SIM, limit=2)
    st = SessionState("s")
    assert _code(p, "garbage", st) is ReasonCode.NOT_ALLOWED  # counted
    assert _code(p, {"type": "auth", "token": "x"}, st) is ReasonCode.ACCEPTED  # counted
    assert _code(p, {"type": "sim.reset"}, st) is ReasonCode.RATE_LIMITED
    assert _code(p, {"type": "fleet.halt_all"}, st) is None
    assert _code(p, {"type": "unit.halt", "unit_id": "unit1"}, st) is None


# --- /ws endpoint --------------------------------------------------------------------------


class RecordingHandler:
    def __init__(self, delay: dict[str, float] | None = None,
                 outcome: ControlOutcome | None = None) -> None:
        self.calls: list[tuple[BaseModel, ControlSession]] = []
        self.delay = delay or {}
        self.outcome = outcome

    async def handle(self, control: BaseModel, session: ControlSession) -> ControlOutcome:
        self.calls.append((control, session))
        d = self.delay.get(control.type)  # type: ignore[attr-defined]
        if d:
            await asyncio.sleep(d)
        if control.type == "sim.kill_unit":  # type: ignore[attr-defined]
            raise RuntimeError("boom")
        return self.outcome or ControlOutcome(True, ReasonCode.ACCEPTED, f"{control.type} done")  # type: ignore[attr-defined]


def _client(mode: RunMode, handler: Any, *, limit: int = 10, web_dist: Path | None = None,
            app_ui_dist: Path | None = None, reset_on_connect: bool = False,
            on_session_start: Any = None) -> TestClient:
    kw: dict[str, Any] = {"RUN_MODE": mode, "APP": AppId.APP1, "CONTROL_RATE_LIMIT": limit,
                          "BROKER_USER": "core", "BROKER_PASSWORD": SecretStr("broker-secret-pw")}
    if mode is RunMode.HARDWARE:
        kw["OPERATOR_TOKEN"] = SecretStr(TOKEN)
    settings = BoneyardSettings(**kw)
    clock = FakeClock()
    hub = DashboardHub(
        WorldStateGraph(clock), clock,
        HubConfig(app="TestApp", run_mode=mode, aliases=ALIASES),
        engine_status=EngineStatus(AgentMode.LLM, ModeReason.LLM_CONFIGURED, 0.0),
    )
    app = create_dashboard_app(settings=settings, hub=hub, handler=handler, clock=clock,
                               web_dist=web_dist, app_ui_dist=app_ui_dist,
                               reset_on_connect=reset_on_connect,
                               on_session_start=on_session_start)
    return TestClient(app)


def _until(ws: Any, kind: str) -> dict[str, Any]:
    for _ in range(50):
        msg = ws.receive_json()
        if msg["type"] == kind:
            return msg
    raise AssertionError(f"no {kind} message")


def test_ws_connect_sends_hello_and_snapshot_without_secrets() -> None:
    with _client(RunMode.SIM, RecordingHandler()) as c, c.websocket_connect("/ws") as ws:
        hello = ws.receive_json()
        snap = ws.receive_json()
        assert hello["type"] == "hello" and hello["run_mode"] == "SIM"
        assert snap["type"] == "snapshot" and "engine_status" in snap
        blob = json.dumps([hello, snap])
        assert "broker-secret-pw" not in blob and "core" not in json.dumps(hello["aliases"])


def test_ws_dispatches_valid_control_and_echoes_result() -> None:
    h = RecordingHandler()
    with _client(RunMode.SIM, h) as c, c.websocket_connect("/ws") as ws:
        ws.send_json({"type": "sim.trigger_alert", "trigger": "LONG"})
        r = _until(ws, "control_result")
        ControlResultMessage.model_validate(r)
        assert r["accepted"] and r["reason_code"] == "ACCEPTED"
        assert r["control"] == {"type": "sim.trigger_alert", "trigger": "LONG"}
        assert len(h.calls) == 1 and h.calls[0][1].run_mode is RunMode.SIM
        ws.send_text("{bad")
        r = _until(ws, "control_result")
        assert r["reason_code"] == "NOT_ALLOWED" and r["control"] is None
        ws.send_json({"type": "sim.kill_unit", "unit_id": "unit1"})  # handler raises
        r = _until(ws, "control_result")
        assert not r["accepted"] and r["reason_code"] == "GATE_ERROR"
    assert len(h.calls) == 2


def test_ws_handler_rejection_is_returned() -> None:
    h = RecordingHandler(outcome=ControlOutcome(False, ReasonCode.BAD_ARGUMENT, "unit1 has no Halt_Latch set"))
    with _client(RunMode.SIM, h) as c, c.websocket_connect("/ws") as ws:
        ws.send_json({"type": "unit.release", "unit_id": "unit1"})
        r = _until(ws, "control_result")
        assert r["reason_code"] == "BAD_ARGUMENT" and r["message"] == "unit1 has no Halt_Latch set"


def test_ws_hardware_requires_token_and_rejects_sim_controls() -> None:
    h = RecordingHandler()
    with _client(RunMode.HARDWARE, h) as c, c.websocket_connect("/ws") as ws:
        ws.send_json({"type": "unit.halt", "unit_id": "unit1"})
        assert _until(ws, "control_result")["reason_code"] == "UNAUTHORIZED"
        ws.send_json({"type": "auth", "token": TOKEN})
        r = _until(ws, "control_result")
        assert r["accepted"] and r["control"]["token"] == "<redacted>"
        ws.send_json({"type": "sim.place_obstacle", "edge_id": "B2_C2"})
        assert _until(ws, "control_result")["reason_code"] == "SIM_DISABLED"
        ws.send_json({"type": "unit.halt", "unit_id": "unit1"})
        assert _until(ws, "control_result")["accepted"]
    assert [ctl.type for ctl, _ in h.calls] == ["unit.halt"]  # type: ignore[attr-defined]
    assert h.calls[0][1].authenticated
    # A new session starts unauthenticated.
    with _client(RunMode.HARDWARE, h) as c, c.websocket_connect("/ws") as ws:
        ws.send_json({"type": "op.clear_obstacle", "edge_id": "B2_C2"})
        assert _until(ws, "control_result")["reason_code"] == "UNAUTHORIZED"


def test_ws_rate_limit_spares_estop() -> None:
    h = RecordingHandler()
    with _client(RunMode.SIM, h, limit=2) as c, c.websocket_connect("/ws") as ws:
        codes = []
        for _ in range(3):
            ws.send_json({"type": "sim.reset"})
            codes.append(_until(ws, "control_result")["reason_code"])
        assert codes == ["ACCEPTED", "ACCEPTED", "RATE_LIMITED"]
        ws.send_json({"type": "fleet.halt_all"})
        assert _until(ws, "control_result")["accepted"]
    assert [ctl.type for ctl, _ in h.calls] == ["sim.reset", "sim.reset", "fleet.halt_all"]  # type: ignore[attr-defined]


def test_ws_estop_not_delayed_by_slow_control() -> None:
    h = RecordingHandler(delay={"sim.reset": 0.5})
    with _client(RunMode.SIM, h) as c, c.websocket_connect("/ws") as ws:
        ws.send_json({"type": "sim.reset"})
        ws.send_json({"type": "unit.halt", "unit_id": "unit2"})
        first = _until(ws, "control_result")
        second = _until(ws, "control_result")
        assert first["control"]["type"] == "unit.halt"
        assert second["control"]["type"] == "sim.reset"


def test_static_mounts(tmp_path: Path) -> None:
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<by-dashboard></by-dashboard>")
    (web / "boneyard-ui.js").write_text("export {};")
    app_ui = tmp_path / "app"
    app_ui.mkdir()
    (app_ui / "theme.css").write_text(":root{}")
    with _client(RunMode.SIM, RecordingHandler(), web_dist=web, app_ui_dist=app_ui) as c:
        assert "by-dashboard" in c.get("/").text
        assert c.get("/boneyard-ui.js").status_code == 200
        assert c.get("/app/theme.css").text == ":root{}"
        assert c.get("/app/missing.js").status_code == 404
        with c.websocket_connect("/ws") as ws:  # /ws still reachable with "/" mounted
            assert ws.receive_json()["type"] == "hello"


def test_static_cache_control_no_store_for_html_js_css(tmp_path: Path) -> None:
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<by-dashboard></by-dashboard>")
    (web / "boneyard-ui.js").write_text("export {};")
    (web / "logo.png").write_bytes(b"\x89PNG\r\n")
    app_ui = tmp_path / "app"
    app_ui.mkdir()
    (app_ui / "panels.js").write_text("export const panels = [];")
    (app_ui / "theme.css").write_text(":root{}")
    with _client(RunMode.SIM, RecordingHandler(), web_dist=web, app_ui_dist=app_ui) as c:
        for path in ("/", "/index.html", "/boneyard-ui.js", "/app/panels.js", "/app/theme.css"):
            response = c.get(path)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
        assert "cache-control" not in c.get("/logo.png").headers


def test_ws_reset_on_connect_only_for_a_new_browser_session() -> None:
    calls: list[str] = []

    async def reset() -> None:
        calls.append("reset")

    with _client(RunMode.SIM, RecordingHandler(), reset_on_connect=True,
                 on_session_start=reset) as c:
        with c.websocket_connect("/ws?session=tab-1") as ws:
            assert ws.receive_json()["type"] == "hello"
        assert calls == ["reset"]
        with c.websocket_connect("/ws?session=tab-1") as ws:
            assert ws.receive_json()["type"] == "hello"
        assert calls == ["reset"]
        with c.websocket_connect("/ws?session=tab-2") as ws:
            assert ws.receive_json()["type"] == "hello"
        assert calls == ["reset", "reset"]


def test_ws_without_reset_on_connect_does_not_reset() -> None:
    h = RecordingHandler()
    with _client(RunMode.SIM, h) as c, c.websocket_connect("/ws?session=tab-1") as ws:
        assert ws.receive_json()["type"] == "hello"
    assert h.calls == []


def test_hub_clear_trace_broadcasts_trace_reset_and_empties_buffer() -> None:
    clock = FakeClock()
    hub = DashboardHub(
        WorldStateGraph(clock), clock,
        HubConfig(app="TestApp", run_mode=RunMode.SIM, aliases=ALIASES),
        engine_status=EngineStatus(AgentMode.LLM, ModeReason.LLM_CONFIGURED, 0.0),
    )
    hub.trace_sink(TraceItem("model_text", 0.0, None, {"text": "before"}))
    session = hub.connect("s1")
    session.drain()  # hello, snapshot, and the replayed trace entry

    hub.clear_trace()

    assert hub.trace_buffer == ()
    (reset,) = session.drain()
    assert isinstance(reset, TraceResetMessage)
    assert reset.model_dump() == {"type": "trace_reset"}
    # The sequence counter continues, so post-reset entries keep increasing seq values.
    hub.trace_sink(TraceItem("model_text", 1.0, None, {"text": "after"}))
    assert [entry.seq for entry in hub.trace_buffer] == [2]
