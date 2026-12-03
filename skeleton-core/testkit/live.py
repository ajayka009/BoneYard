"""LiveServer: run a real `python -m core_engine` process for the live smoke tests (task 33.1,
Requirement 29).

The helper starts the Core_Engine in SIM with the embedded broker, waits until the Dashboard
answers `GET /` with 200, and stops the process when the context exits. It imports no app
package and opens no outbound connection; the only socket it uses is the loopback port of the
server it starts.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from types import MappingProxyType, TracebackType
from typing import Final

__all__ = ["LiveServer", "free_port"]

HOST: Final = "127.0.0.1"
READY_TIMEOUT_S: Final = 30.0
STOP_TIMEOUT_S: Final = 10.0
STEP_INTERVAL_S: Final = "0.5"
HTTP_TIMEOUT_S: Final = 5.0
POLL_INTERVAL_S: Final = 0.2
TAIL_LINES: Final = 40

# Bypass any HTTP(S) proxy from the environment: the helper only talks to loopback.
_OPENER: Final = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def free_port() -> int:
    """Return a TCP port on 127.0.0.1 that was free when asked."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        port: int = sock.getsockname()[1]
    return port


def _server_environment(app: str, overrides: Mapping[str, str]) -> dict[str, str]:
    """The caller's environment minus every `BONEYARD_*` variable, plus the live-test values.

    Stripping first means no LLM credential, broker setting, or Run_Mode from the caller leaks
    into the server; the fixed values and then the overrides are applied afterwards.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("BONEYARD_")}
    env.update(
        {
            "BONEYARD_RUN_MODE": "SIM",
            "BONEYARD_APP": app,
            "BONEYARD_BROKER_MODE": "embedded",
            "BONEYARD_SIM_STEP_INTERVAL_S": STEP_INTERVAL_S,
            # Unbuffered child output so output_tail() shows the latest log lines.
            "PYTHONUNBUFFERED": "1",
        }
    )
    env.update(overrides)
    return env


class LiveServer:
    """Context manager around one `python -m core_engine` process serving the Dashboard.

    Usage::

        with LiveServer("app1") as server:
            status, body = server.http_get("/")
            # open server.ws_url with a WebSocket client

    `__enter__` raises `RuntimeError` (with the output tail) if the server does not answer
    `GET /` with 200 within 30 s or exits first. `__exit__` always stops the process.
    """

    def __init__(
        self,
        app: str,
        env_overrides: Mapping[str, str] = MappingProxyType({}),
    ) -> None:
        self.app = app
        self.env_overrides: Mapping[str, str] = dict(env_overrides)
        self.port = free_port()
        self.base_url = f"http://{HOST}:{self.port}"
        self.ws_url = f"ws://{HOST}:{self.port}/ws"
        self._process: subprocess.Popen[bytes] | None = None
        self._log_dir: tempfile.TemporaryDirectory[str] | None = None
        self._log_path: str = ""

    # Context manager protocol -------------------------------------------------------------

    def __enter__(self) -> LiveServer:
        try:
            self._start()
            self._wait_ready()
        except BaseException:
            self._stop()
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stop()

    # Public helpers -------------------------------------------------------------------------

    def http_get(self, path: str) -> tuple[int, bytes]:
        """GET `path` on the running server. Returns `(status, body)`, including for 4xx/5xx."""
        if not path.startswith("/"):
            path = "/" + path
        try:
            with _OPENER.open(self.base_url + path, timeout=HTTP_TIMEOUT_S) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def output_tail(self, n: int = TAIL_LINES) -> str:
        """The last `n` lines of the server's combined stdout and stderr."""
        if not self._log_path or not os.path.exists(self._log_path):
            return ""
        # A separate read handle: the child's file offset is never moved by this read.
        with open(self._log_path, "rb") as handle:
            text = handle.read().decode("utf-8", errors="replace")
        return "\n".join(text.splitlines()[-n:])

    # Internals ------------------------------------------------------------------------------

    def _start(self) -> None:
        env = _server_environment(self.app, self.env_overrides)
        self._log_dir = tempfile.TemporaryDirectory(prefix="boneyard-live-")
        self._log_path = os.path.join(self._log_dir.name, "server.log")
        command = [
            sys.executable,
            "-m",
            "core_engine",
            "--host",
            HOST,
            "--port",
            str(self.port),
        ]
        with open(self._log_path, "wb") as log:
            self._process = subprocess.Popen(
                command,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )

    def _wait_ready(self) -> None:
        assert self._process is not None
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            if self._process.poll() is not None:
                raise RuntimeError(
                    f"core_engine exited with code {self._process.returncode} before serving "
                    f"GET / (app={self.app!r}):\n{self.output_tail()}"
                )
            try:
                status, _ = self.http_get("/")
                if status == 200:
                    return
            except OSError:
                pass  # not listening yet
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"core_engine did not answer GET / with 200 within {READY_TIMEOUT_S:.0f} s "
                    f"(app={self.app!r}):\n{self.output_tail()}"
                )
            time.sleep(POLL_INTERVAL_S)

    def _stop(self) -> None:
        process = self._process
        if process is not None and process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        self._process = None
        if self._log_dir is not None:
            self._log_dir.cleanup()
            self._log_dir = None
