#!/usr/bin/env python3
"""Send one minimal prompt to the configured BONE-YARD LLM (Requirements 38.8, 38.9).

Usage:
    .venv/bin/python scripts/rehearse_llm.py

The script is standard library only. It reads the Core_Engine settings from the
environment through `BoneyardSettings.load()`, builds the provider model with
`core_engine.llm.build_chat_model`, sends one minimal prompt, and prints one success line
with the request latency in seconds. Any failure prints a clean error and exits 1.

It prints no API key and no LLM base URL, and it has no option that prints them. The
credential route stays the environment or an env file (38.7). Provider packages are
optional and imported lazily by `build_chat_model`; the script itself adds no dependency.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence
from typing import NoReturn

from core_engine.llm import LlmConfigError, build_chat_model, llm_setting_errors
from core_engine.settings import BoneyardSettings, SettingsError

PROMPT = "Reply with OK"


class _ArgumentParser(argparse.ArgumentParser):
    """Argument parser that exits 1 on a usage error (the script's failure code)."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(1)


def _parser() -> argparse.ArgumentParser:
    return _ArgumentParser(
        prog="rehearse_llm.py",
        description=(
            "Send one minimal prompt to the LLM configured by BONEYARD_LLM_* and print "
            "the request latency. The API key and base URL are never printed."
        ),
    )


def _missing_llm_settings(settings: BoneyardSettings) -> list[str]:
    """Name every setting that keeps the configured provider from being usable.

    `llm_setting_errors` covers the `openai-compatible` endpoint and a provider with a key
    but no model. The remaining no-LLM case is a missing provider or key (26.6), which is
    reported here by setting name so the operator knows what to add.
    """
    errors = llm_setting_errors(settings)
    if errors:
        return errors
    missing: list[str] = []
    if settings.LLM_PROVIDER is None:
        missing.append("BONEYARD_LLM_PROVIDER: is required to rehearse an LLM")
    if settings.LLM_API_KEY is None:
        missing.append("BONEYARD_LLM_API_KEY: is required to rehearse an LLM")
    if settings.LLM_PROVIDER is not None and settings.LLM_MODEL is None:
        missing.append("BONEYARD_LLM_MODEL: is required to rehearse an LLM")
    return missing or ["no LLM is configured"]


def main(argv: Sequence[str] | None = None) -> int:
    _parser().parse_args(argv)

    try:
        settings = BoneyardSettings.load()
    except SettingsError as exc:
        for error in exc.errors:
            print(f"LLM rehearsal failed: {error}", file=sys.stderr)
        return 1

    if not settings.llm_configured:
        for message in _missing_llm_settings(settings):
            print(f"LLM rehearsal failed: {message}", file=sys.stderr)
        return 1

    try:
        model = build_chat_model(settings)
    except LlmConfigError as exc:
        # LlmConfigError names the setting or package and never carries a secret value.
        print(f"LLM rehearsal failed: {exc}", file=sys.stderr)
        return 1
    if model is None:
        print("LLM rehearsal failed: no LLM is configured", file=sys.stderr)
        return 1

    started = time.perf_counter()
    try:
        model.invoke(PROMPT)
    except Exception as exc:
        # Provider exceptions can contain request details. Report only the type so a
        # credential can never reach the terminal (38.6).
        elapsed = time.perf_counter() - started
        print(
            f"LLM rehearsal failed: the request raised {type(exc).__name__} "
            f"after {elapsed:.3f} s",
            file=sys.stderr,
        )
        return 1
    elapsed = time.perf_counter() - started

    provider = settings.LLM_PROVIDER.value if settings.LLM_PROVIDER is not None else "unknown"
    print(
        f"LLM rehearsal OK: provider={provider} model={settings.LLM_MODEL} "
        f"latency={elapsed:.3f} s"
    )
    return 0


if __name__ == "__main__":
    try:
        _exit_code = main()
    except Exception as exc:  # no traceback, and no exception text that might carry a secret
        print(f"LLM rehearsal failed: {type(exc).__name__}", file=sys.stderr)
        _exit_code = 1
    raise SystemExit(_exit_code)
