"""Core_Engine entry point (design "AppPlugin registration interface" startup order, "Deployment
modes and safety boundaries", "Configuration"; Requirements 11.1–11.6, 11.8, 11.10).

Run with `boneyard-core [options]` or `python -m core_engine [options]`.

Startup order. Every step before 6 runs before any Broker or Dashboard connection, and any error
prints every message to stderr and exits with code 2:

1. `BoneyardSettings.load()` reads `BONEYARD_*` once (11.1) and names every invalid setting
   (11.2, 11.3, 10.14, 12.9, 26.2).
2. `load_plugin()` resolves the Active_App through the `boneyard.apps` entry points and requires
   its Scripted_Fallback_Policy (26.8).
3. One combined report of `plugin.validate_settings()` (e.g. Overwatch_Duration, 18.9), the
   Demo_Scenario_Spec catalogue (`validate_catalogue`, both Run_Modes, 22.2), the LLM
   settings, and, when `BONEYARD_HOSTED=true`, the hosted self-check: the hosted Mosquitto
   configuration has no bridge and only loopback listeners, and the Core_Engine's Broker URL and
   Dashboard bind address are loopback (11.4).
4. The LLM chat model for `BONEYARD_LLM_PROVIDER`, or none (26.6, 26.7).
5. `build_engine()`: tool registry (duplicate names and unlocking tools fail, 4.10, 3.9),
   extensions, gate, Foreman, CycleRunner, ControlService (simulator handlers only in SIM),
   SystemActionScheduler, Dashboard app.
6. `Engine.start()` connects the Core_Engine MQTT client (reconnecting, backoff 0.5–5 s) and, in
   SIM only, the Virtual_Hardware_Simulator; then uvicorn serves the Dashboard.

HARDWARE mode: no simulator is built, `sim.*` controls are rejected `SIM_DISABLED`, and every
Operator control needs the operator token in the session (Dashboard server stage 1; 11.5, 11.6).
Broker credentials (`BONEYARD_BROKER_USER` / `BONEYARD_BROKER_PASSWORD`) come from the
environment or an env file excluded from version control (11.8); no secret is logged.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import os
import ssl
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlsplit

import structlog

from core_engine.clock import Clock, SystemClock
from core_engine.container import CORE_CLIENT_ID, Engine, build_engine
from core_engine.hosted import (
    DEFAULT_HOSTED_BROKER_CONF,
    check_hosted_broker_conf,
    check_hosted_broker_url,
    is_loopback_host,
)
from core_engine.llm import LlmConfigError, build_chat_model, llm_setting_errors
from core_engine.mqtt.embedded import EmbeddedBroker
from core_engine.mqtt.transport import AiomqttTransport, MqttTransport, ReconnectingTransport
from core_engine.plugin import AppPlugin, PluginError, demo_scenarios_of, load_plugin
from core_engine.settings import BoneyardSettings, BrokerMode, SettingsError
from ui_components.server import DEFAULT_WEB_DIST

__all__ = [
    "EXIT_CONFIG_ERROR",
    "BrokerEndpoint",
    "StartupError",
    "broker_endpoint",
    "main",
    "make_transport_factories",
    "prepare",
    "run",
]

_log = structlog.get_logger(__name__)

EXIT_CONFIG_ERROR = 2
DEFAULT_DASHBOARD_HOST = "127.0.0.1"
DEFAULT_DASHBOARD_PORT = 8000

Serve = Callable[[Engine, str, int], Awaitable[None]]


class StartupError(Exception):
    """One or more startup errors; the entry point prints them and exits with code 2."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("\n".join(self.errors))


# --- MQTT clients ------------------------------------------------------------------------


@dataclass(frozen=True)
class BrokerEndpoint:
    host: str
    port: int
    tls: bool


def broker_endpoint(url: str) -> BrokerEndpoint:
    """Host, port (1883, or 8883 for `mqtts`), and TLS flag of `BONEYARD_BROKER_URL`."""
    parts = urlsplit(url)
    tls = parts.scheme == "mqtts"
    return BrokerEndpoint(parts.hostname or "127.0.0.1", parts.port or (8883 if tls else 1883), tls)


def make_transport_factories(
    settings: BoneyardSettings, clock: Clock
) -> tuple[Callable[[], MqttTransport], Callable[[], MqttTransport]]:
    """`(device_factory, core_factory)` for the configured Broker.

    `device_factory` builds plain aiomqtt clients (the simulator's per-device clients, whose
    `abort()` must drop the socket so the Last Will fires, 12.6). `core_factory` wraps it in a
    `ReconnectingTransport` for the Core_Engine's own client.

    In `embedded` Broker_Mode (SIM only, Requirement 27) both factories are the bound method
    `broker.client` of one `EmbeddedBroker`, which takes the Core_Engine's id `boneyard-core` as
    the only client allowed to publish `.../cmd` topics (27.5). The embedded broker cannot go
    down, so no reconnecting wrapper is needed.
    """
    if settings.BROKER_MODE is BrokerMode.EMBEDDED:
        broker = EmbeddedBroker(cmd_publisher_client_id=CORE_CLIENT_ID)
        # The factories are callables (the container calls them with no arguments), so the
        # bound method is passed, not a client built from it.
        return broker.client, broker.client

    endpoint = broker_endpoint(settings.BROKER_URL)
    password = settings.BROKER_PASSWORD.get_secret_value() if settings.BROKER_PASSWORD else None
    client_factory: Callable[..., Any] | None = None
    if endpoint.tls:
        def client_factory(**kwargs: Any) -> Any:
            import aiomqtt

            return aiomqtt.Client(tls_context=ssl.create_default_context(), **kwargs)

    device_factory: Callable[[], MqttTransport] = functools.partial(
        AiomqttTransport,
        endpoint.host,
        endpoint.port,
        username=settings.BROKER_USER,
        password=password,
        client_factory=client_factory,
    )

    def core_factory() -> MqttTransport:
        return ReconnectingTransport(device_factory, clock=clock)

    return device_factory, core_factory


# --- startup validation --------------------------------------------------------------------


def _deployment_errors(
    settings: BoneyardSettings, plugin: AppPlugin, *, dashboard_host: str, hosted_broker_conf: Path
) -> list[str]:
    errors: list[str] = []
    try:
        errors.extend(str(e) for e in plugin.validate_settings(settings))
    except Exception as exc:
        errors.append(f"Active_App {plugin.name!r}: validate_settings() failed: {type(exc).__name__}: {exc}")
    try:
        demo_scenarios_of(plugin)  # validated in both Run_Modes (22.2)
    except PluginError as exc:
        errors.extend(str(exc).splitlines())
    errors.extend(llm_setting_errors(settings))
    if settings.HOSTED:
        # The embedded broker has no listener and no Mosquitto file, so the broker checks do not
        # apply to it (Requirement 27.6). The Dashboard bind check always applies.
        if settings.BROKER_MODE is not BrokerMode.EMBEDDED:
            errors.extend(str(v) for v in check_hosted_broker_conf(hosted_broker_conf))
            errors.extend(check_hosted_broker_url(settings.BROKER_URL))
        if not is_loopback_host(dashboard_host):
            errors.append(
                f"--host: the hosted Dashboard must bind a loopback address behind the TLS proxy "
                f"(got {dashboard_host!r})"
            )
    return errors


def prepare(
    *,
    environ: Mapping[str, Any] | None = None,
    env_file: str | Path | None = None,
    entry_points: Iterable[Any] | None = None,
    dashboard_host: str = DEFAULT_DASHBOARD_HOST,
    hosted_broker_conf: Path = DEFAULT_HOSTED_BROKER_CONF,
) -> tuple[BoneyardSettings, AppPlugin, Any | None]:
    """Startup steps 1–4: settings, plugin, combined validation, chat model. Raises
    `StartupError`; opens no connection."""
    try:
        settings = BoneyardSettings.load(environ, env_file=env_file)
    except SettingsError as exc:
        raise StartupError([str(e) for e in exc.errors]) from None
    try:
        plugin = load_plugin(settings, entry_points)
    except PluginError as exc:
        raise StartupError([str(exc)]) from None
    errors = _deployment_errors(
        settings, plugin, dashboard_host=dashboard_host, hosted_broker_conf=hosted_broker_conf
    )
    if errors:
        raise StartupError(errors)
    try:
        chat_model = build_chat_model(settings)
    except LlmConfigError as exc:
        raise StartupError([str(exc)]) from None
    return settings, plugin, chat_model


async def _serve_uvicorn(engine: Engine, host: str, port: int) -> None:
    import uvicorn

    config = uvicorn.Config(engine.app, host=host, port=port, lifespan="off", log_level="info")
    await uvicorn.Server(config).serve()


async def run(
    settings: BoneyardSettings,
    plugin: AppPlugin,
    chat_model: Any | None,
    *,
    host: str = DEFAULT_DASHBOARD_HOST,
    port: int = DEFAULT_DASHBOARD_PORT,
    clock: Clock | None = None,
    transport_factories: tuple[Callable[[], MqttTransport], Callable[[], MqttTransport]] | None = None,
    web_dist: Path | None = DEFAULT_WEB_DIST,
    serve: Serve | None = None,
) -> Engine:
    """Startup steps 5–6: build the engine (registry errors raise `StartupError` before any
    connection), start it, serve the Dashboard until `serve` returns, then stop."""
    clock = clock or SystemClock()
    device_factory, core_factory = transport_factories or make_transport_factories(settings, clock)
    try:
        engine = build_engine(
            settings,
            plugin,
            device_factory,
            clock,
            chat_model,
            web_dist=web_dist,
            core_transport_factory=core_factory,
        )
    except PluginError as exc:
        raise StartupError([str(exc)]) from None
    await engine.start()
    # Host and port only: Broker credentials and URL userinfo are never logged (11.8).
    broker_fields: dict[str, Any] = {"broker_mode": settings.BROKER_MODE.value}
    if settings.BROKER_MODE is BrokerMode.EXTERNAL:
        endpoint = broker_endpoint(settings.BROKER_URL)
        broker_fields |= {"broker_host": endpoint.host, "broker_port": endpoint.port}
    _log.info(
        "dashboard_listening",
        host=host,
        port=port,
        hosted=settings.HOSTED,
        simulator=engine.simulator is not None,
        llm=settings.LLM_PROVIDER.value if settings.LLM_PROVIDER else None,
        **broker_fields,
    )
    try:
        await (serve or _serve_uvicorn)(engine, host, port)
    finally:
        await engine.aclose()
    return engine


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="boneyard-core",
        description="BONE-YARD Core_Engine. Configuration comes from BONEYARD_* environment variables.",
    )
    p.add_argument("--host", default=DEFAULT_DASHBOARD_HOST, help="Dashboard bind address (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=DEFAULT_DASHBOARD_PORT, help="Dashboard port (default 8000)")
    p.add_argument("--env-file", default=None, help="optional env file with BONEYARD_* settings (keep it out of git)")
    p.add_argument(
        "--hosted-broker-conf",
        default=os.environ.get("BONEYARD_HOSTED_BROKER_CONF", str(DEFAULT_HOSTED_BROKER_CONF)),
        help="Mosquitto configuration checked by the hosted self-check",
    )
    p.add_argument("--web-dist", default=str(DEFAULT_WEB_DIST), help="core Dashboard web build directory")
    return p.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, Any] | None = None,
    entry_points: Iterable[Any] | None = None,
    serve: Serve | None = None,
    transport_factories: tuple[Callable[[], MqttTransport], Callable[[], MqttTransport]] | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the Core_Engine. Returns 0 after a clean shutdown and 2 on a startup error."""
    args = _parse_args(argv)
    err = stderr or sys.stderr

    def report(errors: Sequence[str]) -> int:
        print(f"BONE-YARD Core_Engine refused to start ({len(errors)} error(s)):", file=err)
        for e in errors:
            print(f"  - {e}", file=err)
        return EXIT_CONFIG_ERROR

    try:
        settings, plugin, chat_model = prepare(
            environ=environ,
            env_file=args.env_file,
            entry_points=entry_points,
            dashboard_host=args.host,
            hosted_broker_conf=Path(args.hosted_broker_conf),
        )
    except StartupError as exc:
        return report(exc.errors)

    async def _main() -> None:
        await run(
            settings,
            plugin,
            chat_model,
            host=args.host,
            port=args.port,
            transport_factories=transport_factories,
            web_dist=Path(args.web_dist),
            serve=serve,
        )

    try:
        asyncio.run(_main())
    except StartupError as exc:
        return report(exc.errors)
    except KeyboardInterrupt:
        pass
    return 0


def console_main() -> None:
    """`boneyard-core` console script."""
    sys.exit(main())


if __name__ == "__main__":
    console_main()
