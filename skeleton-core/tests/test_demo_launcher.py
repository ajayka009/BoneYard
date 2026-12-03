"""Unit tests for scripts/demo.py, the one-command Demo_Launcher.

scripts/demo.py is a script, not a package, so it is loaded by file path.
The tests use a sentinel API key and never read real credentials.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_PATH = REPO_ROOT / "scripts" / "demo.py"

CORE_BUILD_CMD = "npm --prefix skeleton-core/ui_components/web run build"
CORE_DIST = "skeleton-core/ui_components/web/dist"
APP_FOLDERS = {"app1": "app1-yard-dispatcher", "app2": "app2-drone-dfr-utm"}
TEST_API_KEY = "sk-test-DEMO-LAUNCHER-SENTINEL-7f3a"


def _load_demo() -> ModuleType:
    spec = importlib.util.spec_from_file_location("demo_launcher_under_test", DEMO_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


demo = _load_demo()


def _write_files(root: Path, folder: str, names: tuple[str, ...]) -> None:
    directory = root / folder
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text("built\n", encoding="utf-8")


def _write_complete_builds(root: Path, app: str) -> None:
    _write_files(root, CORE_DIST, ("index.html", "boneyard-ui.js"))
    _write_files(root, f"{APP_FOLDERS[app]}/ui/dist", ("panels.js", "theme.css"))


@pytest.mark.parametrize("argv", [[], ["--app", "app3"], ["--app", ""]])
def test_bad_or_missing_app_exits_2_with_usage(argv, tmp_path, capsys):
    with pytest.raises(SystemExit) as excinfo:
        demo.main(argv, repo_root=tmp_path)
    assert excinfo.value.code == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize("app", ["app1", "app2"])
def test_required_builds_points_at_core_and_app_outputs(app):
    builds = demo.required_builds(REPO_ROOT, app)
    folder = APP_FOLDERS[app]

    directories = [directory for directory, _files, _command in builds]
    assert directories == [REPO_ROOT / CORE_DIST, REPO_ROOT / folder / "ui" / "dist"]
    assert all(directory.is_absolute() for directory in directories)

    assert builds[0][1] == ("index.html", "boneyard-ui.js")
    assert builds[0][2] == CORE_BUILD_CMD
    assert builds[1][1] == ("panels.js", "theme.css")
    assert builds[1][2] == f"npm --prefix {folder}/ui run build"


def test_missing_builds_lists_only_absent_files(tmp_path):
    _write_files(tmp_path, CORE_DIST, ("index.html",))
    _write_files(tmp_path, "app1-yard-dispatcher/ui/dist", ("panels.js", "theme.css"))

    missing = demo.missing_builds(demo.required_builds(tmp_path, "app1"))

    assert missing == [(tmp_path / CORE_DIST, ("boneyard-ui.js",), CORE_BUILD_CMD)]


def test_missing_builds_lists_every_build_when_nothing_is_built(tmp_path):
    missing = demo.missing_builds(demo.required_builds(tmp_path, "app2"))

    assert [files for _directory, files, _command in missing] == [
        ("index.html", "boneyard-ui.js"),
        ("panels.js", "theme.css"),
    ]


def test_missing_builds_is_empty_when_complete(tmp_path):
    _write_complete_builds(tmp_path, "app2")

    assert demo.missing_builds(demo.required_builds(tmp_path, "app2")) == []


def test_child_env_forces_sim_and_embedded_broker_without_url():
    base = {"PATH": "/usr/bin", "BONEYARD_RUN_MODE": "HARDWARE"}

    env = demo.child_env(base, "app1", None)

    assert env["BONEYARD_RUN_MODE"] == "SIM"
    assert env["BONEYARD_APP"] == "app1"
    assert env["BONEYARD_BROKER_MODE"] == "embedded"
    assert "BONEYARD_BROKER_URL" not in env
    assert env["PATH"] == "/usr/bin"
    assert base["BONEYARD_RUN_MODE"] == "HARDWARE"


def test_child_env_embedded_mode_drops_inherited_broker_url():
    base = {"BONEYARD_BROKER_URL": "mqtt://old:1883"}

    env = demo.child_env(base, "app1", None)

    assert "BONEYARD_BROKER_URL" not in env


def test_child_env_with_broker_url_switches_to_external():
    env = demo.child_env({}, "app2", "mqtt://broker.example:1883")

    assert env["BONEYARD_BROKER_MODE"] == "external"
    assert env["BONEYARD_BROKER_URL"] == "mqtt://broker.example:1883"
    assert env["BONEYARD_APP"] == "app2"


def test_broker_url_argument_feeds_child_env():
    args = demo.parse_args(["--app", "app2", "--broker-url", "mqtt://127.0.0.1:1883"])

    env = demo.child_env({}, args.app, args.broker_url)

    assert env["BONEYARD_BROKER_MODE"] == "external"
    assert env["BONEYARD_BROKER_URL"] == "mqtt://127.0.0.1:1883"


def test_child_env_passes_llm_settings_through_unchanged():
    base = {
        "BONEYARD_LLM_API_KEY": TEST_API_KEY,
        "BONEYARD_LLM_PROVIDER": "anthropic",
        "BONEYARD_LLM_MODEL": "sentinel-model",
    }

    env = demo.child_env(base, "app1", None)

    assert env["BONEYARD_LLM_API_KEY"] == TEST_API_KEY
    assert env["BONEYARD_LLM_PROVIDER"] == "anthropic"
    assert env["BONEYARD_LLM_MODEL"] == "sentinel-model"


def test_main_without_builds_prints_both_npm_commands_and_exits_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BONEYARD_LLM_API_KEY", TEST_API_KEY)
    _entry_points(monkeypatch)
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)

    code = demo.main(["--app", "app1"], repo_root=tmp_path)

    captured = capsys.readouterr()
    assert code == 1
    assert f"Build it with: {CORE_BUILD_CMD}" in captured.err
    assert "Build it with: npm --prefix app1-yard-dispatcher/ui run build" in captured.err
    assert "npm --prefix skeleton-core/ui_components/web ci" in captured.err
    assert "npm --prefix app1-yard-dispatcher/ui ci" in captured.err
    assert TEST_API_KEY not in captured.out + captured.err


def test_main_with_failing_child_exits_1_and_leaves_no_child_running(tmp_path, monkeypatch, capsys):
    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch)
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)
    monkeypatch.setenv("BONEYARD_LLM_API_KEY", TEST_API_KEY)
    started = []
    real_start_child = demo.start_child

    def recording_start_child(command, cwd, env):
        proc, tail = real_start_child(command, cwd, env)
        started.append(proc)
        return proc, tail

    monkeypatch.setattr(demo, "start_child", recording_start_child)

    code = demo.main(
        ["--app", "app1"],
        repo_root=tmp_path,
        child_cmd=[sys.executable, "-c", "import sys; sys.exit(3)"],
    )

    captured = capsys.readouterr()
    assert code == 1
    assert len(started) == 1
    assert started[0].poll() is not None
    assert started[0].returncode == 3
    assert "exited during startup with status 3" in captured.err
    assert TEST_API_KEY not in captured.out + captured.err
def test_child_env_fast_sets_step_interval_and_overwatch_when_absent():
    env = demo.child_env({}, "app2", None, fast=True)

    assert env["BONEYARD_SIM_STEP_INTERVAL_S"] == "0.5"
    assert env["BONEYARD_OVERWATCH_DURATION_S"] == "5"


def test_child_env_fast_never_overwrites_an_explicit_environment_value():
    base = {"BONEYARD_OVERWATCH_DURATION_S": "30"}

    env = demo.child_env(base, "app2", None, fast=True)

    assert env["BONEYARD_OVERWATCH_DURATION_S"] == "30"
    assert env["BONEYARD_SIM_STEP_INTERVAL_S"] == "0.5"
    assert base["BONEYARD_OVERWATCH_DURATION_S"] == "30"


def test_child_env_without_fast_leaves_both_keys_absent():
    env = demo.child_env({}, "app1", None)

    assert "BONEYARD_SIM_STEP_INTERVAL_S" not in env
    assert "BONEYARD_OVERWATCH_DURATION_S" not in env


def test_parse_args_fast_defaults_false_and_is_set_by_flag():
    assert demo.parse_args(["--app", "app1"]).fast is False
    assert demo.parse_args(["--app", "app1", "--fast"]).fast is True


def test_help_mentions_app2_default_overwatch_duration(capsys):
    with pytest.raises(SystemExit) as excinfo:
        demo.parse_args(["--app", "app1", "--help"])

    assert excinfo.value.code == 0
    assert "120 s" in capsys.readouterr().out


class _FakeStdin:
    def __init__(self, text: str, *, tty: bool) -> None:
        self._text = text
        self._tty = tty
        self.read_calls = 0

    def isatty(self) -> bool:
        return self._tty

    def readline(self) -> str:
        self.read_calls += 1
        return self._text


def test_parse_args_open_defaults_to_ask_and_accepts_choices():
    assert demo.parse_args(["--app", "app1"]).open == "ask"
    assert demo.parse_args(["--app", "app1", "--open", "yes"]).open == "yes"
    assert demo.parse_args(["--app", "app1", "--open", "no"]).open == "no"
    with pytest.raises(SystemExit) as excinfo:
        demo.parse_args(["--app", "app1", "--open", "maybe"])
    assert excinfo.value.code == 2


def test_open_ask_without_tty_reads_nothing_and_opens_nothing():
    stdin = _FakeStdin("y\n", tty=False)
    opened = []

    assert demo.prompt_open_browser("ask", "http://127.0.0.1:8000/", stdin=stdin, opener=opened.append) is False
    assert stdin.read_calls == 0
    assert opened == []


def test_open_ask_with_tty_and_empty_answer_opens():
    stdin = _FakeStdin("\n", tty=True)
    opened = []

    assert demo.prompt_open_browser("ask", "http://127.0.0.1:8000/", stdin=stdin, opener=opened.append) is True
    assert opened == ["http://127.0.0.1:8000/"]


@pytest.mark.parametrize("answer", ["n\n", "no\n", "N\n", "later\n"])
def test_open_ask_with_tty_and_non_affirmative_answer_does_not_open(answer):
    stdin = _FakeStdin(answer, tty=True)
    opened = []

    assert demo.prompt_open_browser("ask", "http://127.0.0.1:8000/", stdin=stdin, opener=opened.append) is False
    assert opened == []


@pytest.mark.parametrize("answer", ["y\n", "Y\n", "yes\n", "YES\n"])
def test_open_ask_with_tty_and_affirmative_answer_opens(answer):
    stdin = _FakeStdin(answer, tty=True)
    opened = []

    assert demo.prompt_open_browser("ask", "http://127.0.0.1:8000/", stdin=stdin, opener=opened.append) is True
    assert opened == ["http://127.0.0.1:8000/"]


def test_open_yes_opens_without_reading_and_open_no_never_opens():
    stdin = _FakeStdin("\n", tty=True)
    opened = []

    assert demo.prompt_open_browser("yes", "http://127.0.0.1:8000/", stdin=stdin, opener=opened.append) is True
    assert demo.prompt_open_browser("no", "http://127.0.0.1:8000/", stdin=stdin, opener=opened.append) is False
    assert stdin.read_calls == 0
    assert opened == ["http://127.0.0.1:8000/"]


def test_open_ask_without_tty_never_calls_input(monkeypatch):
    import builtins
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    def forbidden_input(*args, **kwargs):
        raise AssertionError("input() must not be called when stdin is not a tty")

    monkeypatch.setattr(builtins, "input", forbidden_input)

    assert demo.prompt_open_browser("ask", "http://127.0.0.1:8000/", opener=lambda url: None) is False


def test_main_prompts_only_after_the_dashboard_answers(tmp_path, monkeypatch):
    import signal

    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch)
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)
    events = []

    class _Proc:
        returncode = 0

        def poll(self):
            return None

    class _Tail:
        def join(self, timeout):
            return None

        def lines(self):
            return []

    def fake_prompt(mode, url, **kwargs):
        events.append((mode, url))
        signal.raise_signal(signal.SIGINT)
        return False

    monkeypatch.setattr(demo, "start_child", lambda command, cwd, env: (_Proc(), _Tail()))
    monkeypatch.setattr(demo, "wait_ready", lambda url, proc, **kwargs: events.append("ready") or True)
    monkeypatch.setattr(demo, "stop_child", lambda proc, tail: 0)
    monkeypatch.setattr(demo, "fetch_preset_titles", lambda port: [])
    monkeypatch.setattr(demo, "prompt_open_browser", fake_prompt)

    assert demo.main(["--app", "app1", "--open", "no"], repo_root=tmp_path) == 0
    assert events == ["ready", ("no", "http://127.0.0.1:8000/")]
DOCTOR_API_KEY = "sk-test-DOCTOR-SENTINEL-9b21"


def _write_complete_tree(root: Path, app: str) -> None:
    _write_complete_builds(root, app)
    (root / CORE_DIST.rsplit("/", 1)[0] / "node_modules").mkdir(parents=True, exist_ok=True)
    app_ui = root / APP_FOLDERS[app] / "ui"
    (app_ui / "node_modules").mkdir(parents=True, exist_ok=True)


def _entry_points(monkeypatch, names=("app1", "app2")):
    class _EntryPoint:
        def __init__(self, name):
            self.name = name

    monkeypatch.setattr(
        demo.importlib.metadata,
        "entry_points",
        lambda group=None: [_EntryPoint(name) for name in names],
    )


def test_preflight_complete_tree_is_ok_and_reports_only_booleans(tmp_path, monkeypatch):
    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch)
    env = {
        "BONEYARD_LLM_PROVIDER": "anthropic",
        "BONEYARD_LLM_MODEL": "sentinel-model",
        "BONEYARD_LLM_API_KEY": DOCTOR_API_KEY,
        "BONEYARD_LLM_BASE_URL": "https://user:pw@example.invalid/v1",
        "BONEYARD_BROKER_URL": "mqtt://127.0.0.1:1883",
    }

    report = demo.preflight(tmp_path, "app1", 8123, env)

    assert report.ok is True
    assert report.missing_items() == []
    assert report.app == "app1"
    assert report.port == 8123
    assert report.port_free is True
    assert report.broker_mode == "external"
    assert report.entry_points == {"app1": True, "app2": True}
    assert all(report.builds.values())
    assert set(report.builds) == {
        f"{CORE_DIST}/index.html",
        f"{CORE_DIST}/boneyard-ui.js",
        "app1-yard-dispatcher/ui/dist/panels.js",
        "app1-yard-dispatcher/ui/dist/theme.css",
    }
    assert set(report.node_modules) == {
        "skeleton-core/ui_components/web/node_modules",
        "app1-yard-dispatcher/ui/node_modules",
    }
    assert (report.llm_provider_present, report.llm_model_present) == (True, True)
    assert (report.llm_key_present, report.llm_base_url_present) == (True, True)
    rendered = repr(report)
    assert DOCTOR_API_KEY not in rendered
    assert "sentinel-model" not in rendered
    assert "example.invalid" not in rendered


def test_preflight_missing_entry_point_build_and_node_modules(tmp_path, monkeypatch):
    _write_complete_builds(tmp_path, "app2")
    _entry_points(monkeypatch, names=("app1",))

    report = demo.preflight(tmp_path, "app2", 8124, {})

    assert report.ok is False
    assert report.entry_points == {"app1": True, "app2": False}
    assert report.builds["app2-drone-dfr-utm/ui/dist/panels.js"] is True
    assert all(not present for present in report.node_modules.values())
    assert "boneyard.apps entry point 'app2'" in {item for item, _fix in report.missing_items()}
    assert report.broker_mode == "embedded"


def test_preflight_reports_busy_port(tmp_path, monkeypatch):
    import socket

    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((demo.LOOPBACK, 0))
        sock.listen(1)
        busy = sock.getsockname()[1]

        report = demo.preflight(tmp_path, "app1", busy, {})

    assert report.ok is False
    assert report.port_free is False
    assert (f"port {busy} is already in use on 127.0.0.1", "retry with --port auto") in report.missing_items()


def test_doctor_complete_tree_exits_0_without_starting_a_child(tmp_path, monkeypatch, capsys):
    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch)
    monkeypatch.setenv("BONEYARD_LLM_API_KEY", DOCTOR_API_KEY)
    monkeypatch.setattr(
        demo,
        "start_child",
        lambda *args, **kwargs: pytest.fail("--doctor must not start the Core_Engine"),
    )

    assert demo.main(["--app", "app1", "--doctor"], repo_root=tmp_path) == 0

    captured = capsys.readouterr()
    assert "LLM API key configured: yes" in captured.out
    assert DOCTOR_API_KEY not in captured.out + captured.err


@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        ("entry_point", "boneyard.apps entry point 'app2'"),
        ("build", "app1-yard-dispatcher/ui/dist/theme.css"),
        ("node_modules", "app1-yard-dispatcher/ui/node_modules"),
    ],
)
def test_doctor_missing_item_exits_1_and_names_it(
    tmp_path, monkeypatch, capsys, missing, expected
):
    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch, names=("app1",) if missing == "entry_point" else ("app1", "app2"))
    if missing == "build":
        (tmp_path / "app1-yard-dispatcher/ui/dist/theme.css").unlink()
    if missing == "node_modules":
        (tmp_path / "app1-yard-dispatcher/ui/node_modules").rmdir()
    monkeypatch.setattr(
        demo,
        "start_child",
        lambda *args, **kwargs: pytest.fail("--doctor must not start the Core_Engine"),
    )

    assert demo.main(["--app", "app1", "--doctor"], repo_root=tmp_path) == 1

    captured = capsys.readouterr()
    assert expected in captured.out
    assert "Fix it with:" in captured.out


def test_parse_args_doctor_flag_defaults_false():
    assert demo.parse_args(["--app", "app1"]).doctor is False
    assert demo.parse_args(["--app", "app1", "--doctor"]).doctor is True
LAUNCH_ENV_API_KEY = "sk-test-LAUNCH-PREFLIGHT-SENTINEL-4c18"


def _no_child(monkeypatch) -> None:
    monkeypatch.setattr(
        demo,
        "start_child",
        lambda *args, **kwargs: pytest.fail("a missing preflight item must start no Core_Engine"),
    )


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("entry_point", "boneyard.apps entry point 'app2'"),
        ("build", "skeleton-core/ui_components/web/dist/boneyard-ui.js"),
        ("node_modules", "app1-yard-dispatcher/ui/node_modules"),
    ],
)
def test_main_preflight_blocks_start_for_each_missing_item(
    tmp_path, monkeypatch, capsys, case, expected
):
    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch, names=("app1",) if case == "entry_point" else ("app1", "app2"))
    if case == "build":
        (tmp_path / CORE_DIST / "boneyard-ui.js").unlink()
    if case == "node_modules":
        (tmp_path / "app1-yard-dispatcher/ui/node_modules").rmdir()
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)
    _no_child(monkeypatch)

    assert demo.main(["--app", "app1"], repo_root=tmp_path) == 1

    captured = capsys.readouterr()
    assert expected in captured.err
    assert "Fix it with:" in captured.err or "Build it with:" in captured.err


def test_main_preflight_missing_entry_point_names_the_editable_install(tmp_path, monkeypatch, capsys):
    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch, names=("app1",))
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)
    _no_child(monkeypatch)

    assert demo.main(["--app", "app1"], repo_root=tmp_path) == 1

    err = capsys.readouterr().err
    assert "boneyard.apps entry point 'app2'" in err
    assert "pip install -e ./skeleton-core -e ./app1-yard-dispatcher -e ./app2-drone-dfr-utm" in err


def test_main_preflight_build_without_build_flag_prints_npm_run_build(tmp_path, monkeypatch, capsys):
    _write_complete_tree(tmp_path, "app1")
    (tmp_path / CORE_DIST / "index.html").unlink()
    _entry_points(monkeypatch)
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)
    _no_child(monkeypatch)

    assert demo.main(["--app", "app1"], repo_root=tmp_path) == 1

    err = capsys.readouterr().err
    assert "skeleton-core/ui_components/web/dist/index.html" in err
    assert "Build it with: npm --prefix skeleton-core/ui_components/web run build" in err
    assert "(or rerun with --build)" in err


def test_main_build_runs_npm_ci_before_npm_run_build_for_missing_node_modules(
    tmp_path, monkeypatch
):
    _write_complete_tree(tmp_path, "app1")
    (tmp_path / "skeleton-core/ui_components/web/node_modules").rmdir()
    (tmp_path / "app1-yard-dispatcher/ui/node_modules").rmdir()
    (tmp_path / "app1-yard-dispatcher/ui/dist/theme.css").unlink()
    _entry_points(monkeypatch)
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)
    commands: list[str] = []

    class _Result:
        returncode = 0

    def fake_run(command, cwd=None, check=False):
        commands.append(" ".join(command))
        return _Result()

    monkeypatch.setattr(demo.subprocess, "run", fake_run)
    monkeypatch.setattr(
        demo,
        "start_child",
        lambda *args, **kwargs: pytest.fail("the fake build creates no files, so no child may start"),
    )

    # The second preflight still fails (the fake build writes no files), so main
    # exits 1 without starting the child. The npm command order is what is checked.
    assert demo.main(["--app", "app1", "--build"], repo_root=tmp_path) == 1

    core_ci = "npm --prefix skeleton-core/ui_components/web ci"
    app_ci = "npm --prefix app1-yard-dispatcher/ui ci"
    app_build = "npm --prefix app1-yard-dispatcher/ui run build"
    assert commands == [core_ci, app_ci, app_build]
    assert commands.index(core_ci) < commands.index(app_build)
    assert commands.index(app_ci) < commands.index(app_build)
    assert commands.index(app_ci) < commands.index(app_build)


def test_main_busy_fixed_port_exits_1_and_names_port_auto(tmp_path, monkeypatch, capsys):
    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch)
    monkeypatch.setattr(demo, "_port_is_free", lambda port: False)
    _no_child(monkeypatch)

    assert demo.main(["--app", "app1", "--port", "8123"], repo_root=tmp_path) == 1

    captured = capsys.readouterr()
    assert "port 8123 is already in use on 127.0.0.1" in captured.err
    assert "retry with --port auto" in captured.err
    assert captured.err.count("--port auto") >= 1


def test_preflight_paths_print_no_environment_value(tmp_path, monkeypatch, capsys):
    _write_complete_tree(tmp_path, "app1")
    (tmp_path / "app1-yard-dispatcher/ui/node_modules").rmdir()
    monkeypatch.setenv("BONEYARD_LLM_API_KEY", LAUNCH_ENV_API_KEY)
    monkeypatch.setenv("BONEYARD_LLM_PROVIDER", "openai-compatible")
    monkeypatch.setenv("BONEYARD_LLM_MODEL", "launch-secret-model")
    monkeypatch.setenv("BONEYARD_LLM_BASE_URL", "https://user:pw@launch.example.invalid/v1")
    _entry_points(monkeypatch)
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)
    _no_child(monkeypatch)

    assert demo.main(["--app", "app1"], repo_root=tmp_path) == 1
    assert demo.main(["--app", "app1", "--doctor"], repo_root=tmp_path) == 1

    out = capsys.readouterr()
    text = out.out + out.err
    assert LAUNCH_ENV_API_KEY not in text
    assert "launch-secret-model" not in text
    assert "launch.example.invalid" not in text
    assert "openai-compatible" not in text
    assert "embedded" in text
def test_parse_args_port_auto_and_invalid_port():
    assert demo.parse_args(["--app", "app1", "--port", "auto"]).port == "auto"
    assert demo.parse_args(["--app", "app1"]).port == 8000
    with pytest.raises(SystemExit) as excinfo:
        demo.parse_args(["--app", "app1", "--port", "99999"])
    assert excinfo.value.code == 2


def test_main_port_auto_resolves_once_and_uses_port_for_child_and_url(
    tmp_path, monkeypatch, capsys
):
    import signal

    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch)
    free_port_calls = []

    def fake_free_port():
        free_port_calls.append(True)
        return 8765

    monkeypatch.setattr(demo, "_free_port", fake_free_port)
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)
    started = {}

    class _Proc:
        returncode = 0

        def poll(self):
            return None

    class _Tail:
        def join(self, timeout):
            return None

        def lines(self):
            return []

    def fake_start_child(command, cwd, env):
        started["command"] = list(command)
        return _Proc(), _Tail()

    def fake_prompt(mode, url, **kwargs):
        signal.raise_signal(signal.SIGINT)
        return False

    monkeypatch.setattr(demo, "start_child", fake_start_child)
    monkeypatch.setattr(demo, "wait_ready", lambda url, proc, **kwargs: True)
    monkeypatch.setattr(demo, "stop_child", lambda proc, tail: 0)
    monkeypatch.setattr(demo, "fetch_preset_titles", lambda port: [])
    monkeypatch.setattr(demo, "prompt_open_browser", fake_prompt)

    assert demo.main(["--app", "app1", "--port", "auto"], repo_root=tmp_path) == 0

    captured = capsys.readouterr()
    assert free_port_calls == [True]
    assert started["command"][-2:] == ["--port", "8765"]
    assert "Dashboard: http://127.0.0.1:8765/" in captured.out
    assert "already in use" not in captured.out + captured.err


def test_doctor_port_auto_reports_chosen_port_and_free(tmp_path, monkeypatch, capsys):
    _write_complete_tree(tmp_path, "app1")
    _entry_points(monkeypatch)
    monkeypatch.setattr(demo, "_free_port", lambda: 8765)
    monkeypatch.setattr(demo, "_port_is_free", lambda port: True)
    _no_child(monkeypatch)

    assert demo.main(["--app", "app1", "--doctor", "--port", "auto"], repo_root=tmp_path) == 0

    out = capsys.readouterr().out
    assert "port 8765 free on 127.0.0.1: yes" in out
