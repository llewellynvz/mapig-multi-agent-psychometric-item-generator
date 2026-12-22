from __future__ import annotations

import logging
from functools import lru_cache
from typing import Optional, Union

from langchain_anthropic import ChatAnthropic
from langchain_openai import AzureChatOpenAI, ChatOpenAI

from backend.settings import settings


# Agent model overrides for cost optimization
# Format: "agent_name": ("provider", "model_name")
AGENT_MODEL_OVERRIDES = {
    "bias_reviewer": ("openai", settings.AUX_OPENAI_MODEL),  # Cost-effective for fairness detection
    "critic": ("openai", settings.AUX_OPENAI_MODEL),  # Cost-effective, has rule fallback (90% zero-token)
    # Phase 14-16: PFA + Expert Panel + Persona Validator
    "persona_validator": ("openai", settings.AUX_OPENAI_MODEL),  # Lightweight ambiguity detection
    "expert_panel_psychometric": ("openai", settings.AUX_OPENAI_MODEL),  # Cost-controlled face validity
    "expert_panel_domain": ("openai", settings.AUX_OPENAI_MODEL),  # Cost-controlled construct fidelity
    "expert_panel_localization": ("openai", settings.AUX_OPENAI_MODEL),  # Cost-controlled cultural fit
    # Phase 17: Synthetic-respondent pilot
    "synthetic_respondent": ("openai", settings.AUX_OPENAI_MODEL),  # One cheap call per simulated respondent
}


@lru_cache(maxsize=3)
def get_openai_chat_model(model: Optional[str] = None) -> ChatOpenAI:
    """Create (and cache) the OpenAI ChatOpenAI client.

    Args:
        model: Optional model name override. If not provided, uses settings.OPENAI_MODEL.

    Returns:
        ChatOpenAI instance configured for the specified model
    """
    if settings.LOCAL_LLM_BASE_URL:
        return _local_chat_model(settings.OPENAI_TEMPERATURE)
    if not settings.OPENAI_API_KEY:
        raise ValueError("OpenAI API key required for OpenAI models")

    model_name = model or settings.OPENAI_MODEL

    kwargs = {
        "model": model_name,
        "api_key": settings.OPENAI_API_KEY,
        "max_retries": 3,
        "timeout": 45,
    }
    if settings.OPENAI_TEMPERATURE is not None:
        kwargs["temperature"] = settings.OPENAI_TEMPERATURE
    if settings.OPENAI_BASE_URL:
        kwargs["base_url"] = settings.OPENAI_BASE_URL

    return ChatOpenAI(**kwargs)


@lru_cache(maxsize=1)
def get_azure_chat_model() -> AzureChatOpenAI:
    """Create (and cache) the AzureChatOpenAI client."""
    missing = []
    if not settings.AZURE_OPENAI_ENDPOINT:
        missing.append("AZURE_OPENAI_ENDPOINT")
    if not settings.AZURE_OPENAI_API_KEY:
        missing.append("AZURE_OPENAI_API_KEY")
    if not settings.AZURE_OPENAI_DEPLOYMENT:
        missing.append("AZURE_OPENAI_DEPLOYMENT")
    if missing:
        raise ValueError("APP_MODE=azure but missing required settings: " + ", ".join(missing))

    return AzureChatOpenAI(
        azure_endpoint=settings.AZURE_OPENAI_ENDPOINT,
        api_key=settings.AZURE_OPENAI_API_KEY,
        azure_deployment=settings.AZURE_OPENAI_DEPLOYMENT,
        api_version=settings.AZURE_OPENAI_API_VERSION,
        temperature=0.2,
        max_retries=3,
        timeout=45,
    )


AZURE_CLIENT_TIMEOUT_SECONDS = 180


# TEMPORARY — remove after Azure evaluation
@lru_cache(maxsize=8)
def get_azure_test_chat_model(deployment: str, timeout: int) -> AzureChatOpenAI:
    """Create (and cache) an AzureChatOpenAI client authenticated via Azure AD certificate."""
    if not settings.AZURE_OPENAI_ENDPOINT:
        raise RuntimeError(
            "AZURE_TEST_OVERRIDE is enabled but AZURE_OPENAI_ENDPOINT is not set. "
            "Set it in .env, then restart the backend."
        )

    from backend.agents.azure_auth import (
        azure_token_provider,
        azure_token_provider_async,
        get_azure_credential,
    )

    get_azure_credential()

    return AzureChatOpenAI(
        azure_endpoint=settings.AZURE_OPENAI_ENDPOINT,
        azure_deployment=deployment,
        api_version=settings.AZURE_OPENAI_API_VERSION,
        azure_ad_token_provider=azure_token_provider,
        azure_ad_async_token_provider=azure_token_provider_async,
        max_retries=3,
        timeout=timeout,
    )


# TEMPORARY — remove after Azure evaluation
def _azure_test_route(
    agent_name: str,
    model_provider: str,
    use_chatgpt_critics: bool,
) -> Optional[AzureChatOpenAI]:
    """Mirror of the get_chat_model_for_agent decision tree for the Azure test override.

    Returns None for Claude-bound agents so the caller falls through to the
    normal allocation logic unchanged.
    """
    deployment = _azure_deployment_for(agent_name, model_provider, use_chatgpt_critics)
    if deployment is None:
        return None
    return get_azure_test_chat_model(deployment, _client_timeout_for(agent_name))


def _client_timeout_for(agent_name: str) -> int:
    if agent_name == "meta_editor":
        return settings.META_EDITOR_TIMEOUT_SECONDS
    return AZURE_CLIENT_TIMEOUT_SECONDS


def _azure_deployment_for(
    agent_name: str,
    model_provider: str,
    use_chatgpt_critics: bool,
) -> Optional[str]:
    if settings.AZURE_TEST_SCOPE == "all_agents":
        return settings.AZURE_FRONTIER_DEPLOYMENT

    CRITIC_AGENTS = ["linguistic_reviewer", "bias_reviewer", "content_reviewer", "critic"]

    if use_chatgpt_critics and agent_name in CRITIC_AGENTS:
        return settings.AZURE_FRONTIER_DEPLOYMENT

    if agent_name == "item_writer":
        return None

    if settings.AGENT_MODEL_OVERRIDES_ENABLED and agent_name in AGENT_MODEL_OVERRIDES:
        override_provider, _ = AGENT_MODEL_OVERRIDES[agent_name]
        if override_provider == "openai":
            return settings.AZURE_CHEAP_DEPLOYMENT
        return None

    if model_provider == "openai":
        return settings.AZURE_FRONTIER_DEPLOYMENT

    return None


# TEMPORARY — remove after Azure evaluation
def _get_azure_test_analytics_model() -> AzureChatOpenAI:
    """Azure-hosted replacement for the GPT-5.2 analytics client."""
    if not settings.AZURE_OPENAI_ENDPOINT:
        raise RuntimeError(
            "AZURE_TEST_OVERRIDE is enabled but AZURE_OPENAI_ENDPOINT is not set. "
            "Set it in .env, then restart the backend."
        )

    from backend.agents.azure_auth import (
        azure_token_provider,
        azure_token_provider_async,
        get_azure_credential,
    )

    get_azure_credential()

    kwargs = {
        "azure_endpoint": settings.AZURE_OPENAI_ENDPOINT,
        "azure_deployment": settings.AZURE_FRONTIER_DEPLOYMENT,
        "api_version": settings.AZURE_OPENAI_API_VERSION,
        "azure_ad_token_provider": azure_token_provider,
        "azure_ad_async_token_provider": azure_token_provider_async,
        "max_tokens": 25000,
        "max_retries": 2,
        "timeout": 30,
    }

    from pydantic import ValidationError

    try:
        return AzureChatOpenAI(reasoning_effort="high", **kwargs)
    except (TypeError, ValidationError):
        import logging

        logging.getLogger(__name__).warning(
            "AzureChatOpenAI rejected reasoning_effort='high'; creating analytics client without it"
        )
        return AzureChatOpenAI(**kwargs)


def _to_openrouter_slug(model: str) -> str:
    """Map internal model names (claude-sonnet-4-5) to OpenRouter slugs (anthropic/claude-sonnet-4.5)."""
    head, sep, tail = model.rpartition("-")
    if sep and tail.isdigit():
        return f"anthropic/{head}.{tail}"
    return f"anthropic/{model}"


TEMPERATURE_MODEL_PREFIXES = ("claude-sonnet-4-6", "claude-opus-4-6", "claude-haiku-4-5", "claude-opus-4-5", "claude-sonnet-4-5")


def _local_chat_model(temperature: Optional[float] = 0.2) -> ChatOpenAI:
    return ChatOpenAI(
        model=settings.LOCAL_LLM_MODEL,
        api_key="local",
        base_url=settings.LOCAL_LLM_BASE_URL,
        temperature=temperature,
        max_retries=1,
        timeout=settings.LOCAL_LLM_TIMEOUT,
        reasoning_effort=settings.LOCAL_LLM_REASONING_EFFORT,
    )


@lru_cache(maxsize=2)
def get_claude_chat_model(model: str = "claude-opus-4-6", temperature: Optional[float] = 0.2):
    """Create (and cache) the Claude chat client.

    When CLAUDE_BASE_URL is set, Claude routes through an OpenAI-compatible
    endpoint (e.g. OpenRouter) using the OpenAI SDK, so we can run Claude
    without a direct Anthropic key. Otherwise uses the native Anthropic SDK.

    Args:
        model: Claude model name (e.g., "claude-opus-4-6", "claude-sonnet-4-5")
        temperature: sampling temperature, sent only to TEMPERATURE_MODEL_PREFIXES models

    Raises:
        ValueError: If CLAUDE_API_KEY is not configured
    """
    if settings.LOCAL_LLM_BASE_URL:
        return _local_chat_model(temperature)
    if not settings.CLAUDE_API_KEY:
        raise ValueError("CLAUDE_API_KEY required for Claude models")
    if not model.replace(".", "-").startswith(TEMPERATURE_MODEL_PREFIXES):
        if temperature is not None:
            logging.getLogger(__name__).warning("MODEL_DEFAULT_SAMPLING model=%s ignores temperature=%s", model, temperature)
        temperature = None

    if settings.CLAUDE_BASE_URL:
        # Route Claude through an OpenAI-compatible proxy (OpenRouter).
        return ChatOpenAI(
            model=_to_openrouter_slug(model),
            api_key=settings.CLAUDE_API_KEY,
            base_url=settings.CLAUDE_BASE_URL,
            temperature=temperature,
            max_retries=3,
            timeout=45,
        )

    # Direct Anthropic path (prompt caching enabled)
    return ChatAnthropic(
        model=model,
        api_key=settings.CLAUDE_API_KEY,
        temperature=temperature,
        max_retries=3,
        timeout=45,
        # Enable prompt caching to reduce input token costs by ~50% for repeated prompts
        default_headers={"anthropic-beta": "prompt-caching-2024-07-31"},
    )


def get_validator_model() -> ChatAnthropic:
    """Get validation model (always Opus for highest accuracy).

    Returns:
        ChatAnthropic instance configured with claude-opus-4-6

    Raises:
        ValueError: If CLAUDE_API_KEY is not configured
    """
    return get_claude_chat_model(model=settings.VALIDATOR_MODEL)


def get_gpt52_analytics_model() -> Union[ChatOpenAI, AzureChatOpenAI]:
    """Get GPT-5.2 reasoning model for analytics tasks.

    Configured with hardcoded high reasoning effort per user decision.
    Used by correlation_node, comparison_node, cross_construct_node in Phases 8-10.
    GPT-5.2 for analytics only — item writer/reviewers stay Claude (existing allocation preserved).

    Returns:
        ChatOpenAI configured with GPT-5.2 and high reasoning effort

    Raises:
        ValueError: If OPENAI_API_KEY not configured
    """
    if settings.LOCAL_LLM_BASE_URL:
        return _local_chat_model()
    if settings.AZURE_TEST_OVERRIDE:
        return _get_azure_test_analytics_model()

    if not settings.OPENAI_API_KEY:
        raise ValueError("OPENAI_API_KEY required for GPT-5.2 analytics")

    reasoning_config = {
        "effort": "high",    # Hardcoded per user decision (not configurable)
        "summary": "auto",
    }

    # Note: Using max_tokens instead of max_completion_tokens for compatibility
    # langchain-openai maps max_tokens to the appropriate OpenAI parameter
    return ChatOpenAI(
        model="gpt-5.2",
        api_key=settings.OPENAI_API_KEY,
        reasoning=reasoning_config,
        max_tokens=25000,
        temperature=0.2,
        max_retries=2,
        timeout=30,  # Tight budget for Vercel 300s limit
    )


def get_chat_model_for_agent(
    agent_name: str,
    model_provider: str = "claude",
    use_chatgpt_critics: bool = False,
) -> Union[ChatOpenAI, AzureChatOpenAI, ChatAnthropic]:
    """Get LLM for specific agent with smart model allocation.

    Smart allocation for Claude provider:
    - validator agent: settings.VALIDATOR_MODEL (highest accuracy for critical validation)
    - all other agents: settings.CLAUDE_MAIN_MODEL (cost-effective for drafting/reviewing)

    Agent overrides (when AGENT_MODEL_OVERRIDES_ENABLED):
    - see AGENT_MODEL_OVERRIDES at module top (bias_reviewer, critic, persona
      validator, expert panel, synthetic respondent → settings.AUX_OPENAI_MODEL)

    ChatGPT critics toggle (when use_chatgpt_critics=True):
    - linguistic_reviewer, bias_reviewer, content_reviewer and critic use
      settings.CHATGPT_CRITIC_MODEL for cost comparison
    - Item writer and validator ALWAYS use Claude (unaffected by toggle)

    Args:
        agent_name: Agent identifier (e.g., "validator", "item_writer", "bias_reviewer")
        model_provider: "claude" or "openai"
        use_chatgpt_critics: Use ChatGPT for critic agents (cost comparison mode)

    Returns:
        Configured chat model instance

    Raises:
        ValueError: If required API key missing for selected provider
    """
    if settings.LOCAL_LLM_BASE_URL:
        return _local_chat_model()
    if settings.AZURE_TEST_OVERRIDE:
        azure_model = _azure_test_route(agent_name, model_provider, use_chatgpt_critics)
        if azure_model is not None:
            return azure_model

    # Define critic agents that can be switched to ChatGPT
    # NOTE: validator excluded — always uses Claude (Sonnet first, Opus on retry)
    # to prevent lazy identical-score evaluations from GPT models
    CRITIC_AGENTS = ["linguistic_reviewer", "bias_reviewer", "content_reviewer", "critic"]

    # Special case: ChatGPT critics toggle
    # When enabled, critic agents use ChatGPT (validator always stays on Claude)
    if use_chatgpt_critics and agent_name in CRITIC_AGENTS:
        return get_openai_chat_model(model=settings.CHATGPT_CRITIC_MODEL)

    # Ensure item writer ALWAYS uses Claude Sonnet (ignore toggle)
    if agent_name == "item_writer":
        if settings.ITEM_WRITER_BASE_URL:
            return ChatOpenAI(
                model=settings.ITEM_WRITER_MODEL,
                api_key=settings.ITEM_WRITER_API_KEY,
                base_url=settings.ITEM_WRITER_BASE_URL,
                temperature=0.2,
                max_retries=1,
                timeout=900,
            )
        return get_claude_chat_model(model=settings.CLAUDE_MAIN_MODEL)

    # Check for agent-specific overrides
    if settings.AGENT_MODEL_OVERRIDES_ENABLED and agent_name in AGENT_MODEL_OVERRIDES:
        override_provider, override_model = AGENT_MODEL_OVERRIDES[agent_name]
        if override_provider == "openai":
            return get_openai_chat_model(model=override_model)
        elif override_provider == "claude":
            return get_claude_chat_model(model=override_model)

    # Default allocation based on provider
    if model_provider == "claude":
        if agent_name == "validator":
            return get_claude_chat_model(model=settings.VALIDATOR_MODEL)
        else:
            # All other agents use Sonnet for cost optimization
            return get_claude_chat_model(model=settings.CLAUDE_MAIN_MODEL)
    elif model_provider == "openai":
        return get_openai_chat_model()
    else:
        raise ValueError(f"Unsupported model_provider: {model_provider}")


def get_chat_model() -> Union[ChatOpenAI, AzureChatOpenAI, ChatAnthropic]:
    """Return the configured chat model for the current APP_MODE."""
    if settings.LOCAL_LLM_BASE_URL:
        return _local_chat_model()
    if settings.APP_MODE == "openai":
        return get_openai_chat_model()
    if settings.APP_MODE == "azure":
        return get_azure_chat_model()
    if settings.APP_MODE == "claude":
        # Default to Sonnet for general use
        return get_claude_chat_model(model=settings.CLAUDE_MAIN_MODEL)
    raise RuntimeError("get_chat_model called in mock mode. Use the mock agents instead.")
