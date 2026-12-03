"""Hosted_Judge_Deployment startup self-check (design "Deployment modes and safety boundaries";
Requirements 11.3, 11.4).

In the hosted deployment the Broker must accept connections only from the Core_Engine host and
must have no bridge to another broker. Before the Core_Engine connects to anything, it parses
the hosted Mosquitto configuration (`skeleton-core/broker/mosquitto.hosted.conf`, copied into the
container image) and refuses to start if it finds:

- a bridge: a `connection` stanza, or bridge-only `address` / `addresses` lines;
- a listener that may accept non-loopback clients: `listener <port>` with no bind address or a
  bind address that is not loopback, a `port` default listener without a loopback
  `bind_address`, or any `bind_interface` other than `lo`;
- configuration it cannot verify: `include_dir`, or a missing or unreadable file.

A Unix-socket listener (`listener 0 /path`) is local-only and allowed. A file with no listener
at all is allowed too: Mosquitto 2.x then listens on loopback only.

`check_hosted_broker_url` additionally requires the Core_Engine's `BONEYARD_BROKER_URL` to point
at a loopback host, so the hosted Core_Engine never reaches an external broker.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

__all__ = [
    "DEFAULT_HOSTED_BROKER_CONF",
    "BrokerConfViolation",
    "check_hosted_broker_conf",
    "check_hosted_broker_conf_text",
    "check_hosted_broker_url",
    "is_loopback_host",
]

DEFAULT_HOSTED_BROKER_CONF: Final = (
    Path(__file__).resolve().parent.parent / "broker" / "mosquitto.hosted.conf"
)


@dataclass(frozen=True)
class BrokerConfViolation:
    """One reason the hosted broker configuration is refused. `line` is 1-based, 0 for the file."""

    path: str
    line: int
    detail: str

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{where}: {self.detail}"


def is_loopback_host(host: str) -> bool:
    """True for `localhost`, any 127.0.0.0/8 address, and `::1`."""
    text = host.strip().strip("[]").lower()
    if text == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def check_hosted_broker_conf_text(text: str, path: str = "<hosted broker conf>") -> list[BrokerConfViolation]:
    """Violations found in the text of a hosted Mosquitto configuration (empty when safe)."""
    out: list[BrokerConfViolation] = []
    default_port_line: int | None = None
    bind_address: str | None = None

    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        key, args = parts[0].lower(), parts[1:]

        if key == "connection":
            name = args[0] if args else "?"
            out.append(BrokerConfViolation(path, lineno, f"bridge 'connection {name}' is not allowed"))
        elif key in {"address", "addresses"}:
            out.append(BrokerConfViolation(path, lineno, f"bridge '{key}' is not allowed"))
        elif key == "listener":
            if not args:
                out.append(BrokerConfViolation(path, lineno, "'listener' without a port"))
                continue
            port, host = args[0], (args[1] if len(args) > 1 else None)
            if port == "0" and host is not None and host.startswith("/"):
                continue  # Unix socket: local-only
            if host is None:
                out.append(BrokerConfViolation(
                    path, lineno, f"listener {port} binds every interface; bind it to 127.0.0.1"))
            elif not is_loopback_host(host):
                out.append(BrokerConfViolation(
                    path, lineno, f"listener {port} binds non-loopback address {host!r}"))
        elif key == "port":
            default_port_line = lineno
        elif key == "bind_address":
            bind_address = args[0] if args else ""
        elif key == "bind_interface":
            iface = args[0] if args else ""
            if iface != "lo":
                out.append(BrokerConfViolation(
                    path, lineno, f"bind_interface {iface!r} is not the loopback interface"))
        elif key == "include_dir":
            out.append(BrokerConfViolation(
                path, lineno, "include_dir cannot be verified by the hosted self-check"))

    if default_port_line is not None and (bind_address is None or not is_loopback_host(bind_address)):
        out.append(BrokerConfViolation(
            path, default_port_line,
            "'port' default listener without a loopback bind_address binds every interface"))
    return out


def check_hosted_broker_conf(path: Path | str = DEFAULT_HOSTED_BROKER_CONF) -> list[BrokerConfViolation]:
    """Read and check the hosted broker configuration file."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        return [BrokerConfViolation(str(p), 0, f"cannot read hosted broker configuration: {exc.strerror or exc}")]
    return check_hosted_broker_conf_text(text, str(p))


def check_hosted_broker_url(url: str) -> list[str]:
    """Errors when the Core_Engine's Broker URL is not a loopback host (hosted deployment)."""
    host = urlsplit(url).hostname or ""
    if is_loopback_host(host):
        return []
    return [f"BONEYARD_BROKER_URL: must point at a loopback host in the hosted deployment (got host {host!r})"]
