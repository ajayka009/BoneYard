"""Tests for scripts/rehearse_llm.py, the manual LLM rehearsal (task 38.2).

The script runs in a subprocess. A stub `langchain_openai` module is injected through a
temporary `PYTHONPATH` directory, so no provider package is imported and no network
connection is opened. The stub records its constructor arguments and the prompt to a JSON
file. All BONEYARD_* variables are removed from the child environment, and the key used
here is a test-only sentinel value.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "rehearse_llm.py"

KEY = "sk-test-REHEARSE-SENTINEL-9f2c"  # test-only value, not a credential
MODEL = "rehearsal-test-model"
BASE_URL = "https://llm.example.test/v1"
SIM_ENV = {"BONEYARD_RUN_MODE": "SIM", "BONEYARD_APP": "app1"}

_STUB_PROVIDER = '''
import json
import os


def _plain(value):
    if hasattr(value, "get_secret_value"):
        return value.get_secret_value()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


class _Reply:
    content = "OK"


class ChatOpenAI:
    def __init__(self, **kwargs):
        self._record = {"kwargs": {key: _plain(value) for key, value in kwargs.items()}}
        self._write()

    def _write(self):
        path = os.environ.get("REHEARSE_STUB_RECORD")
        if path:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(self._record, handle)

    def bind_tools(self, tools, **kwargs):
        return self

    def bind(self, **kwargs):
        return self

    def invoke(self, prompt, *args, **kwargs):
        self._record["prompt"] = prompt
        self._write()
        return _Reply()
'''


def _write_stub_provider(root: Path) -> None:
    package = root / "langchain_openai"
    package.mkdir()
    (package / "__init__.py").write_text(_STUB_PROVIDER, encoding="utf-8")


def _child_env(stub_root: Path, **extra: str) -> dict[str, str]:
    """A clean environment: no BONEYARD_* values, the stub provider first on PYTHONPATH."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("BONEYARD_")
    }
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(stub_root) + (os.pathsep + existing if existing else "")
    env.update(SIM_ENV)
    env.update(extra)
    return env


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def test_success_prints_latency_and_never_prints_the_key(tmp_path: Path) -> None:
    _write_stub_provider(tmp_path)
    record = tmp_path / "record.json"
    env = _child_env(
        tmp_path,
        BONEYARD_LLM_PROVIDER="openai-compatible",
        BONEYARD_LLM_BASE_URL=BASE_URL,
        BONEYARD_LLM_MODEL=MODEL,
        BONEYARD_LLM_API_KEY=KEY,
        REHEARSE_STUB_RECORD=str(record),
    )

    result = _run(env)

    assert result.returncode == 0, result.stderr
    assert "LLM rehearsal OK" in result.stdout
    assert re.search(r"latency=\d+\.\d+ s", result.stdout)
    assert "provider=openai-compatible" in result.stdout
    assert MODEL in result.stdout
    assert KEY not in result.stdout
    assert KEY not in result.stderr

    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["prompt"] == "Reply with OK"
    assert data["kwargs"]["model"] == MODEL
    assert data["kwargs"]["base_url"] == BASE_URL
    assert data["kwargs"]["api_key"] == KEY
    assert data["kwargs"]["timeout"] == 15.0
    assert data["kwargs"]["max_retries"] == 0


def test_missing_setting_exits_1_and_is_named_without_the_key(tmp_path: Path) -> None:
    _write_stub_provider(tmp_path)
    env = _child_env(
        tmp_path,
        BONEYARD_LLM_PROVIDER="openai-compatible",
        BONEYARD_LLM_BASE_URL=BASE_URL,
        BONEYARD_LLM_MODEL=MODEL,
        # BONEYARD_LLM_API_KEY is deliberately absent.
    )

    result = _run(env)

    assert result.returncode == 1
    output = result.stdout + result.stderr
    assert "BONEYARD_LLM_API_KEY" in output
    assert KEY not in output
    assert "Traceback" not in output


def test_no_llm_configured_names_the_provider_and_key(tmp_path: Path) -> None:
    _write_stub_provider(tmp_path)

    result = _run(_child_env(tmp_path))

    assert result.returncode == 1
    output = result.stdout + result.stderr
    assert "BONEYARD_LLM_PROVIDER" in output
    assert "BONEYARD_LLM_API_KEY" in output
    assert "Traceback" not in output
