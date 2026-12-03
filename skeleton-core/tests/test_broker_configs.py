"""Broker configuration and credential tooling (Requirements 11.4, 11.8)."""

from __future__ import annotations

import importlib.util
import json
import stat
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BROKER = REPO / "skeleton-core" / "broker"


def _load_make_credentials():
    path = REPO / "deploy" / "hardware" / "make_credentials.py"
    spec = importlib.util.spec_from_file_location("make_credentials", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mc = _load_make_credentials()


def _directives(path: Path) -> list[list[str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [ln.split() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


@pytest.mark.parametrize("name", ["mosquitto.sim.conf", "mosquitto.hosted.conf"])
def test_local_and_hosted_brokers_are_loopback_only_without_bridge(name: str) -> None:
    directives = _directives(BROKER / name)
    listeners = [d for d in directives if d[0] == "listener"]
    assert listeners == [["listener", "1883", "127.0.0.1"]]
    keys = {d[0] for d in directives}
    assert "connection" not in keys and "address" not in keys
    assert not any(k.startswith("bridge_") for k in keys)


def test_hardware_broker_requires_credentials_and_acl() -> None:
    directives = _directives(BROKER / "mosquitto.hardware.conf")
    keys = {d[0]: d[1:] for d in directives}
    assert keys["allow_anonymous"] == ["false"]
    assert "password_file" in keys and "acl_file" in keys
    assert "connection" not in keys


def test_acl_template_only_core_writes_cmd_topics() -> None:
    current_user = None
    writers: list[tuple[str | None, str]] = []
    for d in _directives(BROKER / "acl.hardware"):
        if d[0] == "user":
            current_user = d[1]
        elif d[0] == "pattern":
            current_user = "<pattern>"
            if d[1] in ("write", "readwrite"):
                writers.append((current_user, d[2]))
        elif d[0] == "topic" and d[1] in ("write", "readwrite"):
            writers.append((current_user, d[2]))
    cmd_writers = {u for u, topic in writers if topic.endswith("/cmd")}
    assert cmd_writers == {"boneyard-core"}
    assert ("<pattern>", "fleet/units/%u/event") in writers  # Last Will topic


def test_password_hash_round_trip() -> None:
    encoded = mc.hash_password("s3cret")
    assert encoded.startswith("$7$101$")
    assert mc.verify_password("s3cret", encoded)
    assert not mc.verify_password("wrong", encoded)


def test_render_acl_drops_unconfigured_pads() -> None:
    template = (BROKER / "acl.hardware").read_text(encoding="utf-8")
    none = mc.render_acl(template, [])
    assert "pad-a1" not in none and "pad-a4" not in none
    assert "fleet/sectors/A1/cmd" not in none
    assert "user wayside-d2" in none and "user boneyard-core" in none
    only_a4 = mc.render_acl(template, ["A4"])
    assert "user pad-a4" in only_a4 and "fleet/sectors/A4/cmd" in only_a4
    assert "pad-a1" not in only_a4


def test_generate_writes_private_files(tmp_path: Path) -> None:
    out = tmp_path / "secrets"
    passwords = mc.generate(out, ["A1"])
    assert set(passwords) == {"boneyard-core", "unit1", "unit2", "wayside-d2", "pad-a1"}
    assert len(set(passwords.values())) == len(passwords)

    for name in mc.OUTPUT_FILES:
        assert stat.S_IMODE((out / name).stat().st_mode) == 0o600

    passwd = (out / "passwd").read_text(encoding="utf-8")
    entries = dict(line.split(":", 1) for line in passwd.splitlines())
    assert set(entries) == set(passwords)
    for user, pw in passwords.items():
        assert pw not in passwd
        assert mc.verify_password(pw, entries[user])

    creds = json.loads((out / "credentials.json").read_text(encoding="utf-8"))
    assert {d["username"]: d["password"] for d in creds["devices"]} == passwords
    env = (out / "core.env").read_text(encoding="utf-8")
    assert "BONEYARD_BROKER_USER=boneyard-core" in env
    assert "user pad-a1" in (out / "acl").read_text(encoding="utf-8")


def test_generate_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    mc.generate(tmp_path, [])
    with pytest.raises(FileExistsError):
        mc.generate(tmp_path, [])
    mc.generate(tmp_path, [], force=True)


def test_bad_pad_rejected() -> None:
    with pytest.raises(Exception, match="A1 or A4"):
        mc.parse_pads("B2")


def test_secrets_dir_is_gitignored() -> None:
    gitignore = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "deploy/hardware/secrets/" in gitignore
