"""Core_Engine configuration (design "Configuration"; Requirements 10.14, 11.1–11.3, 12.9, 26.1, 26.2).

`BoneyardSettings.load()` reads every `BONEYARD_*` environment variable once, through
pydantic-settings, and returns a frozen `BoneyardSettings`. The frozen object is passed
by reference, so later environment changes have no effect until restart (11.1).

Validation collects every invalid setting before failing: `load()` raises one
`SettingsError` whose `errors` list names each invalid setting (11.2, 12.9, 10.14,
26.2). The caller (`core_engine.main`, task 11.3) adds the Active_App's
`validate_settings()` errors and exits non-zero before any Broker or Dashboard
connection.

Secrets (`OPERATOR_TOKEN`, `BROKER_PASSWORD`, `LLM_API_KEY`) are held as `SecretStr`, so
`repr()`, `str()`, and `model_dump()` never show them, and error messages never echo
their values. Secrets come only from the environment (or an env file excluded from
version control, such as the `core.env` written by `deploy/hardware/make_credentials.py`).
"""
from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, SecretStr
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

__all__ = [
    "ENV_PREFIX",
    "AppId",
    "BoneyardSettings",
    "BrokerMode",
    "LlmProvider",
    "RunMode",
    "SettingError",
    "SettingsError",
]

ENV_PREFIX = "BONEYARD_"
MIN_OPERATOR_TOKEN_LENGTH = 32
_PAD_NODES = ("A1", "A4")
_INT_RE = re.compile(r"^[+-]?\d+$")


class RunMode(StrEnum):
    SIM = "SIM"
    HARDWARE = "HARDWARE"


class AppId(StrEnum):
    APP1 = "app1"
    APP2 = "app2"


class LlmProvider(StrEnum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    BEDROCK = "bedrock"
    OPENAI_COMPATIBLE = "openai-compatible"


class BrokerMode(StrEnum):
    """Where the MQTT traffic goes (Requirement 27.1, design "Embedded_Broker").

    `EXTERNAL` uses a real Broker at `BONEYARD_BROKER_URL`. `EMBEDDED` uses the in-process
    broker, which exists only in SIM.
    """

    EXTERNAL = "external"
    EMBEDDED = "embedded"


@dataclass(frozen=True)
class SettingError:
    """One invalid setting: the environment variable name and what is wrong with it."""

    setting: str
    message: str

    def __str__(self) -> str:
        return f"{self.setting}: {self.message}"


class SettingsError(Exception):
    """Raised by `BoneyardSettings.load()` with every invalid setting found."""

    def __init__(self, errors: list[SettingError]) -> None:
        self.errors: tuple[SettingError, ...] = tuple(errors)
        lines = "\n".join(f"  - {e}" for e in self.errors)
        super().__init__(f"Invalid BONE-YARD configuration ({len(self.errors)} error(s)):\n{lines}")

    @property
    def settings(self) -> tuple[str, ...]:
        """Names of the invalid settings, in report order."""
        return tuple(e.setting for e in self.errors)


# --------------------------------------------------------------------------------------
# Raw environment reading (pydantic-settings). Every field is an optional string so that
# no value is rejected here; typed validation below collects all errors at once.
# --------------------------------------------------------------------------------------

_RAW_FIELDS = (
    "run_mode",
    "app",
    "hosted",
    "reset_on_connect",
    "operator_token",
    "vertical_conflict_band_ft",
    "sim_step_interval_s",
    "sim_airborne_drain",
    "overwatch_duration_s",
    "recovery_wait_timeout_s",
    "cycle_token_cap",
    "cycle_rate_limit",
    "run_token_budget",
    "control_rate_limit",
    "llm_max_output_tokens",
    "vertiport_pads",
    "broker_mode",
    "broker_url",
    "broker_user",
    "broker_password",
    "llm_provider",
    "llm_model",
    "llm_api_key",
    "llm_base_url",
)


class _RawEnv(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        case_sensitive=False,
        extra="ignore",
        env_file=None,
    )

    run_mode: str | None = None
    app: str | None = None
    hosted: str | None = None
    reset_on_connect: str | None = None
    operator_token: str | None = None
    vertical_conflict_band_ft: str | None = None
    sim_step_interval_s: str | None = None
    sim_airborne_drain: str | None = None
    overwatch_duration_s: str | None = None
    recovery_wait_timeout_s: str | None = None
    cycle_token_cap: str | None = None
    cycle_rate_limit: str | None = None
    run_token_budget: str | None = None
    control_rate_limit: str | None = None
    llm_max_output_tokens: str | None = None
    vertiport_pads: str | None = None
    broker_mode: str | None = None
    broker_url: str | None = None
    broker_user: str | None = None
    broker_password: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = None
    llm_base_url: str | None = None


class _RawMapping(_RawEnv):
    """Reads only the values passed to the constructor (explicit mapping, no os.environ)."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


def _read_raw(environ: Mapping[str, Any] | None, env_file: str | Path | None) -> dict[str, str | None]:
    if environ is None:
        raw = _RawEnv(_env_file=env_file)  # type: ignore[call-arg]
    else:
        values: dict[str, str] = {}
        for key, value in environ.items():
            upper = key.upper()
            if upper.startswith(ENV_PREFIX):
                name = upper[len(ENV_PREFIX):].lower()
                if name in _RAW_FIELDS:
                    values[name] = str(value)
        raw = _RawMapping(**values)
    out: dict[str, str | None] = {}
    for name in _RAW_FIELDS:
        value = getattr(raw, name)
        # An empty or whitespace-only variable counts as absent.
        out[name] = value.strip() if value is not None and value.strip() else None
    return out


# --------------------------------------------------------------------------------------
# Typed parsing helpers. Each raises ValueError with a message that never contains a
# secret value; callers decide whether to echo the offending value.
# --------------------------------------------------------------------------------------


def _parse_int(text: str) -> int:
    if not _INT_RE.match(text):
        raise ValueError("must be an integer")
    return int(text)


def _parse_number(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise ValueError("must be a number") from None
    if math.isnan(value) or math.isinf(value):
        raise ValueError("must be a finite number")
    return value


def _parse_bool(text: str) -> bool:
    lowered = text.lower()
    if lowered in {"true", "1", "yes", "on"}:
        return True
    if lowered in {"false", "0", "no", "off"}:
        return False
    raise ValueError("must be a boolean (true or false)")


def _int_range(lo: int | None, hi: int | None) -> Callable[[str], int]:
    def parse(text: str) -> int:
        value = _parse_int(text)
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            if hi is None:
                raise ValueError(f"must be an integer >= {lo}")
            raise ValueError(f"must be an integer from {lo} to {hi}")
        return value

    return parse


def _number_range(lo: float, hi: float) -> Callable[[str], float]:
    def parse(text: str) -> float:
        value = _parse_number(text)
        if value < lo or value > hi:
            raise ValueError(f"must be a number from {lo:g} to {hi:g}")
        return value

    return parse


def _enum(enum_cls: type[StrEnum]) -> Callable[[str], StrEnum]:
    def parse(text: str) -> StrEnum:
        try:
            return enum_cls(text)
        except ValueError:
            allowed = ", ".join(m.value for m in enum_cls)
            raise ValueError(f"must be one of: {allowed}") from None

    return parse


def _parse_pads(text: str) -> frozenset[str]:
    items = [p.strip() for p in text.split(",") if p.strip()]
    bad = [p for p in items if p not in _PAD_NODES]
    if bad:
        raise ValueError(f"must be a comma-separated subset of {', '.join(_PAD_NODES)}")
    return frozenset(items)


def _parse_broker_url(text: str) -> str:
    parts = urlsplit(text)
    if parts.scheme not in {"mqtt", "mqtts"} or not parts.hostname:
        raise ValueError("must look like mqtt://host:port or mqtts://host:port")
    if parts.username or parts.password:
        # Credentials belong in BONEYARD_BROKER_USER / BONEYARD_BROKER_PASSWORD.
        raise ValueError("must not embed credentials; use BONEYARD_BROKER_USER/PASSWORD")
    try:
        parts.port  # noqa: B018 - raises ValueError for a non-numeric or out-of-range port
    except ValueError:
        raise ValueError("has an invalid port") from None
    return text


def _parse_llm_base_url(text: str) -> str:
    """HTTP(S) base URL for an OpenAI-compatible endpoint (Requirement 38.3).

    The error messages never echo the value: a base URL may carry credentials in its userinfo,
    and Requirement 38.6 forbids writing those anywhere. The caller marks this field `secret`
    as well, so the raw text is never appended to a settings error.
    """
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("must be an HTTP or HTTPS URL with a host")
    if parts.username or parts.password:
        # Credentials belong in BONEYARD_LLM_API_KEY.
        raise ValueError("must not embed credentials")
    try:
        parts.port  # noqa: B018 - raises ValueError for a non-numeric or out-of-range port
    except ValueError:
        raise ValueError("has an invalid port") from None
    return text


# --------------------------------------------------------------------------------------
# The frozen settings object.
# --------------------------------------------------------------------------------------


class BoneyardSettings(BaseModel):
    """Frozen Core_Engine settings. Field names match the `BONEYARD_` variable suffixes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Requirement 4.6: the LLM reply timeout is fixed, not configurable.
    LLM_TIMEOUT_S: ClassVar[float] = 15.0

    RUN_MODE: RunMode
    APP: AppId
    HOSTED: bool = False
    # Start every new Dashboard session from the canonical simulation state (hosted demo).
    RESET_ON_CONNECT: bool = False
    OPERATOR_TOKEN: SecretStr | None = None
    VERTICAL_CONFLICT_BAND_FT: int = 0
    SIM_STEP_INTERVAL_S: float = 2.0
    SIM_AIRBORNE_DRAIN: int = 1
    # Range 5–3,600 s is checked by the App 2 plugin's validate_settings (18.9); the core
    # only requires a number so App 1 is unaffected.
    OVERWATCH_DURATION_S: float = 120.0
    RECOVERY_WAIT_TIMEOUT_S: float = 60.0
    CYCLE_TOKEN_CAP: int = 8_000
    CYCLE_RATE_LIMIT: int = 12
    RUN_TOKEN_BUDGET: int = 2_000_000
    CONTROL_RATE_LIMIT: int = 10
    LLM_MAX_OUTPUT_TOKENS: int = 1_024
    VERTIPORT_PADS: frozenset[Literal["A1", "A4"]] = frozenset()
    BROKER_MODE: BrokerMode = BrokerMode.EXTERNAL
    BROKER_URL: str = "mqtt://127.0.0.1:1883"
    BROKER_USER: str | None = None
    BROKER_PASSWORD: SecretStr | None = None
    LLM_PROVIDER: LlmProvider | None = None
    LLM_MODEL: str | None = None
    LLM_API_KEY: SecretStr | None = None
    # OpenAI-compatible endpoint (Requirement 38). Validated as an HTTP/HTTPS URL with a
    # host and no embedded credentials; never logged or sent to the Dashboard.
    LLM_BASE_URL: str | None = None

    @property
    def llm_configured(self) -> bool:
        """True when an LLM provider and its credentials are configured (26.6, 26.7)."""
        return self.LLM_PROVIDER is not None and self.LLM_API_KEY is not None

    @classmethod
    def load(
        cls,
        environ: Mapping[str, Any] | None = None,
        *,
        env_file: str | Path | None = None,
    ) -> BoneyardSettings:
        """Read and validate all settings once.

        `environ=None` reads the process environment (and `env_file` when given) through
        pydantic-settings; an explicit mapping is used as the only source. Raises
        `SettingsError` naming every invalid setting.
        """
        raw = _read_raw(environ, env_file)
        errors: list[SettingError] = []
        values: dict[str, Any] = {}

        def field(name: str, parse: Callable[[str], Any], *, required: bool = False,
                  secret: bool = False) -> None:
            setting = ENV_PREFIX + name.upper()
            text = raw[name]
            if text is None:
                if required:
                    errors.append(SettingError(setting, "is required"))
                return
            try:
                values[name.upper()] = parse(text)
            except ValueError as exc:
                detail = str(exc) if secret else f"{exc} (got {text[:40]!r})"
                errors.append(SettingError(setting, detail))

        field("run_mode", _enum(RunMode), required=True)
        field("app", _enum(AppId), required=True)
        field("hosted", _parse_bool)
        field("reset_on_connect", _parse_bool)
        field("operator_token", _parse_secret_token, secret=True)
        field("vertical_conflict_band_ft", _int_range(0, 1_000))
        field("sim_step_interval_s", _number_range(0.5, 10.0))
        field("sim_airborne_drain", _int_range(0, 10))
        field("overwatch_duration_s", _parse_number)
        field("recovery_wait_timeout_s", _number_range(10.0, 600.0))
        field("cycle_token_cap", _int_range(1, None))
        field("cycle_rate_limit", _int_range(1, None))
        field("run_token_budget", _int_range(1, None))
        field("control_rate_limit", _int_range(1, 100))
        field("llm_max_output_tokens", _int_range(1, None))
        field("vertiport_pads", _parse_pads)
        field("broker_mode", _enum(BrokerMode))
        field("broker_url", _parse_broker_url)
        field("broker_user", str)
        field("broker_password", SecretStr, secret=True)
        field("llm_provider", _enum(LlmProvider))
        field("llm_model", str)
        field("llm_api_key", SecretStr, secret=True)
        field("llm_base_url", _parse_llm_base_url, secret=True)

        invalid = {e.setting for e in errors}

        def ok(name: str) -> bool:
            return ENV_PREFIX + name not in invalid

        run_mode = values.get("RUN_MODE")
        if run_mode is RunMode.HARDWARE:
            if values.get("HOSTED"):
                # Requirement 11.3.
                errors.append(SettingError(
                    ENV_PREFIX + "RUN_MODE",
                    "HARDWARE mode is not permitted in the hosted deployment "
                    "(BONEYARD_HOSTED=true)",
                ))
            if "OPERATOR_TOKEN" not in values and ok("OPERATOR_TOKEN"):
                # Requirement 11.2.
                errors.append(SettingError(
                    ENV_PREFIX + "OPERATOR_TOKEN", "is required when BONEYARD_RUN_MODE=HARDWARE"))
            if values.get("BROKER_MODE") is BrokerMode.EMBEDDED:
                # Requirement 27.2: the in-process broker has no listener and no ACL for devices.
                errors.append(SettingError(
                    ENV_PREFIX + "BROKER_MODE",
                    "embedded is only allowed with BONEYARD_RUN_MODE=SIM",
                ))

        # Cross-field token limits (26.2 and the LLM_MAX_OUTPUT_TOKENS design setting);
        # defaults apply to absent settings, and an already invalid value is not re-reported.
        defaults = cls.model_fields
        cap = values.get("CYCLE_TOKEN_CAP", defaults["CYCLE_TOKEN_CAP"].default)
        if ok("CYCLE_TOKEN_CAP"):
            budget = values.get("RUN_TOKEN_BUDGET", defaults["RUN_TOKEN_BUDGET"].default)
            if ok("RUN_TOKEN_BUDGET") and budget < cap:
                errors.append(SettingError(
                    ENV_PREFIX + "RUN_TOKEN_BUDGET",
                    f"must be at least BONEYARD_CYCLE_TOKEN_CAP ({cap}), got {budget}",
                ))
            max_out = values.get("LLM_MAX_OUTPUT_TOKENS", defaults["LLM_MAX_OUTPUT_TOKENS"].default)
            if ok("LLM_MAX_OUTPUT_TOKENS") and max_out >= cap:
                errors.append(SettingError(
                    ENV_PREFIX + "LLM_MAX_OUTPUT_TOKENS",
                    f"must be below BONEYARD_CYCLE_TOKEN_CAP ({cap}), got {max_out}",
                ))

        if errors:
            raise SettingsError(errors)
        return cls(**values)


def _parse_secret_token(text: str) -> SecretStr:
    if len(text) < MIN_OPERATOR_TOKEN_LENGTH:
        raise ValueError(f"must be at least {MIN_OPERATOR_TOKEN_LENGTH} characters")
    return SecretStr(text)
