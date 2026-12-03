"""Dashboard server: FastAPI app with the `/ws` WebSocket endpoint and the static mounts
(design "Dashboard server and ui_components"; Requirements 11.6, 11.7, 11.9, 13.4, 13.5, 13.7,
13.9, 24.9, 25.7, 25.13, 25.14, 26.12, 26.13).

Each WebSocket connection is one Dashboard session. On connect the server registers the session
with the `DashboardHub`, which queues `hello`, the full `snapshot` (with the current
`engine_status`), and the trace replay (13.7); the server then drains the session queue to the
socket. Every client message goes through the staged control handling of `ControlPipeline`:

0. Rate limit (26.12, 26.13): every message except `unit.halt` / `fleet.halt_all` is counted
   in the session's sliding 1 s window; over the limit -> `RATE_LIMITED`.
1. Allow-list and authentication: not a JSON object, no string `type`, or an unknown `type`
   -> `NOT_ALLOWED`; a `sim.*` control in HARDWARE -> `SIM_DISABLED` (11.5); a control from a
   session that has not presented the operator token in HARDWARE -> `UNAUTHORIZED` (11.6). The
   E_Stop controls are still authenticated here (25.7). The `auth` handshake checks the token
   with `hmac.compare_digest`.
2. Argument parsing with the control's Pydantic model -> `BAD_ARGUMENT` naming the argument.

A control that passes all stages goes to the `ControlHandler` (implemented by
`core_engine.operator.controls.ControlService`, task 11.1), which runs the state-dependent
validation and the effect. Every answer is a `control_result` echoing the received control,
sent to the sending session only (13.9). A rejection at any stage executes nothing.

E_Stop controls are dispatched at once on their own task, so an earlier slow control of the same
session (for example a 2 s Judge reset) never delays a `HALT` (25.1). Other controls of a
session are handled one at a time in arrival order.

Secrets: the operator token is compared in constant time and never logged or echoed; the echo of
any message replaces a top-level `token` field. The Dashboard never receives Broker credentials
(11.9): no server message carries them, and the browser talks only to this endpoint.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

import structlog
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, SecretStr
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from core_engine.actions.models import ReasonCode
from core_engine.clock import Clock
from core_engine.settings import BoneyardSettings, RunMode
from ui_components.hub import DashboardHub
from ui_components.protocol import (
    AUTH_TYPE,
    CONTROL_TYPES,
    E_STOP_CONTROLS,
    SIM_CONTROLS,
    ControlArgumentError,
    ControlResultMessage,
    ScenarioStatusPayload,
    is_allowed,
    message_type,
    parse_control,
)
from ui_components.ratelimit import SessionRateLimiter

__all__ = [
    "DEFAULT_WEB_DIST",
    "MAX_MESSAGE_BYTES",
    "ControlHandler",
    "ControlOutcome",
    "ControlPipeline",
    "ControlSession",
    "DashboardServer",
    "Screened",
    "SessionState",
    "create_dashboard_app",
]

_log = structlog.get_logger(__name__)

#: Core web build (`npm run build` in `ui_components/web`).
DEFAULT_WEB_DIST: Final = Path(__file__).resolve().parent / "web" / "dist"

#: Largest accepted client message. Every control is far smaller; bigger frames are refused
#: before JSON parsing.
MAX_MESSAGE_BYTES: Final = 8 * 1024

_REDACTED: Final = "<redacted>"
_MAX_LOGGED_TYPE: Final = 64


class _NoStoreStaticAssets:
    """Set ``Cache-Control: no-store`` on Dashboard HTML, JavaScript and CSS responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _requires_no_store(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        async def send_with_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_no_store)


def _requires_no_store(path: str) -> bool:
    return path in {"/", "/index.html"} or path.endswith((".js", ".css"))


# --- ControlHandler interface (satisfied by ControlService, task 11.1) ----------------------


@dataclass(frozen=True)
class ControlSession:
    """What a handler knows about the session that sent a control."""

    session_id: str
    run_mode: RunMode
    authenticated: bool  # always False in SIM, where no token is needed


@dataclass(frozen=True)
class ControlOutcome:
    """A handler's answer: `ACCEPTED`, or the rejection's reason code and message."""

    accepted: bool
    reason_code: ReasonCode
    message: str
    # Scenario_Status reported with the result (`sim.cancel_scenario`, 22.12): the
    # `ScenarioStatus.to_dict()` form, sent as `control_result.scenario_status`.
    scenario_status: Mapping[str, Any] | None = None


@runtime_checkable
class ControlHandler(Protocol):
    async def handle(self, control: BaseModel, session: ControlSession) -> ControlOutcome:
        """Validate and execute one control that passed stages 0-2."""
        ...


# --- staged control handling ---------------------------------------------------------------


@dataclass
class SessionState:
    session_id: str
    authenticated: bool = False


@dataclass(frozen=True)
class Screened:
    """Result of stages 0-2: either an immediate answer or a parsed control to dispatch."""

    result: ControlResultMessage | None = None
    control: BaseModel | None = None
    echo: Any = None

    @property
    def control_type(self) -> str | None:
        t = getattr(self.control, "type", None)
        return t if isinstance(t, str) else None


class _NotJson(Exception):
    pass


def _reject_constant(name: str) -> Any:
    raise _NotJson(name)  # NaN / Infinity are not JSON


def _decode(frame: str | bytes | None) -> Any:
    if frame is None:
        raise _NotJson("empty frame")
    if isinstance(frame, bytes):
        raise _NotJson("binary frame")
    if len(frame.encode("utf-8", "surrogatepass")) > MAX_MESSAGE_BYTES:
        raise _NotJson("message too large")
    try:
        return json.loads(frame, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise _NotJson("invalid JSON") from exc


def _redact(raw: Any) -> Any:
    if isinstance(raw, Mapping) and "token" in raw:
        return {k: (_REDACTED if k == "token" else v) for k, v in raw.items()}
    return raw


def _result(
    echo: Any,
    code: ReasonCode,
    message: str,
    scenario_status: Mapping[str, Any] | None = None,
) -> ControlResultMessage:
    return ControlResultMessage(
        accepted=code is ReasonCode.ACCEPTED,
        control=echo,
        reason_code=code,
        message=message,
        scenario_status=(
            ScenarioStatusPayload.model_validate(dict(scenario_status))
            if scenario_status is not None
            else None
        ),
    )


class ControlPipeline:
    """Stages 0-2 of the design's control handling, independent of the transport."""

    def __init__(
        self,
        *,
        run_mode: RunMode,
        operator_token: SecretStr | None,
        limiter: SessionRateLimiter,
        clock: Clock,
    ) -> None:
        self._run_mode = run_mode
        self._token = (
            operator_token.get_secret_value().encode("utf-8") if operator_token else None
        )
        self._limiter = limiter
        self._clock = clock

    @property
    def run_mode(self) -> RunMode:
        return self._run_mode

    @property
    def limiter(self) -> SessionRateLimiter:
        return self._limiter

    def _token_ok(self, presented: str) -> bool:
        if self._token is None:
            return False
        return hmac.compare_digest(presented.encode("utf-8", "surrogatepass"), self._token)

    def screen(self, frame: str | bytes | None, state: SessionState) -> Screened:
        try:
            raw = _decode(frame)
            echo = _redact(raw)
        except _NotJson as exc:
            raw, echo = None, None
            decode_error: str | None = str(exc)
        else:
            decode_error = None
        ctype = message_type(raw)

        # Stage 0: rate limit (E_Stop exempt, everything else counted).
        if not self._limiter.admit(state.session_id, ctype, self._clock.now()):
            return Screened(
                result=_result(
                    echo,
                    ReasonCode.RATE_LIMITED,
                    f"More than {self._limiter.limit} controls in 1 s from this session",
                )
            )

        # Stage 1: allow-list, simulator controls, authentication.
        if decode_error is not None:
            return Screened(result=_result(None, ReasonCode.NOT_ALLOWED, f"Rejected: {decode_error}"))
        if ctype is None:
            return Screened(
                result=_result(
                    echo, ReasonCode.NOT_ALLOWED, "Message must be a JSON object with a string type"
                )
            )
        if ctype == AUTH_TYPE:
            return Screened(result=self._auth(raw, echo, state))
        if ctype not in CONTROL_TYPES:
            return Screened(
                result=_result(echo, ReasonCode.NOT_ALLOWED, f"Unknown control type {ctype[:_MAX_LOGGED_TYPE]!r}")
            )
        if self._run_mode is RunMode.HARDWARE and ctype in SIM_CONTROLS:
            return Screened(
                result=_result(
                    echo, ReasonCode.SIM_DISABLED, "Simulator controls are disabled in HARDWARE mode"
                )
            )
        if not is_allowed(ctype, self._run_mode):
            return Screened(result=_result(echo, ReasonCode.NOT_ALLOWED, f"{ctype} is not allowed"))
        if self._run_mode is RunMode.HARDWARE and not state.authenticated:
            return Screened(
                result=_result(
                    echo, ReasonCode.UNAUTHORIZED, "Operator token required in HARDWARE mode"
                )
            )

        # Stage 2: argument parsing.
        parsed = parse_control(raw)
        if isinstance(parsed, ControlArgumentError):
            return Screened(result=_result(echo, ReasonCode.BAD_ARGUMENT, parsed.message))
        return Screened(control=parsed, echo=echo)

    def _auth(self, raw: Mapping[str, Any], echo: Any, state: SessionState) -> ControlResultMessage:
        if self._run_mode is RunMode.SIM:
            return _result(echo, ReasonCode.ACCEPTED, "Authentication is not required in SIM mode")
        token = raw.get("token")
        extra = set(raw) - {"type", "token"}
        if not isinstance(token, str) or extra or not self._token_ok(token):
            state.authenticated = False
            return _result(echo, ReasonCode.UNAUTHORIZED, "Invalid operator token")
        state.authenticated = True
        return _result(echo, ReasonCode.ACCEPTED, "Operator session authenticated")


# --- WebSocket session handling ----------------------------------------------------------


def _encode(message: Any) -> str:
    if isinstance(message, BaseModel):
        return message.model_dump_json()
    return json.dumps(message, separators=(",", ":"))


class DashboardServer:
    """Owns the per-session WebSocket loops; one instance per FastAPI app."""

    def __init__(
        self,
        *,
        hub: DashboardHub,
        handler: ControlHandler,
        pipeline: ControlPipeline,
        reset_on_connect: bool = False,
        on_session_start: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._hub = hub
        self._handler = handler
        self._pipeline = pipeline
        self._reset_on_connect = reset_on_connect
        self._on_session_start = on_session_start
        self._reset_sessions: set[str] = set()
        self._background: set[asyncio.Task[None]] = set()

    @property
    def pipeline(self) -> ControlPipeline:
        return self._pipeline

    async def _dispatch(self, screened: Screened, state: SessionState) -> None:
        control = screened.control
        assert control is not None
        session = ControlSession(
            session_id=state.session_id,
            run_mode=self._pipeline.run_mode,
            authenticated=state.authenticated,
        )
        scenario_status: Mapping[str, Any] | None = None
        try:
            outcome = await self._handler.handle(control, session)
            code = ReasonCode.ACCEPTED if outcome.accepted else outcome.reason_code
            if not outcome.accepted and code is ReasonCode.ACCEPTED:
                code = ReasonCode.GATE_ERROR  # a rejection must carry a rejection code
            message = outcome.message or ("Accepted" if outcome.accepted else "Rejected")
            scenario_status = getattr(outcome, "scenario_status", None)
            result = _result(screened.echo, code, message, scenario_status)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("control_handler_failed", session=state.session_id,
                           control_type=getattr(control, "type", None))
            code, message = ReasonCode.GATE_ERROR, "Internal error while handling the control"
            result = _result(screened.echo, code, message)
        self._hub.send_to(state.session_id, result)
        if code is not ReasonCode.ACCEPTED:
            _log.info("control_rejected", session=state.session_id,
                      control_type=getattr(control, "type", None), reason=code.value)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _worker(self, queue: asyncio.Queue[Screened | None], state: SessionState) -> None:
        while True:
            item = await queue.get()
            if item is None:
                return
            await self._dispatch(item, state)

    async def _sender(self, websocket: WebSocket, session: Any) -> None:
        while True:
            message = await session.queue.get()
            await websocket.send_text(_encode(message))

    async def _start_fresh_session(self, websocket: WebSocket, state: SessionState) -> None:
        if not self._reset_on_connect:
            return
        key = websocket.query_params.get("session", "")
        if key:
            if key in self._reset_sessions:
                return
            self._reset_sessions.add(key)
        if self._on_session_start is None:
            return
        try:
            await self._on_session_start()
        except Exception:
            _log.exception("dashboard_session_reset_failed", session=state.session_id)
        else:
            _log.info("dashboard_session_reset", session=state.session_id)

    async def serve(self, websocket: WebSocket) -> None:
        await websocket.accept()
        state = SessionState(session_id=secrets.token_urlsafe(12))
        await self._start_fresh_session(websocket, state)
        hub_session = self._hub.connect(state.session_id)
        work: asyncio.Queue[Screened | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        sender = loop.create_task(self._sender(websocket, hub_session))
        worker = loop.create_task(self._worker(work, state))
        self._background.add(worker)
        worker.add_done_callback(self._background.discard)
        _log.info("dashboard_session_opened", session=state.session_id)
        try:
            while True:
                receive = loop.create_task(websocket.receive())
                done, _ = await asyncio.wait({receive, sender}, return_when=asyncio.FIRST_COMPLETED)
                if receive not in done:  # the sender failed: the client is gone
                    receive.cancel()
                    break
                frame = receive.result()
                if frame["type"] == "websocket.disconnect":
                    break
                screened = self._pipeline.screen(frame.get("text", frame.get("bytes")), state)
                if screened.result is not None:
                    self._hub.send_to(state.session_id, screened.result)
                    if not screened.result.accepted:
                        _log.info("control_rejected", session=state.session_id,
                                  control_type=_log_type(frame.get("text")),
                                  reason=screened.result.reason_code.value)
                elif screened.control_type in E_STOP_CONTROLS:
                    self._spawn(self._dispatch(screened, state))  # E-Stop fast path (25.1)
                else:
                    work.put_nowait(screened)
        except WebSocketDisconnect:
            pass
        finally:
            self._hub.disconnect(state.session_id)
            self._pipeline.limiter.forget(state.session_id)
            # Drop this session's not-yet-started controls; a running one finishes.
            while not work.empty():
                work.get_nowait()
            work.put_nowait(None)
            sender.cancel()
            try:
                await sender
            except (asyncio.CancelledError, Exception):
                pass
            _log.info("dashboard_session_closed", session=state.session_id)


def _log_type(text: Any) -> str | None:
    """The `type` of a raw frame for logs only, truncated; never the rest of the payload."""
    if not isinstance(text, str) or len(text) > MAX_MESSAGE_BYTES:
        return None
    try:
        t = message_type(json.loads(text))
    except (ValueError, RecursionError):
        return None
    return t[:_MAX_LOGGED_TYPE] if t else None


# --- app factory -----------------------------------------------------------------------------


def create_dashboard_app(
    *,
    settings: BoneyardSettings,
    hub: DashboardHub,
    handler: ControlHandler,
    clock: Clock,
    app_ui_dist: Path | None = None,
    web_dist: Path | None = DEFAULT_WEB_DIST,
    limiter: SessionRateLimiter | None = None,
    reset_on_connect: bool = False,
    on_session_start: Callable[[], Awaitable[None]] | None = None,
) -> FastAPI:
    """Build the Dashboard FastAPI app.

    - `/ws`: the Dashboard WebSocket (the browser's only connection, 11.9).
    - `/app/`: the Active_App's `ui/dist` (theme CSS and panel modules listed in `hello`, 13.5).
    - `/`: the core web build with `index.html`.
    """
    pipeline = ControlPipeline(
        run_mode=settings.RUN_MODE,
        operator_token=settings.OPERATOR_TOKEN,
        limiter=limiter or SessionRateLimiter(settings.CONTROL_RATE_LIMIT),
        clock=clock,
    )
    server = DashboardServer(
        hub=hub,
        handler=handler,
        pipeline=pipeline,
        reset_on_connect=reset_on_connect,
        on_session_start=on_session_start,
    )
    app = FastAPI(title="BONE-YARD Dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(_NoStoreStaticAssets)
    app.state.dashboard = server

    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket) -> None:
        await server.serve(websocket)

    if app_ui_dist is not None:
        if app_ui_dist.is_dir():
            app.mount("/app", StaticFiles(directory=app_ui_dist), name="app-ui")
        else:
            _log.warning("app_ui_dist_missing", path=str(app_ui_dist))
    if web_dist is not None:
        if web_dist.is_dir():
            app.mount("/", StaticFiles(directory=web_dist, html=True), name="core-ui")
        else:
            _log.warning("core_web_dist_missing", path=str(web_dist),
                         hint="run `npm run build` in skeleton-core/ui_components/web")
    return app
