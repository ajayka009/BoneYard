#!/usr/bin/env python3
"""Start one BONE-YARD app in SIM mode, with its Dashboard, for a demo.

Usage:
    .venv/bin/python scripts/demo.py --app app1|app2 [--port 8000] [--build] [--broker-url URL]

The launcher uses only the standard library. If the optional `websockets`
package is installed, it lists the preset titles after startup. The launcher
prints no environment values and never reads BONEYARD_LLM_API_KEY.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import http.client
import importlib.metadata
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
APPS: tuple[str, ...] = ("app1", "app2")
APP_FOLDERS: dict[str, str] = {"app1": "app1-yard-dispatcher", "app2": "app2-drone-dfr-utm"}
CORE_WEB_FOLDER = "skeleton-core/ui_components/web"
LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8000
READY_TIMEOUT_S = 30.0
STOP_TIMEOUT_S = 10.0
TAIL_LINES = 40
OPEN_PROMPT = "Open the Dashboard in your browser? [Y/n] "

# (build output directory, required files, build command relative to the repo root)
Build = tuple[Path, tuple[str, ...], str]


def _port(text: str) -> int | str:
    """Accept the string `auto` or an integer port in 1-65535."""
    if text == "auto":
        return text
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"port must be 'auto' or an integer, got {text!r}"
        ) from exc
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"port must be 1-65535, got {value}")
    return value


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Start one BONE-YARD app in SIM mode with its Dashboard.")
    parser.add_argument(
        "--app",
        required=True,
        choices=APPS,
        help="app to run: app1 (Yard_Dispatcher) or app2 (Drone_DFR_UTM)",
    )
    parser.add_argument(
        "--port",
        type=_port,
        default=DEFAULT_PORT,
        help=f"Dashboard port on 127.0.0.1, or 'auto' to choose a free one (default {DEFAULT_PORT})",
    )
    parser.add_argument("--build", action="store_true", help="run the npm build for each missing UI build")
    parser.add_argument(
        "--broker-url",
        default=None,
        metavar="URL",
        help="use this external MQTT broker instead of the embedded one",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help=(
            "shorten the demo: set the simulator step interval to 0.5 s and the App 2 "
            "Overwatch_Duration to 5 s when the caller's environment does not set them. "
            "Without --fast the App 2 default Overwatch_Duration is 120 s per preset."
        ),
    )
    parser.add_argument(
        "--open",
        choices=("ask", "yes", "no"),
        default="ask",
        help=(
            "open the Dashboard in a browser once it answers: 'yes' opens it, 'no' never "
            "opens it, 'ask' prompts once on a tty and does nothing without one (default ask)"
        ),
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="print a preflight report for the selected app and exit without starting a server",
    )
    return parser.parse_args(argv)


def prompt_open_browser(
    mode: str,
    url: str,
    *,
    stdin: Any = None,
    opener: Callable[[str], Any] = webbrowser.open,
) -> bool:
    """Open the Dashboard URL per --open. Return True when a browser was opened.

    `ask` reads one line only when stdin is a tty; without a tty it opens nothing
    and reads nothing, so a non-interactive run never blocks. The URL is printed
    by the caller regardless of the answer.
    """
    if mode == "no":
        return False
    if mode == "yes":
        opener(url)
        return True
    stream = sys.stdin if stdin is None else stdin
    if not stream.isatty():
        return False
    print(OPEN_PROMPT, end="", flush=True)
    answer = stream.readline()
    if answer.strip().lower() in ("", "y", "yes"):
        opener(url)
        return True
    return False


def required_builds(repo_root: Path, app: str) -> list[Build]:
    """UI builds the Dashboard needs for the chosen app."""
    folder = APP_FOLDERS[app]
    return [
        (
            repo_root / CORE_WEB_FOLDER / "dist",
            ("index.html", "boneyard-ui.js"),
            f"npm --prefix {CORE_WEB_FOLDER} run build",
        ),
        (
            repo_root / folder / "ui" / "dist",
            ("panels.js", "theme.css"),
            f"npm --prefix {folder}/ui run build",
        ),
    ]


def missing_builds(builds: Sequence[Build]) -> list[Build]:
    """Builds with at least one required file absent. Each entry lists only the missing files."""
    result: list[Build] = []
    for directory, files, command in builds:
        missing = tuple(name for name in files if not (directory / name).is_file())
        if missing:
            result.append((directory, missing, command))
    return result


def child_env(
    base: Mapping[str, str], app: str, broker_url: str | None, fast: bool = False
) -> dict[str, str]:
    """Environment for the Core_Engine child. BONEYARD_LLM_* variables pass through unchanged.

    The port is given to the child on its command line, not through the environment.
    With `fast`, BONEYARD_SIM_STEP_INTERVAL_S=0.5 and BONEYARD_OVERWATCH_DURATION_S=5
    are set only when the caller's environment does not define them; an explicit
    caller value always wins. Without `fast`, both keys are left unchanged.
    """
    env = dict(base)
    env["BONEYARD_RUN_MODE"] = "SIM"
    env["BONEYARD_APP"] = app
    if broker_url is None:
        env["BONEYARD_BROKER_MODE"] = "embedded"
        env.pop("BONEYARD_BROKER_URL", None)
    else:
        env["BONEYARD_BROKER_MODE"] = "external"
        env["BONEYARD_BROKER_URL"] = broker_url
    if fast:
        env.setdefault("BONEYARD_SIM_STEP_INTERVAL_S", "0.5")
        env.setdefault("BONEYARD_OVERWATCH_DURATION_S", "5")
    return env


def report_missing(missing: Sequence[Build], repo_root: Path) -> None:
    for directory, files, command in missing:
        print(
            f"Missing UI build file(s) in {directory.relative_to(repo_root)}: {', '.join(files)}",
            file=sys.stderr,
        )
        print(f"  Build it with: {command}  (or rerun with --build)", file=sys.stderr)


def run_builds(missing: Sequence[Build], repo_root: Path) -> bool:
    """Run the build command for each missing build. Return False when one fails."""
    for _directory, _files, command in missing:
        print(f"Building UI: {command}", flush=True)
        try:
            result = subprocess.run(shlex.split(command), cwd=repo_root, check=False)
        except OSError as exc:
            print(f"Could not run {command!r}: {exc}", file=sys.stderr)
            return False
        if result.returncode != 0:
            print(f"Build failed: {command}", file=sys.stderr)
            return False
    return True


def _missing_build_entries(report: PreflightReport, repo_root: Path) -> list[Build]:
    """Build entries whose required files are missing in a preflight report."""
    entries: list[Build] = []
    for directory, files, command in required_builds(repo_root, report.app):
        missing = tuple(
            name
            for name in files
            if not report.builds.get(str((directory / name).relative_to(repo_root)), False)
        )
        if missing:
            entries.append((directory, missing, command))
    return entries


def run_npm_ci(ui_dir: str, repo_root: Path) -> bool:
    """Install one UI folder's dependencies with `npm ci`. Return False on failure."""
    command = f"npm --prefix {ui_dir} ci"
    print(f"Installing UI dependencies: {command}", flush=True)
    try:
        result = subprocess.run(shlex.split(command), cwd=repo_root, check=False)
    except OSError as exc:
        print(f"Could not run {command!r}: {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(f"Install failed: {command}", file=sys.stderr)
        return False
    return True


def run_preflight_builds(report: PreflightReport, repo_root: Path) -> bool:
    """With --build, install missing node_modules, then build missing UI files.

    For each UI folder the `npm ci` runs before that folder's `npm run build`,
    as Requirement 36.3 requires. Returns False when a command fails.
    """
    node_modules = {
        path[: -len("/node_modules")]: present for path, present in report.node_modules.items()
    }
    missing_builds_by_dir = {
        directory: (directory, files, command)
        for directory, files, command in _missing_build_entries(report, repo_root)
    }
    for directory, files, command in required_builds(repo_root, report.app):
        ui_dir = str(directory.parent.relative_to(repo_root))
        if not node_modules.get(ui_dir, False) and not run_npm_ci(ui_dir, repo_root):
            return False
        build = missing_builds_by_dir.get(directory)
        if build is not None and not run_builds([build], repo_root):
            return False
    return True


def report_preflight_missing(report: PreflightReport) -> None:
    """Name every missing preflight item and its fix command on stderr."""
    for item, fix in report.missing_items():
        print(f"Missing: {item}", file=sys.stderr)
        if item.startswith("UI build file "):
            print(f"  Build it with: {fix}  (or rerun with --build)", file=sys.stderr)
        else:
            print(f"  Fix it with: {fix}", file=sys.stderr)


def wait_ready(
    url: str,
    proc: subprocess.Popen[str],
    timeout: float = READY_TIMEOUT_S,
    cancelled: Callable[[], bool] | None = None,
) -> bool:
    """Poll `url` until it answers HTTP 200. Return False on timeout, child exit, or cancellation."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None or (cancelled is not None and cancelled()):
            return False
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            pass
        time.sleep(0.25)
    return False


class _OutputTail:
    """Echo child output and keep the last TAIL_LINES lines."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._lines: collections.deque[str] = collections.deque(maxlen=TAIL_LINES)
        self._thread = threading.Thread(target=self._pump, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout: float) -> None:
        self._thread.join(timeout)

    def lines(self) -> list[str]:
        return list(self._lines)

    def _pump(self) -> None:
        for line in self._stream:
            print(line, end="", flush=True)
            self._lines.append(line.rstrip("\n"))


def start_child(
    command: Sequence[str], cwd: Path, env: Mapping[str, str]
) -> tuple[subprocess.Popen[str], _OutputTail]:
    proc = subprocess.Popen(
        list(command),
        cwd=cwd,
        env=dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    if proc.stdout is None:
        raise RuntimeError("child process has no output pipe")
    tail = _OutputTail(proc.stdout)
    tail.start()
    return proc, tail


def stop_child(proc: subprocess.Popen[str], tail: _OutputTail) -> int:
    """SIGINT the child, wait up to 10 s, kill it if still running. Return its exit status."""
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    tail.join(timeout=5)
    return proc.returncode


def print_tail(tail: _OutputTail) -> None:
    print(f"Last {TAIL_LINES} lines of Core_Engine output:", file=sys.stderr)
    for line in tail.lines():
        print(line, file=sys.stderr)


def fetch_preset_titles(port: int, timeout: float = 5.0) -> list[str]:
    """Read preset titles from the `hello` message. Return [] when websockets is absent or the read fails."""
    try:
        from websockets.sync.client import connect
    except ImportError:
        return []
    try:
        with connect(f"ws://{LOOPBACK}:{port}/ws", open_timeout=timeout) as websocket:
            for _ in range(20):
                message = json.loads(websocket.recv(timeout=timeout))
                if message.get("type") == "hello":
                    scenarios = message.get("demo_scenarios", [])
                    return [s["title"] for s in scenarios if isinstance(s, dict) and "title" in s]
    except Exception:  # websockets raises several error types; the titles are informational only
        return []
    return []


def _install_stop_handlers(stop: threading.Event) -> dict[int, Any]:
    def handler(signum: int, frame: Any) -> None:
        stop.set()

    return {sig: signal.signal(sig, handler) for sig in (signal.SIGINT, signal.SIGTERM)}


def _restore_handlers(previous: Mapping[int, Any]) -> None:
    for sig, handler in previous.items():
        if handler is not None:
            signal.signal(sig, handler)


def _clean_exit(code: int) -> int:
    return 0 if code == 0 else 1


class PreflightReport:
    """Result of the launcher preflight check. LLM fields are presence booleans only."""

    def __init__(
        self,
        *,
        app: str,
        port: int,
        broker_mode: str,
        entry_points: Mapping[str, bool],
        builds: Mapping[str, bool],
        node_modules: Mapping[str, bool],
        port_free: bool,
        llm_provider_present: bool,
        llm_model_present: bool,
        llm_key_present: bool,
        llm_base_url_present: bool,
    ) -> None:
        self.app = app
        self.port = port
        self.broker_mode = broker_mode
        self.entry_points = dict(entry_points)
        self.builds = dict(builds)
        self.node_modules = dict(node_modules)
        self.port_free = port_free
        self.llm_provider_present = llm_provider_present
        self.llm_model_present = llm_model_present
        self.llm_key_present = llm_key_present
        self.llm_base_url_present = llm_base_url_present

    def __repr__(self) -> str:
        fields = (
            "app",
            "port",
            "broker_mode",
            "entry_points",
            "builds",
            "node_modules",
            "port_free",
            "llm_provider_present",
            "llm_model_present",
            "llm_key_present",
            "llm_base_url_present",
        )
        values = ", ".join(f"{name}={getattr(self, name)!r}" for name in fields)
        return f"PreflightReport({values})"

    @property
    def ok(self) -> bool:
        return (
            all(self.entry_points.values())
            and all(self.builds.values())
            and all(self.node_modules.values())
            and self.port_free
        )

    def missing_items(self) -> list[tuple[str, str]]:
        """(item, fix command) for each required item that is absent."""
        missing: list[tuple[str, str]] = []
        for name, present in self.entry_points.items():
            if not present:
                missing.append(
                    (
                        f"boneyard.apps entry point {name!r}",
                        "install the editable packages: .venv/bin/python -m pip install -e "
                        "./skeleton-core -e ./app1-yard-dispatcher -e ./app2-drone-dfr-utm",
                    )
                )
        for path, present in self.builds.items():
            if not present:
                missing.append((f"UI build file {path}", f"npm --prefix {_ui_dir(path)} run build"))
        for path, present in self.node_modules.items():
            if not present:
                ui_dir = path[: -len("/node_modules")]
                missing.append((f"{ui_dir}/node_modules", f"npm --prefix {ui_dir} ci"))
        if not self.port_free:
            missing.append(
                (
                    f"port {self.port} is already in use on {LOOPBACK}",
                    "retry with --port auto",
                )
            )
        return missing


def _ui_dir(build_file: str) -> str:
    return build_file.rsplit("/dist/", 1)[0]


def _installed_entry_point_names() -> set[str]:
    try:
        entries = importlib.metadata.entry_points(group="boneyard.apps")
    except Exception:
        return set()
    return {entry.name for entry in entries}


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((LOOPBACK, port))
        except OSError:
            return False
    return True


def preflight(
    repo_root: Path, app: str, port: int | str, environ: Mapping[str, str]
) -> PreflightReport:
    """Check the launcher prerequisites without starting anything.

    `port` may be the string "auto"; the reported port is then a free port chosen
    here. No environment value is read into the report: LLM settings are presence
    booleans only.
    """
    installed = _installed_entry_point_names()
    entry_points = {name: name in installed for name in APPS}

    builds: dict[str, bool] = {}
    node_modules: dict[str, bool] = {}
    for directory, files, _command in required_builds(repo_root, app):
        for name in files:
            relative = (directory / name).relative_to(repo_root)
            builds[str(relative)] = (directory / name).is_file()
        ui_dir = directory.parent
        modules = ui_dir / "node_modules"
        node_modules[str(modules.relative_to(repo_root))] = modules.is_dir()

    selected = _free_port() if isinstance(port, str) else port
    broker_mode = "external" if environ.get("BONEYARD_BROKER_URL") else "embedded"
    return PreflightReport(
        app=app,
        port=selected,
        broker_mode=broker_mode,
        entry_points=entry_points,
        builds=builds,
        node_modules=node_modules,
        port_free=_port_is_free(selected),
        llm_provider_present="BONEYARD_LLM_PROVIDER" in environ,
        llm_model_present="BONEYARD_LLM_MODEL" in environ,
        llm_key_present="BONEYARD_LLM_API_KEY" in environ,
        llm_base_url_present="BONEYARD_LLM_BASE_URL" in environ,
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK, 0))
        return int(sock.getsockname()[1])


def print_preflight(report: PreflightReport) -> None:
    """Print the report. Only booleans and paths are printed, never environment values."""
    print(f"App: {report.app}")
    print(f"Broker_Mode: {report.broker_mode}")
    for name, present in report.entry_points.items():
        print(f"entry point {name}: {'present' if present else 'MISSING'}")
    for path, present in report.builds.items():
        print(f"UI build {path}: {'present' if present else 'MISSING'}")
    for path, present in report.node_modules.items():
        print(f"node_modules {path}: {'present' if present else 'MISSING'}")
    print(f"port {report.port} free on {LOOPBACK}: {'yes' if report.port_free else 'no'}")
    print(f"LLM provider configured: {'yes' if report.llm_provider_present else 'no'}")
    print(f"LLM model configured: {'yes' if report.llm_model_present else 'no'}")
    print(f"LLM API key configured: {'yes' if report.llm_key_present else 'no'}")
    print(f"LLM base URL configured: {'yes' if report.llm_base_url_present else 'no'}")
    for item, fix in report.missing_items():
        print(f"Missing: {item}\n  Fix it with: {fix}")


def main(
    argv: Sequence[str] | None = None,
    *,
    repo_root: Path = REPO_ROOT,
    child_cmd: Sequence[str] | None = None,
) -> int:
    args = parse_args(argv)
    if args.doctor:
        report = preflight(repo_root, args.app, args.port, os.environ)
        print_preflight(report)
        return 0 if report.ok else 1

    report = preflight(repo_root, args.app, args.port, os.environ)
    if not report.ok:
        # A busy fixed port cannot be fixed by --build, so stop before building.
        if not report.port_free:
            report_preflight_missing(report)
            return 1
        if not args.build:
            report_preflight_missing(report)
            return 1
        if not run_preflight_builds(report, repo_root):
            return 1
        report = preflight(repo_root, args.app, args.port, os.environ)
        if not report.ok:
            report_preflight_missing(report)
            return 1

    # preflight resolved `auto` to a free port; reuse it so the port is not chosen twice.
    port = report.port
    url = f"http://{LOOPBACK}:{port}/"
    command = (
        list(child_cmd)
        if child_cmd is not None
        else [sys.executable, "-m", "core_engine", "--host", LOOPBACK, "--port", str(port)]
    )
    proc, tail = start_child(
        command, repo_root, child_env(os.environ, args.app, args.broker_url, fast=args.fast)
    )
    stop = threading.Event()
    previous = _install_stop_handlers(stop)
    try:
        ready = wait_ready(url, proc, cancelled=stop.is_set)
        if stop.is_set():
            return _clean_exit(stop_child(proc, tail))
        if not ready:
            exited = proc.poll() is not None
            code = stop_child(proc, tail)
            if exited:
                print(f"Core_Engine exited during startup with status {code}.", file=sys.stderr)
            else:
                print(
                    f"Dashboard did not answer HTTP 200 at {url} within {READY_TIMEOUT_S:.0f} s.",
                    file=sys.stderr,
                )
            print_tail(tail)
            return 1

        print(f"Dashboard: {url}", flush=True)
        prompt_open_browser(args.open, url)
        titles = fetch_preset_titles(port)
        if titles:
            print("Demo scenarios:", flush=True)
            for title in titles:
                print(f"  - {title}", flush=True)
        print("Press Ctrl-C to stop.", flush=True)

        while proc.poll() is None and not stop.is_set():
            stop.wait(0.5)
        if stop.is_set():
            return _clean_exit(stop_child(proc, tail))

        code = stop_child(proc, tail)
        print(f"Core_Engine exited unexpectedly with status {code}.", file=sys.stderr)
        print_tail(tail)
        return 1
    finally:
        _restore_handlers(previous)
        if proc.poll() is None:
            stop_child(proc, tail)


if __name__ == "__main__":
    raise SystemExit(main())
