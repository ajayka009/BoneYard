#!/usr/bin/env python3
"""Generate per-device Mosquitto credentials and ACL for BONE-YARD HARDWARE mode.

Requirement 11.8: in HARDWARE mode the Broker rejects every MQTT connection that
does not present valid per-device credentials, loaded from configuration that is
excluded from version control.

Outputs (default directory ``deploy/hardware/secrets/``, git-ignored):

- ``passwd``           Mosquitto 2.x password file (PBKDF2-SHA512 ``$7$`` hashes).
- ``acl``              ACL rendered from ``skeleton-core/broker/acl.hardware``,
                       keeping only the configured Vertiport_Pads.
- ``credentials.json`` Plaintext username/password per device, for provisioning
                       the ESP32 NVS, the MAVLink_Bridge, and the Core_Engine.
- ``core.env``         ``BONEYARD_BROKER_USER`` / ``BONEYARD_BROKER_PASSWORD`` for
                       the Core_Engine.

Every file is written with mode 0600. Existing files are never overwritten
unless ``--force`` is given. Passwords are never printed.

Usage::

    python deploy/hardware/make_credentials.py [--pads A1,A4] [--out DIR] [--force]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = REPO_ROOT / "deploy" / "hardware" / "secrets"
ACL_TEMPLATE = REPO_ROOT / "skeleton-core" / "broker" / "acl.hardware"

CORE_USER = "boneyard-core"
FIXED_DEVICES = (CORE_USER, "unit1", "unit2", "wayside-d2")
PAD_NODES = ("A1", "A4")

# Mosquitto 2.x mosquitto_passwd defaults: sha512-pbkdf2, 101 iterations,
# 12-byte salt, 64-byte hash, encoded as $7$<iterations>$<salt_b64>$<hash_b64>.
PBKDF2_ITERATIONS = 101
SALT_BYTES = 12
PASSWORD_BYTES = 24  # token_urlsafe(24) -> 32 characters

OUTPUT_FILES = ("passwd", "acl", "credentials.json", "core.env")


def pad_user(node: str) -> str:
    return f"pad-{node.lower()}"


def device_names(pads: Sequence[str]) -> list[str]:
    return [*FIXED_DEVICES, *(pad_user(p) for p in pads)]


def hash_password(password: str, *, salt: bytes | None = None,
                  iterations: int = PBKDF2_ITERATIONS) -> str:
    """Return a Mosquitto 2.x ``$7$`` PBKDF2-SHA512 password hash."""
    salt = secrets.token_bytes(SALT_BYTES) if salt is None else salt
    digest = hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, iterations)
    salt_b64 = base64.b64encode(salt).decode("ascii")
    hash_b64 = base64.b64encode(digest).decode("ascii")
    return f"$7${iterations}${salt_b64}${hash_b64}"


def verify_password(password: str, encoded: str) -> bool:
    """Check ``password`` against a ``$7$`` hash produced by :func:`hash_password`."""
    parts = encoded.split("$")
    if len(parts) != 5 or parts[0] != "" or parts[1] != "7":
        return False
    iterations = int(parts[2])
    salt = base64.b64decode(parts[3])
    expected = base64.b64decode(parts[4])
    digest = hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, iterations)
    return secrets.compare_digest(digest, expected)


def render_acl(template: str, pads: Sequence[str]) -> str:
    """Drop the ``user pad-xx`` blocks of pads that are not configured.

    A block starts at a ``user`` line and runs until the next ``user`` or
    ``pattern`` line. Comment lines are kept.
    """
    keep_users = {pad_user(p) for p in pads}
    dropped = {pad_user(p) for p in PAD_NODES} - keep_users
    out: list[str] = []
    skipping = False
    for line in template.splitlines():
        stripped = line.strip()
        if stripped.startswith("user "):
            skipping = stripped.split(None, 1)[1].strip() in dropped
        elif stripped.startswith("pattern "):
            skipping = False
        if skipping and (stripped.startswith(("user ", "topic "))):
            continue
        out.append(line)
    return "\n".join(out) + "\n"


def parse_pads(value: str) -> list[str]:
    pads = [p.strip().upper() for p in value.split(",") if p.strip()]
    bad = [p for p in pads if p not in PAD_NODES]
    if bad:
        raise argparse.ArgumentTypeError(
            f"Vertiport_Pad nodes must be A1 or A4, got: {', '.join(bad)}")
    return sorted(set(pads))


def _write_secret(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, 0o600)


def generate(out_dir: Path, pads: Sequence[str], *, force: bool = False,
             template_path: Path = ACL_TEMPLATE) -> dict[str, str]:
    """Write all credential files into ``out_dir`` and return the plaintext passwords."""
    existing = [name for name in OUTPUT_FILES if (out_dir / name).exists()]
    if existing and not force:
        raise FileExistsError(
            f"{out_dir} already contains {', '.join(existing)}; use --force to replace them")

    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    passwords = {name: secrets.token_urlsafe(PASSWORD_BYTES) for name in device_names(pads)}

    passwd = "".join(f"{user}:{hash_password(pw)}\n" for user, pw in passwords.items())
    acl = render_acl(template_path.read_text(encoding="utf-8"), pads)
    credentials = {
        "devices": [{"username": user, "password": pw} for user, pw in passwords.items()],
    }
    core_env = (
        f"BONEYARD_BROKER_USER={CORE_USER}\n"
        f"BONEYARD_BROKER_PASSWORD={passwords[CORE_USER]}\n"
    )

    _write_secret(out_dir / "passwd", passwd)
    _write_secret(out_dir / "acl", acl)
    _write_secret(out_dir / "credentials.json", json.dumps(credentials, indent=2) + "\n")
    _write_secret(out_dir / "core.env", core_env)
    return passwords


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--pads", type=parse_pads, default=[],
                        help="comma-separated Vertiport_Pad nodes (A1, A4)")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT,
                        help=f"output directory (default: {DEFAULT_OUT})")
    parser.add_argument("--force", action="store_true",
                        help="replace existing credential files")
    args = parser.parse_args(argv)

    try:
        passwords = generate(args.out, args.pads, force=args.force)
    except FileExistsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Wrote {', '.join(OUTPUT_FILES)} to {args.out} (mode 0600).")
    print(f"Devices: {', '.join(passwords)}")
    print("Install passwd and acl at /etc/mosquitto/boneyard/ on the broker host.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
