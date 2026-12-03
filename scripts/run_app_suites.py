#!/usr/bin/env python3
"""Run the App 1 and App 2 suites after a skeleton-core change (Test_Hook, Requirements 21.9-21.12).

Usage, with the workspace interpreter (not `uv run`):

    .venv/bin/python scripts/run_app_suites.py [--trigger save|create|delete|manual]

Behavior:

- One run at a time. `.kiro/hooks/.run.lock` holds the PID of the active run. A newer invocation
  sends SIGTERM to that run and takes the lock, so a burst of saves produces one report.
- Runs the App 1 suite, then the App 2 suite, with the `hook` Hypothesis profile and
  `-m "not scenario_slow"`. Both run even when the first one fails.
- Parses each JUnit XML for counts and failing test names. Pulls Hypothesis falsifying examples,
  `@reproduce_failure` blobs, and seeds out of the output.
- A suite that exits abnormally (killed by a signal, pytest exit code 2-5, missing or unreadable
  JUnit XML, no tests run) counts as failed, and its stderr is reported.
- Writes `test-reports/core-change-latest.md`. Exits 0 only when both suites pass, 1 when a suite
  fails, and 3 when a newer trigger superseded this run.

Standard library only. The app suites need no network, credentials, LLM, or devices.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCK_PATH = REPO_ROOT / ".kiro" / "hooks" / ".run.lock"
REPORT_DIR = REPO_ROOT / "test-reports"
REPORT_PATH = REPORT_DIR / "core-change-latest.md"
LOG_DIR = REPORT_DIR / "core-change-logs"

# (label, test path relative to the repo root, file slug)
SUITES: tuple[tuple[str, str, str], ...] = (
    ("App 1 (yard_dispatcher)", "app1-yard-dispatcher/tests", "app1"),
    ("App 2 (drone_dfr_utm)", "app2-drone-dfr-utm/tests", "app2"),
)
PYTEST_FLAGS: tuple[str, ...] = (
    "-m",
    "not scenario_slow",
    "--hypothesis-profile=hook",
    "--hypothesis-show-statistics",
    "-p",
    "no:cacheprovider",
)
TRIGGERS: tuple[str, ...] = ("save", "create", "delete", "manual")
SUPERSEDE_WAIT_S = 10.0
STOP_WAIT_S = 10.0
STDERR_TAIL_LINES = 40

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_SUPERSEDED = 3

PYTEST_EXIT_MEANING = {
    2: "interrupted (collection errors count here)",
    3: "internal pytest error",
    4: "pytest usage error",
    5: "no tests collected",
}

# Hypothesis wording varies by version: "Falsifying example:" (older) or "Failing test case:".
FALSIFY_RE = re.compile(r"(?:Falsifying[^\n]*example|Failing test case)[^\n]*")
BLOB_RE = re.compile(r"@reproduce_failure\([^)]*\)")
SEED_RE = re.compile(r"(?:hypothesis-seed[= ]+|\bseed[=:]\s*)(\d+)")
EXAMPLE_STOP_PREFIXES = ("You can reproduce", "Hypothesis", "_____", "=====", "FAILED")
# pytest prefixes assertion-detail lines in its output with "E" and padding.
PYTEST_E_PREFIX_RE = re.compile(r"^E(?: {3,8}|$)")


class Superseded(Exception):
    """A newer invocation took over the lock and asked this run to stop."""


@dataclass(frozen=True)
class HypothesisFailure:
    example: str
    blob: str | None
    seed: str | None


@dataclass
class SuiteResult:
    label: str
    rel_path: str
    returncode: int | None = None
    duration_s: float = 0.0
    counts: dict[str, int] = field(default_factory=dict)
    failing: list[str] = field(default_factory=list)
    hypothesis: list[HypothesisFailure] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    stderr_tail: str = ""
    passed: bool = False
    seed: int = 0


@dataclass
class JunitSummary:
    tests: int
    failures: int
    errors: int
    skipped: int
    failing: list[str]
    failure_texts: list[str]


# --------------------------------------------------------------------------------------------
# Lock file: one run at a time, a newer trigger supersedes the older run.
# --------------------------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_lock() -> dict[str, object] | None:
    try:
        data = json.loads(LOCK_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(data, dict) and isinstance(data.get("pid"), int):
        return data
    return None


def _on_sigterm(signum: int, frame: object) -> None:
    raise Superseded()


def acquire_lock(trigger: str) -> None:
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    previous = _read_lock()
    old_pid = int(previous["pid"]) if previous is not None else None
    if old_pid is not None and old_pid != os.getpid() and _pid_alive(old_pid):
        print(f"Newer trigger '{trigger}': stopping run {old_pid} ({previous.get('trigger')})")
        os.kill(old_pid, signal.SIGTERM)
        deadline = time.monotonic() + SUPERSEDE_WAIT_S
        while _pid_alive(old_pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        if _pid_alive(old_pid):
            raise RuntimeError(f"run {old_pid} did not stop within {SUPERSEDE_WAIT_S:.0f} s")
    LOCK_PATH.write_text(
        json.dumps({"pid": os.getpid(), "trigger": trigger, "started": time.time()}) + "\n"
    )


def release_lock() -> None:
    current = _read_lock()
    if current is not None and current["pid"] == os.getpid():
        LOCK_PATH.unlink(missing_ok=True)


# --------------------------------------------------------------------------------------------
# Output parsing
# --------------------------------------------------------------------------------------------


def parse_junit(path: Path) -> JunitSummary:
    root = ET.parse(path).getroot()
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for suite in root.iter("testsuite"):
        for key in totals:
            totals[key] += int(suite.get(key, "0"))
    failing: list[str] = []
    failure_texts: list[str] = []
    for case in root.iter("testcase"):
        for kind in ("failure", "error"):
            element = case.find(kind)
            if element is not None:
                failing.append(f"{case.get('classname', '')}::{case.get('name', '')}")
                parts = (element.get("message"), element.text)
                failure_texts.append("\n".join(part for part in parts if part))
                break
    return JunitSummary(
        tests=totals["tests"],
        failures=totals["failures"],
        errors=totals["errors"],
        skipped=totals["skipped"],
        failing=failing,
        failure_texts=failure_texts,
    )


def _example_block(text: str, start: int) -> str:
    """Return the falsifying-example lines that begin at `start`, without pytest's `E` markers."""
    lines: list[str] = []
    for raw in text[start : start + 5000].splitlines()[:25]:
        line = PYTEST_E_PREFIX_RE.sub("", raw, count=1).rstrip()
        if not line.strip() or line.lstrip().startswith(EXAMPLE_STOP_PREFIXES):
            break
        lines.append(line)
    return "\n".join(lines)


def extract_hypothesis(texts: list[str], run_seed: int) -> list[HypothesisFailure]:
    """Pull falsifying examples, reproduce blobs, and seeds out of the output.

    The seed is the one pinned for this run with `--hypothesis-seed`, unless the output names one.
    """
    found: list[HypothesisFailure] = []
    seen: set[str] = set()
    for text in texts:
        for match in FALSIFY_RE.finditer(text):
            example = _example_block(text, match.start())
            key = " ".join(example.split())
            if not key or key in seen:
                continue
            seen.add(key)
            window = text[match.start() : match.start() + 4000]
            blob = BLOB_RE.search(window)
            seed = SEED_RE.search(window)
            found.append(
                HypothesisFailure(
                    example=example,
                    blob=blob.group(0) if blob else None,
                    seed=seed.group(1) if seed else str(run_seed),
                )
            )
    return found


def _tail(text: str, lines: int) -> str:
    return "\n".join(text.splitlines()[-lines:])


# --------------------------------------------------------------------------------------------
# Running suites
# --------------------------------------------------------------------------------------------


def _signal_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, sig)


def _stop_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    _signal_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=STOP_WAIT_S)
    except subprocess.TimeoutExpired:
        _signal_group(proc, signal.SIGKILL)
        proc.wait()


def run_suite(label: str, rel_path: str, slug: str, seed: int) -> SuiteResult:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    xml_path = LOG_DIR / f"{slug}.junit.xml"
    out_path = LOG_DIR / f"{slug}.stdout.log"
    err_path = LOG_DIR / f"{slug}.stderr.log"
    xml_path.unlink(missing_ok=True)  # a leftover XML must not hide a missing one

    result = SuiteResult(label=label, rel_path=rel_path, seed=seed)
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        rel_path,
        *PYTEST_FLAGS,
        f"--hypothesis-seed={seed}",
        f"--junitxml={xml_path}",
    ]

    started = time.monotonic()
    with out_path.open("w") as out, err_path.open("w") as err:
        proc = subprocess.Popen(
            cmd, cwd=REPO_ROOT, stdout=out, stderr=err, start_new_session=True
        )
        try:
            returncode = proc.wait()
        except BaseException:
            _stop_group(proc)
            raise
    result.duration_s = time.monotonic() - started
    result.returncode = returncode

    stdout_text = out_path.read_text(errors="replace")
    result.stderr_tail = _tail(err_path.read_text(errors="replace"), STDERR_TAIL_LINES)

    if returncode < 0:
        result.problems.append(f"killed by signal {-returncode}")
    elif returncode in PYTEST_EXIT_MEANING:
        result.problems.append(
            f"pytest exit code {returncode}: {PYTEST_EXIT_MEANING[returncode]}"
        )
    elif returncode not in (0, 1):
        result.problems.append(f"unexpected pytest exit code {returncode}")

    texts = [stdout_text]
    junit: JunitSummary | None = None
    if not xml_path.is_file():
        result.problems.append("JUnit XML was not written")
    else:
        try:
            junit = parse_junit(xml_path)
        except ET.ParseError as exc:
            result.problems.append(f"JUnit XML unreadable: {exc}")

    if junit is not None:
        result.counts = {
            "tests": junit.tests,
            "failures": junit.failures,
            "errors": junit.errors,
            "skipped": junit.skipped,
        }
        result.failing = junit.failing
        texts.extend(junit.failure_texts)
        if junit.tests == 0:
            result.problems.append("no tests ran")
        if returncode == 0 and (junit.failures or junit.errors):
            result.problems.append("pytest exited 0 but JUnit XML reports failures")
        if returncode == 1 and not junit.failing:
            result.problems.append("pytest exited 1 but JUnit XML names no failing test")

    result.hypothesis = extract_hypothesis(texts, seed)
    result.passed = (
        returncode == 0 and junit is not None and not junit.failing and not result.problems
    )
    return result


# --------------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------------


def _counts_line(result: SuiteResult) -> str:
    c = result.counts
    if not c:
        return "no JUnit counts"
    return (
        f"{c['tests']} tests, {c['failures']} failed, {c['errors']} errors, "
        f"{c['skipped']} skipped"
    )


def _hypothesis_lines(result: SuiteResult) -> list[str]:
    lines: list[str] = []
    for item in result.hypothesis:
        lines.append(f"  falsifying example:\n{_indent(item.example, '    ')}")
        lines.append(f"  reproduce: {item.blob or 'not reported'}")
        lines.append(f"  seed: {item.seed or 'not reported'}")
    return lines


def _indent(text: str, prefix: str) -> str:
    return "\n".join(prefix + line for line in text.splitlines())


def print_summary(results: list[SuiteResult]) -> None:
    for r in results:
        status = "PASSED" if r.passed else "FAILED"
        print(f"{r.label}: {status} - {_counts_line(r)} ({r.duration_s:.1f} s)")
        for name in r.failing:
            print(f"  FAILED {name}")
        for problem in r.problems:
            print(f"  problem: {problem}")
        for line in _hypothesis_lines(r):
            print(line)
        if not r.passed and r.stderr_tail:
            print("  stderr (tail):")
            print(_indent(r.stderr_tail, "    "))


def render_report(trigger: str, started: dt.datetime, results: list[SuiteResult]) -> str:
    overall = "PASSED" if all(r.passed for r in results) else "FAILED"
    out = [
        "# App suites run (Test_Hook)",
        "",
        f"- Trigger: `{trigger}`",
        f"- Started: {started.isoformat(timespec='seconds')}",
        f"- Result: **{overall}**",
        "",
    ]
    for r in results:
        out.append(f"## {r.label}: {'PASSED' if r.passed else 'FAILED'}")
        out.append("")
        out.append(f"- Path: `{r.rel_path}`")
        out.append(f"- Counts: {_counts_line(r)}")
        out.append(f"- Exit code: {r.returncode}")
        out.append(f"- Duration: {r.duration_s:.1f} s")
        out.append(f"- Hypothesis seed: {r.seed}")
        if r.failing:
            out.append("- Failing tests:")
            out.extend(f"  - `{name}`" for name in r.failing)
        if r.problems:
            out.append("- Problems:")
            out.extend(f"  - {p}" for p in r.problems)
        if r.hypothesis:
            out.append("- Hypothesis failures:")
            out.append("")
            out.append("```text")
            out.extend(_hypothesis_lines(r))
            out.append("```")
        if not r.passed and r.stderr_tail:
            out.append("")
            out.append("stderr (tail):")
            out.append("")
            out.append("```text")
            out.append(r.stderr_tail)
            out.append("```")
        out.append("")
    return "\n".join(out)


# --------------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--trigger", choices=TRIGGERS, default="manual")
    args = parser.parse_args(argv)

    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        acquire_lock(args.trigger)
        started = dt.datetime.now().astimezone()
        seed = secrets.randbelow(2**31)
        results: list[SuiteResult] = []
        for label, rel_path, slug in SUITES:
            print(f"Running {label} ({rel_path}) with hypothesis seed {seed} ...", flush=True)
            results.append(run_suite(label, rel_path, slug, seed))

        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(render_report(args.trigger, started, results))
        print_summary(results)
        print(f"Report written to {REPORT_PATH.relative_to(REPO_ROOT)}")
        passed = all(r.passed for r in results)
        print("RESULT: PASSED" if passed else "RESULT: FAILED")
        return EXIT_PASS if passed else EXIT_FAIL
    except Superseded:
        print("Run superseded by a newer trigger; no report written.", file=sys.stderr)
        return EXIT_SUPERSEDED
    finally:
        release_lock()


if __name__ == "__main__":
    sys.exit(main())
