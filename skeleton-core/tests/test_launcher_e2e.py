"""Launcher process end-to-end tests (task 42.1, Requirement 39).

Each test starts the real ``scripts/demo.py`` child process in SIM with the
embedded broker, reads the Dashboard URL it prints, connects to ``/ws``, and
runs the first registered preset to ``COMPLETED``. The tests observe only the
launcher process and loopback sockets; they import no app package and strip
all inherited ``BONEYARD_*`` variables so no real credential is read or used.

The App 2 timing tests verify the observable effect of ``--fast``: a 5 s
Overwatch_Duration lets the first preset finish well below 60 s, while an
explicit ``BONEYARD_OVERWATCH_DURATION_S=12`` overrides ``--fast`` and makes
the run measurably longer. Both bounds are deliberately generous for load.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import websockets.sync.client as ws_client
from websockets.exceptions import ConnectionClosed

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = REPO_ROOT / "scripts" / "demo.py"

START_TIMEOUT_S = 60.0
HANDSHAKE_TIMEOUT_S = 30.0
RUN_TIMEOUT_S = 90.0
STOP_TIMEOUT_S = 20.0
RECV_POLL_S = 1.0
TAIL_LINES = 60

pytestmark = pytest.mark.scenario_slow


def _free_port() -> int:
    """Return a TCP port on 127.0.0.1 that was free when asked."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


def _clean_environment(overrides: Mapping[str, str]) -> dict[str, str]:
    """The caller environment without any BONEYARD_* key, plus explicit test values."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("BONEYARD_")}
    env.update(overrides)
    return env


def _engine_pids_on_port(port: int) -> list[int]:
    """PIDs of Core_Engine processes whose command line names this test's port."""
    result = subprocess.run(
        ["ps", "-axo", "pid=,command="],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    pids: list[int] = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2 or not fields[0].isdigit():
            continue
        command = fields[1]
        if (
            "core_engine" in command
            and f"--port {port}" in command
            and "scripts/demo.py" not in command
        ):
            pids.append(int(fields[0]))
    return pids


class LauncherProcess:
    """A running scripts/demo.py process with a bounded, always-drained output tail."""

    def __init__(
        self,
        app: str,
        *,
        fast: bool,
        env_overrides: Mapping[str, str] | None = None,
    ) -> None:
        self.app = app
        self.port = _free_port()
        self.expected_url = f"http://127.0.0.1:{self.port}/"
        command = [
            sys.executable,
            str(LAUNCHER),
            "--app",
            app,
            "--port",
            str(self.port),
            "--open=no",
        ]
        if fast:
            command.append("--fast")
        self._proc = subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            env=_clean_environment(env_overrides or {}),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        if self._proc.stdout is None:
            raise RuntimeError("launcher process has no output pipe")
        self._lines: deque[str] = deque(maxlen=TAIL_LINES)
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._drain_output, daemon=True)
        self._reader.start()

    def _drain_output(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            with self._lock:
                self._lines.append(line.rstrip("\n"))

    def output_tail(self) -> str:
        with self._lock:
            return "\n".join(self._lines)

    def wait_until_ready(self, timeout: float = START_TIMEOUT_S) -> str:
        """Wait for the printed Dashboard URL and return it."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                pytest.fail(
                    f"launcher exited with {self._proc.returncode} before printing the "
                    f"Dashboard URL\n{self.output_tail()}",
                    pytrace=False,
                )
            for line in self.output_tail().splitlines():
                if line.strip() == f"Dashboard: {self.expected_url}":
                    return self.expected_url
            time.sleep(0.1)
        pytest.fail(
            f"launcher did not print {self.expected_url!r} within {timeout:.0f} s\n"
            f"{self.output_tail()}",
            pytrace=False,
        )

    def stop(self) -> int:
        """SIGINT the launcher, wait up to 20 s, kill if needed, and reap any engine child."""
        if self._proc.poll() is None:
            self._proc.send_signal(signal.SIGINT)
            try:
                self._proc.wait(timeout=STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        self._reader.join(timeout=5)

        # The launcher normally stops its child. This is only emergency test cleanup
        # for a launcher that was killed before it could do so.
        deadline = time.monotonic() + 5.0
        remaining = _engine_pids_on_port(self.port)
        while remaining and time.monotonic() < deadline:
            time.sleep(0.1)
            remaining = _engine_pids_on_port(self.port)
        for pid in remaining:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        return int(self._proc.returncode)


def _failure_text(reason: str, launcher: LauncherProcess, last_status: str) -> str:
    return (
        f"Launcher e2e failed: {reason}.\n"
        f"Last Scenario_Status: {last_status}\n"
        f"Launcher output (last {TAIL_LINES} lines):\n{launcher.output_tail()}"
    )


def _recv_json(
    ws: Any,
    deadline: float,
    launcher: LauncherProcess,
    last_status: str,
) -> dict[str, Any]:
    """Next JSON message, failing with the launcher tail on timeout or socket close."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pytest.fail(
                _failure_text("timed out waiting for a WebSocket message", launcher, last_status),
                pytrace=False,
            )
        try:
            raw = ws.recv(timeout=min(RECV_POLL_S, remaining))
        except TimeoutError:
            continue
        except ConnectionClosed as exc:
            pytest.fail(
                _failure_text(
                    f"WebSocket closed before the run finished ({exc})", launcher, last_status
                ),
                pytrace=False,
            )
        message: dict[str, Any] = json.loads(raw)
        return message


def _run_first_preset(launcher: LauncherProcess, dashboard_url: str) -> float:
    """Run the first catalogue preset to COMPLETED. Return the run's elapsed seconds."""
    ws_url = "ws://" + dashboard_url.removeprefix("http://").rstrip("/") + "/ws"
    with ws_client.connect(ws_url, proxy=None, open_timeout=10, close_timeout=5) as ws:
        deadline = time.monotonic() + HANDSHAKE_TIMEOUT_S
        hello: dict[str, Any] | None = None
        snapshot: dict[str, Any] | None = None
        last_status = "none (no scenario_status yet)"
        while hello is None or snapshot is None:
            message = _recv_json(ws, deadline, launcher, last_status)
            if message.get("type") == "hello":
                hello = message
            elif message.get("type") == "snapshot":
                snapshot = message

        catalogue = [entry["id"] for entry in hello.get("demo_scenarios", [])]
        if not catalogue:
            pytest.fail(
                _failure_text("hello.demo_scenarios is empty", launcher, last_status),
                pytrace=False,
            )
        scenario_id = str(catalogue[0])

        started = time.monotonic()
        ws.send(json.dumps({"type": "sim.run_scenario", "scenario_id": scenario_id}))

        deadline = started + RUN_TIMEOUT_S
        while True:
            message = _recv_json(ws, deadline, launcher, last_status)
            kind = message.get("type")
            if kind == "control_result" and not message.get("accepted", False):
                pytest.fail(
                    _failure_text(
                        f"sim.run_scenario was rejected: {message.get('reason_code')}: "
                        f"{message.get('message')}",
                        launcher,
                        last_status,
                    ),
                    pytrace=False,
                )
            if kind != "scenario_status":
                continue
            status = message["scenario_status"]
            last_status = json.dumps(status, sort_keys=True)
            if status["status"] == "COMPLETED":
                return time.monotonic() - started
            if status["status"] in ("FAILED", "CANCELLED"):
                pytest.fail(
                    _failure_text(f"the run ended {status['status']}", launcher, last_status),
                    pytrace=False,
                )


def _run_launcher_preset(
    app: str,
    *,
    fast: bool,
    env_overrides: Mapping[str, str] | None = None,
) -> tuple[float, str, int, list[int]]:
    """Start the launcher, run one preset, stop it cleanly, and return timing and output."""
    launcher = LauncherProcess(app, fast=fast, env_overrides=env_overrides)
    try:
        dashboard_url = launcher.wait_until_ready()
        elapsed = _run_first_preset(launcher, dashboard_url)
    finally:
        exit_code = launcher.stop()
    output = launcher.output_tail()
    return elapsed, output, exit_code, _engine_pids_on_port(launcher.port)


def test_fast_sets_short_overwatch_for_app2_and_prints_no_env_assignment() -> None:
    """App 2 with --fast completes in the 5 s overwatch regime, not the 120 s default."""
    elapsed, output, exit_code, remaining_pids = _run_launcher_preset("app2", fast=True)

    assert exit_code == 0, f"launcher did not stop cleanly\n{output}"
    assert remaining_pids == [], f"Core_Engine child(ren) left running: {remaining_pids}"
    assert elapsed < 60.0, (
        f"App 2 first preset took {elapsed:.1f} s with --fast; the 5 s overwatch did not "
        f"take effect\n{output}"
    )
    assert "BONEYARD_SIM_STEP_INTERVAL_S=0.5" not in output
    assert "BONEYARD_OVERWATCH_DURATION_S=5" not in output


def test_explicit_overwatch_duration_overrides_fast() -> None:
    """An explicit 12 s Overwatch_Duration beats --fast but stays within the run bound."""
    elapsed, output, exit_code, remaining_pids = _run_launcher_preset(
        "app2",
        fast=True,
        env_overrides={"BONEYARD_OVERWATCH_DURATION_S": "12"},
    )

    assert exit_code == 0, f"launcher did not stop cleanly\n{output}"
    assert remaining_pids == [], f"Core_Engine child(ren) left running: {remaining_pids}"
    assert 8.0 <= elapsed < 90.0, (
        f"App 2 first preset took {elapsed:.1f} s with an explicit 12 s overwatch; "
        f"expected the explicit value to override --fast\n{output}"
    )


def test_dummy_llm_key_passes_through_without_being_printed() -> None:
    """The launcher accepts a dummy key from the environment and never prints it."""
    elapsed, output, exit_code, remaining_pids = _run_launcher_preset(
        "app1",
        fast=True,
        env_overrides={"BONEYARD_LLM_API_KEY": "dummy"},
    )

    assert exit_code == 0, f"launcher did not stop cleanly\n{output}"
    assert remaining_pids == [], f"Core_Engine child(ren) left running: {remaining_pids}"
    assert elapsed < RUN_TIMEOUT_S, f"App 1 first preset took {elapsed:.1f} s\n{output}"
    assert "dummy" not in output
    assert "BONEYARD_LLM_API_KEY=" not in output
