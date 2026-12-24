"""Chat model factory: Claude, OpenAI, any OpenAI-compatible server, or the offline scripted model.

The system is model-agnostic on purpose: guardrails and the autonomy gate sit outside the model, so a
cheaper or local model can be swapped in and the evals show what it costs in autonomy, not in safety.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from langchain_core.language_models import BaseChatModel

from undebit.config import Settings
from undebit.llm.scripted import make_scripted_model

DEFAULT_CLAUDE_MODEL = "claude-opus-5-5"


@dataclass(frozen=True)
class Preset:
    base_url: str
    key_env: str
    default_model: str | None = None


# OpenAI-compatible endpoints. Model ids change often, so most presets ask for UNDEBIT_LLM_MODEL.
PRESETS: dict[str, Preset] = {
    "ollama": Preset("http://localhost:11434/v1", "OLLAMA_API_KEY", "qwen3:8b"),
    "openrouter": Preset("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "xai": Preset("https://api.x.ai/v1", "XAI_API_KEY"),
    "dashscope": Preset("https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY"),
    "zhipu": Preset("https://api.z.ai/api/paas/v4", "ZAI_API_KEY"),
    "moonshot": Preset("https://api.moonshot.ai/v1", "MOONSHOT_API_KEY"),
}


def server_address(settings: Settings) -> str | None:
    """Where the model is called, or None for the provider's own default. The client libraries also read their own
    environment variables; those are read here instead, in the same order, so that the agent's version
    (agent/version.py) names the server that is really used."""
    provider = settings.resolved_llm_provider()
    if provider == "anthropic":
        return (
            settings.llm_base_url
            or os.environ.get("ANTHROPIC_API_URL")
            or os.environ.get("ANTHROPIC_BASE_URL")
        ) or None
    if (
        provider == "openai"
    ):  # UNDEBIT_LLM_BASE_URL belongs to openai_compatible: the OpenAI key must not go there
        return os.environ.get("OPENAI_API_BASE") or os.environ.get("OPENAI_BASE_URL") or None
    if provider == "openai_compatible":
        preset = PRESETS.get(settings.llm_preset or "")
        return settings.llm_base_url or (preset.base_url if preset else None)
    return None


def make_chat_model(settings: Settings) -> tuple[BaseChatModel, str]:
    """Returns (model, label). The label names the provider and model for traces and reports."""
    provider = settings.resolved_llm_provider()
    base_url = server_address(settings)
    at_server = {"base_url": base_url} if base_url else {}

    if provider == "scripted":
        model = make_scripted_model(
            settings.chaos_rate, settings.chaos_seed, reply_chaos_rate=settings.reply_chaos_rate
        )
        return model, model.model_name

    if provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        name = settings.llm_model or DEFAULT_CLAUDE_MODEL
        kwargs: dict = {
            "model": name,
            "max_tokens": 16000,
            "timeout": settings.llm_timeout_s,
            "max_retries": 2,
            "effort": settings.llm_effort,
            **at_server,
        }
        if name.startswith(("claude-opus-5", "claude-fable-5", "claude-sonnet-5-5")):
            # On a safety-classifier refusal the API re-runs the request on a fallback model it picks.
            kwargs["betas"] = ["server-side-fallback-2026-07-01"]
            kwargs["model_kwargs"] = {"fallbacks": "default"}
        return ChatAnthropic(**kwargs), f"anthropic:{name}"

    from langchain_openai import ChatOpenAI

    if provider == "openai":
        name = settings.llm_model or "gpt-5.2"
        return ChatOpenAI(
            model=name, timeout=settings.llm_timeout_s, max_retries=2, use_responses_api=False, **at_server
        ), f"openai:{name}"

    preset = PRESETS.get(settings.llm_preset or "")
    if not base_url:
        raise ValueError("openai_compatible needs UNDEBIT_LLM_BASE_URL or UNDEBIT_LLM_PRESET")
    name = settings.llm_model or (preset.default_model if preset else None)
    if not name:
        raise ValueError(f"set UNDEBIT_LLM_MODEL for preset {settings.llm_preset!r}")
    api_key = settings.llm_api_key or (os.environ.get(preset.key_env) if preset else None) or "not-needed"
    extra = {"reasoning_effort": settings.llm_reasoning_effort} if settings.llm_reasoning_effort else {}
    model = ChatOpenAI(
        model=name,
        api_key=api_key,
        timeout=settings.llm_timeout_s,
        max_retries=2,
        use_responses_api=False,  # OpenAI-compatible servers speak Chat Completions
        **at_server,
        **extra,
    )
    return model, f"{settings.llm_preset or 'openai_compatible'}:{name}"
