"""LLM provider construction for the Core_Engine entry point (design "Technology choices":
LLM provider; Requirements 4.6, 26.6, 26.7).

`BONEYARD_LLM_PROVIDER` selects `anthropic`, `openai`, `bedrock`, or `openai-compatible`; the
result is any LangChain `BaseChatModel` that supports `bind_tools`. The provider integration
packages are optional and imported lazily, so the core and both app suites never need them
(21.8):

| Provider | Package | Class |
|---|---|---|
| `anthropic` | `langchain-anthropic` | `ChatAnthropic` |
| `openai` | `langchain-openai` | `ChatOpenAI` |
| `bedrock` | `langchain-aws` | `ChatBedrockConverse` |
| `openai-compatible` | `langchain-openai` | `ChatOpenAI` with `base_url=BONEYARD_LLM_BASE_URL` |

With no provider or no credentials (`settings.llm_configured` false), no model is built and the
CycleRunner applies 26.6 (SIM: Scripted_Fallback_Policy) or 26.7 (HARDWARE: `AGENT_TIMEOUT`
`NO_LLM_CONFIGURED`). A configured provider whose package is missing, or a configured provider
without `BONEYARD_LLM_MODEL`, is a startup error; the Core_Engine does not silently fall back.
`openai-compatible` additionally requires `BONEYARD_LLM_BASE_URL` (38.2-38.4), reported by
`llm_setting_errors` before `build_chat_model` runs.

The API key stays a `SecretStr` and is handed to the client as such; it is never logged. The
15 s reply timeout is enforced by the Foreman graph, so the client gets `timeout=15` and no
retries, and `max_tokens = LLM_MAX_OUTPUT_TOKENS` bounds each reply (26.4).
"""

from __future__ import annotations

import importlib
from typing import Any, Final

from core_engine.settings import BoneyardSettings, LlmProvider

__all__ = ["PROVIDER_PACKAGES", "LlmConfigError", "build_chat_model", "llm_setting_errors"]


class LlmConfigError(Exception):
    """The configured LLM provider cannot be built; reported at startup (exit code 2)."""


# provider -> (import module, distribution to install, class name)
PROVIDER_PACKAGES: Final[dict[LlmProvider, tuple[str, str, str]]] = {
    LlmProvider.ANTHROPIC: ("langchain_anthropic", "langchain-anthropic", "ChatAnthropic"),
    LlmProvider.OPENAI: ("langchain_openai", "langchain-openai", "ChatOpenAI"),
    LlmProvider.BEDROCK: ("langchain_aws", "langchain-aws", "ChatBedrockConverse"),
    LlmProvider.OPENAI_COMPATIBLE: ("langchain_openai", "langchain-openai", "ChatOpenAI"),
}


def llm_setting_errors(settings: BoneyardSettings) -> list[str]:
    """Startup errors for the LLM settings, naming each missing setting (38.2-38.4).

    `openai-compatible` always reports its missing base URL, model, and key, because its
    endpoint and credentials have no provider default. Other providers keep the existing
    behaviour: a provider with a key needs a model name. `BoneyardSettings` already rejects a
    malformed base URL before this runs.
    """
    if settings.LLM_PROVIDER is LlmProvider.OPENAI_COMPATIBLE:
        errors: list[str] = []
        if not settings.LLM_BASE_URL:
            errors.append(
                "BONEYARD_LLM_BASE_URL: is required when "
                "BONEYARD_LLM_PROVIDER=openai-compatible"
            )
        if not settings.LLM_MODEL:
            errors.append(
                "BONEYARD_LLM_MODEL: is required when BONEYARD_LLM_PROVIDER=openai-compatible"
            )
        if settings.LLM_API_KEY is None:
            errors.append(
                "BONEYARD_LLM_API_KEY: is required when BONEYARD_LLM_PROVIDER=openai-compatible"
            )
        return errors
    if settings.llm_configured and not settings.LLM_MODEL:
        return [
            "BONEYARD_LLM_MODEL: is required when BONEYARD_LLM_PROVIDER and BONEYARD_LLM_API_KEY are set"
        ]
    return []


def build_chat_model(settings: BoneyardSettings) -> Any | None:
    """The configured chat model, or None when no LLM is configured."""
    if not settings.llm_configured:
        return None
    errors = llm_setting_errors(settings)
    if errors:
        raise LlmConfigError("; ".join(errors))
    provider = settings.LLM_PROVIDER
    assert provider is not None and settings.LLM_API_KEY is not None
    module_name, dist, class_name = PROVIDER_PACKAGES[provider]
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        raise LlmConfigError(
            f"BONEYARD_LLM_PROVIDER={provider.value}: the provider package {dist!r} is not "
            f"installed (install it, or unset BONEYARD_LLM_PROVIDER to run without an LLM)"
        ) from None
    cls = getattr(module, class_name, None)
    if cls is None:
        raise LlmConfigError(f"BONEYARD_LLM_PROVIDER={provider.value}: {dist} has no {class_name}")

    timeout = BoneyardSettings.LLM_TIMEOUT_S
    max_tokens = settings.LLM_MAX_OUTPUT_TOKENS
    kwargs: dict[str, Any]
    if provider is LlmProvider.BEDROCK:
        # Bedrock authenticates through the AWS credential chain (environment, profile, or
        # role); `BONEYARD_LLM_API_KEY` only marks the LLM as configured (26.6, 26.7).
        kwargs = {"model": settings.LLM_MODEL, "max_tokens": max_tokens}
    else:
        kwargs = {
            "model": settings.LLM_MODEL,
            "api_key": settings.LLM_API_KEY,
            "max_tokens": max_tokens,
            "timeout": timeout,
            "max_retries": 0,
        }
        if provider is LlmProvider.OPENAI_COMPATIBLE:
            # The OpenAI-compatible endpoint (38.2); never logged or sent to the browser.
            kwargs["base_url"] = settings.LLM_BASE_URL
    try:
        model = cls(**kwargs)
    except Exception as exc:
        # The message of a provider constructor error never contains the key we passed as a
        # SecretStr, but only the exception type is reported to be safe.
        raise LlmConfigError(
            f"BONEYARD_LLM_PROVIDER={provider.value}: cannot create {class_name} ({type(exc).__name__})"
        ) from None
    if not callable(getattr(model, "bind_tools", None)):
        raise LlmConfigError(f"BONEYARD_LLM_PROVIDER={provider.value}: {class_name} does not support bind_tools")
    return model
