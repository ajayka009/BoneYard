"""App 2 live smoke test (task 33.3; Requirement 29).

Starts a real Core_Engine process for App 2 (`LiveServer`, SIM, embedded broker, 0.5 s step
interval, 5 s Overwatch_Duration) and checks the Dashboard end to end:

1. The four App 2 build files exist. A missing file fails the test with the build command.
2. `GET /` returns the core page, and the core script, the App 2 panel module, and the App 2
   theme CSS return 200 with a non-empty body.
3. A WebSocket client receives `hello` (app name, panels, the "Inject DAA conflict" control
   label, and the D2 DAA preset first in the catalogue) and `snapshot`, then starts the first
   catalogue preset with `sim.run_scenario` and reads `scenario_status` until the run reaches
   `COMPLETED`.

The test runs no LLM request and needs no network access beyond the loopback socket of the
server it starts. It imports no app package, and it does not import the App 1 suite.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
import websockets.sync.client as ws_client
from boneyard_testkit.live import LiveServer
from websockets.exceptions import ConnectionClosed

REPO_ROOT = Path(__file__).resolve().parents[2]
CORE_WEB_BUILD = "npm --prefix skeleton-core/ui_components/web run build"
APP2_UI_BUILD = "npm --prefix app2-drone-dfr-utm/ui run build"

# (path relative to the repository root, build command that produces it)
BUILD_FILES: tuple[tuple[str, str], ...] = (
    ("skeleton-core/ui_components/web/dist/index.html", CORE_WEB_BUILD),
    ("skeleton-core/ui_components/web/dist/boneyard-ui.js", CORE_WEB_BUILD),
    ("app2-drone-dfr-utm/ui/dist/panels.js", APP2_UI_BUILD),
    ("app2-drone-dfr-utm/ui/dist/theme.css", APP2_UI_BUILD),
)

OVERWATCH_DURATION_S = "5"
DAA_PRESET_ID = "d2_daa_failover"
OBSTACLE_CONTROL = "sim.place_obstacle"
OBSTACLE_LABEL = "Inject DAA conflict"
HANDSHAKE_TIMEOUT_S = 30.0
RUN_TIMEOUT_S = 90.0
RECV_POLL_S = 1.0


def _missing_build_files() -> list[str]:
    """One message line per missing build file, each naming the command that builds it."""
    return [
        f"{relative} is missing; build it with: {command}"
        for relative, command in BUILD_FILES
        if not (REPO_ROOT / relative).is_file()
    ]


def _recv_json(ws: Any, deadline: float, server: LiveServer, last_status: str) -> dict[str, Any]:
    """Next JSON message from the socket. Fails the test at `deadline` or when the socket closes."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pytest.fail(
                _failure_text("timed out waiting for a WebSocket message", server, last_status),
                pytrace=False,
            )
        try:
            raw = ws.recv(timeout=min(RECV_POLL_S, remaining))
        except TimeoutError:
            continue
        except ConnectionClosed as exc:
            pytest.fail(
                _failure_text(
                    f"WebSocket closed before the run finished ({exc})", server, last_status
                ),
                pytrace=False,
            )
        message: dict[str, Any] = json.loads(raw)
        return message


def _failure_text(reason: str, server: LiveServer, last_status: str) -> str:
    return (
        f"App 2 live smoke test failed: {reason}.\n"
        f"Last Scenario_Status: {last_status}\n"
        f"Core_Engine output (last 40 lines):\n{server.output_tail()}"
    )


def _check_http(server: LiveServer) -> None:
    status, body = server.http_get("/")
    assert status == 200, f"GET / returned {status}"
    assert b"<html" in body.lower(), "GET / did not return the core HTML page"

    for path in ("/boneyard-ui.js", "/app/panels.js", "/app/theme.css"):
        status, body = server.http_get(path)
        assert status == 200, f"GET {path} returned {status}"
        assert body, f"GET {path} returned an empty body"


def _read_handshake(ws: Any, server: LiveServer) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read until both `hello` and `snapshot` arrive, in whatever order the server sends them."""
    deadline = time.monotonic() + HANDSHAKE_TIMEOUT_S
    hello: dict[str, Any] | None = None
    snapshot: dict[str, Any] | None = None
    while hello is None or snapshot is None:
        message = _recv_json(ws, deadline, server, last_status="none (no scenario_status yet)")
        if message.get("type") == "hello":
            hello = message
        elif message.get("type") == "snapshot":
            snapshot = message
    return hello, snapshot


def _check_hello(hello: dict[str, Any]) -> str:
    """Asserts the App 2 handshake fields. Returns the first catalogue id."""
    assert isinstance(hello.get("app"), str) and hello["app"], "hello.app is empty"
    assert hello.get("panels"), "hello.panels is empty"

    labels = hello.get("control_labels", {})
    assert labels.get(OBSTACLE_CONTROL) == OBSTACLE_LABEL, (
        f"hello.control_labels[{OBSTACLE_CONTROL!r}] is "
        f"{labels.get(OBSTACLE_CONTROL)!r}, expected {OBSTACLE_LABEL!r}"
    )

    catalogue = [entry["id"] for entry in hello.get("demo_scenarios", [])]
    assert DAA_PRESET_ID in catalogue, f"hello.demo_scenarios lacks {DAA_PRESET_ID!r}: {catalogue}"
    assert catalogue[0] == DAA_PRESET_ID, (
        f"first catalogue preset is {catalogue[0]!r}, expected {DAA_PRESET_ID!r}"
    )
    return str(catalogue[0])


def _run_first_preset(ws: Any, server: LiveServer, scenario_id: str) -> None:
    """Start `scenario_id` and read `scenario_status` until COMPLETED, or fail."""
    ws.send(json.dumps({"type": "sim.run_scenario", "scenario_id": scenario_id}))

    deadline = time.monotonic() + RUN_TIMEOUT_S
    last_status = "none"
    while True:
        message = _recv_json(ws, deadline, server, last_status)
        kind = message.get("type")

        if kind == "control_result" and not message.get("accepted", False):
            pytest.fail(
                _failure_text(
                    f"sim.run_scenario was rejected: {message.get('reason_code')}: "
                    f"{message.get('message')}",
                    server,
                    last_status,
                ),
                pytrace=False,
            )

        if kind != "scenario_status":
            continue

        status = message["scenario_status"]
        last_status = json.dumps(status, sort_keys=True)
        if status["status"] == "COMPLETED":
            return
        if status["status"] in ("FAILED", "CANCELLED"):
            pytest.fail(
                _failure_text(f"the run ended {status['status']}", server, last_status),
                pytrace=False,
            )


@pytest.mark.scenario_slow
def test_app2_dashboard_runs_first_preset_to_completed() -> None:
    missing = _missing_build_files()
    if missing:
        pytest.fail("\n".join(missing), pytrace=False)

    with LiveServer("app2", {"BONEYARD_OVERWATCH_DURATION_S": OVERWATCH_DURATION_S}) as server:
        _check_http(server)

        with ws_client.connect(server.ws_url, proxy=None, open_timeout=10, close_timeout=5) as ws:
            hello, _snapshot = _read_handshake(ws, server)
            first_id = _check_hello(hello)
            _run_first_preset(ws, server, first_id)
