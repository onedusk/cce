"""Anthropic LLM adapter.

Wraps the Anthropic Python SDK. Phase 1 default provider.

Prompt caching: the provider automatically detects evidence block markers
in user messages and splits them into cached (static evidence) and uncached
(dynamic draft/feedback) content blocks. The system prompt is also cached.
This reduces input token costs by ~70% on multi-iteration write-verify loops.
See docs/internal/prompt-caching.md for design details.
"""

from __future__ import annotations

import logging

import anthropic

from cce.config.loader import ConfigError
from cce.config.types import LLMConfig
from cce.llm.base import LLMMessage, LLMResponse

logger = logging.getLogger(__name__)

# Evidence block end markers used by writer and verifier prompts.
# The provider splits user messages at these boundaries for caching.
_EVIDENCE_END_MARKERS = [
    "=== EVIDENCE END ===",
    "=== END EVIDENCE ===",
]

# Model capability rules, keyed by model-ID prefix. Only the Claude 5.x
# models are handled: `thinking`, `effort` and the output schema go to every
# model as configured, so a setting a model rejects comes back as its 400.
#
# Models that reject `thinking: {type: "disabled"}` with a 400 at every
# effort: Fable 5.x, Mythos 5.x, Opus 5.5 and Sonnet 5.5.
_NO_DISABLED_THINKING_MODEL_PREFIXES: tuple[str, ...] = (
    "claude-fable-5",
    "claude-mythos-5",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
)
# Models that reject it only at effort xhigh/max: Opus 5 and Haiku 5.5.
_NO_DISABLED_THINKING_AT_HIGH_EFFORT_MODEL_PREFIXES: tuple[str, ...] = (
    "claude-opus-5",
    "claude-haiku-5-5",
)


def _check_disabled_thinking(config: LLMConfig) -> None:
    """Raise ConfigError when ``thinking: disabled`` would 400 on every call."""
    if config.thinking != "disabled":
        return
    model = config.model
    if model.startswith(_NO_DISABLED_THINKING_MODEL_PREFIXES):
        raise ConfigError(
            f"thinking: disabled is rejected by {model}; unset thinking and "
            "lower effort instead."
        )
    if model.startswith(
        _NO_DISABLED_THINKING_AT_HIGH_EFFORT_MODEL_PREFIXES
    ) and config.effort in ("xhigh", "max"):
        raise ConfigError(
            f"thinking: disabled is rejected by {model} at effort "
            f"{config.effort}; use effort high or lower, or unset thinking."
        )


# Used when ``max_tokens`` is unset and the Models API lookup fails: the old
# default, which is safe on every current model.
FALLBACK_MAX_TOKENS = 21000
# Each model's maximum output, from the Models API, looked up once per process.
_MODEL_MAX_TOKENS: dict[str, int] = {}


class AnthropicProvider:
    """Async Anthropic API client with automatic prompt caching.

    Requests are streamed (``messages.stream`` + ``get_final_message``): the
    SDK refuses a non-streaming request whose ``max_tokens`` implies more
    than ten minutes of generation (~21,333 tokens), which capped every
    call below what current models allow.
    """

    def __init__(self, config: LLMConfig) -> None:
        _check_disabled_thinking(config)
        self._config = config
        self._client = anthropic.AsyncAnthropic(api_key=config.api_key, max_retries=2)

    async def complete(
        self,
        messages: list[LLMMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        system: str | None = None,
        output_schema: dict | None = None,
    ) -> LLMResponse:
        """Call the Anthropic messages API with automatic prompt caching.

        The system prompt and the evidence block within user messages are
        marked for caching. On subsequent calls with the same prefix, the
        API charges ~10% of the normal input token cost for cached tokens.
        """
        # Convert to Anthropic message format with cache-aware content blocks
        api_messages = [
            {"role": msg.role, "content": self._split_for_cache(msg.content)}
            for msg in messages
            if msg.role != "system"
        ]

        kwargs: dict = {
            "model": self._config.model,
            "messages": api_messages,
            "max_tokens": max_tokens or await self._default_max_tokens(),
        }
        # `temperature` is never sent: API version 2026-10-21 (the default of
        # SDK 2.x) rejects it on every model, at any value, with a 400. The
        # argument stays on the LLMProvider protocol for other providers.
        output_config: dict = {}
        if self._config.thinking is not None:
            kwargs["thinking"] = {"type": self._config.thinking}
        if self._config.effort is not None:
            output_config["effort"] = self._config.effort
        if output_schema is not None:
            # Structured outputs: the reply is constrained to valid JSON
            # matching the schema, so it always parses.
            output_config["format"] = {"type": "json_schema", "schema": output_schema}
        if output_config:
            kwargs["output_config"] = output_config

        # System prompt: prefer explicit arg, fall back to any system message in the list
        sys_prompt = system
        if sys_prompt is None:
            sys_messages = [m for m in messages if m.role == "system"]
            if sys_messages:
                sys_prompt = sys_messages[0].content
        if sys_prompt:
            kwargs["system"] = [
                {
                    "type": "text",
                    "text": sys_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]

        logger.debug(
            "Anthropic call: model=%s, messages=%d, max_tokens=%d",
            kwargs["model"],
            len(api_messages),
            kwargs["max_tokens"],
        )

        async with self._client.messages.stream(**kwargs) as stream:
            response = await stream.get_final_message()

        # Extract text from response content blocks
        content = ""
        for block in response.content:
            text = getattr(block, "text", None)  # text blocks only
            if isinstance(text, str):
                content += text

        return LLMResponse(
            content=content,
            model=response.model,
            usage={
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                # The SDK types both cache counts as Optional: None is 0.
                "cache_creation_input_tokens": (
                    getattr(response.usage, "cache_creation_input_tokens", 0) or 0
                ),
                "cache_read_input_tokens": (
                    getattr(response.usage, "cache_read_input_tokens", 0) or 0
                ),
            },
            stop_reason=response.stop_reason or "",
        )

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.close()

    async def _default_max_tokens(self) -> int:
        """``llm.max_tokens`` if set, else the model's maximum output from the
        Models API (cached per process), else ``FALLBACK_MAX_TOKENS`` for
        this call only."""
        if self._config.max_tokens is not None:
            return self._config.max_tokens
        model = self._config.model
        if model not in _MODEL_MAX_TOKENS:
            try:
                info = await self._client.models.retrieve(model)
                if not info.max_tokens:
                    raise ValueError("no max_tokens in the model info")
                _MODEL_MAX_TOKENS[model] = int(info.max_tokens)
            except Exception as e:  # any failure: keep working on the fallback
                logger.warning(
                    "Could not read max_tokens for %s from the Models API (%s); "
                    "using %d. Set llm.max_tokens / CCE_LLM_MAX_TOKENS to choose.",
                    model,
                    type(e).__name__,
                    FALLBACK_MAX_TOKENS,
                )
                # Not cached: the next call looks the model up again (COR-15).
                return FALLBACK_MAX_TOKENS
        return _MODEL_MAX_TOKENS[model]

    @staticmethod
    def _split_for_cache(content: str) -> list[dict]:
        """Split a message into cached (evidence) and uncached (dynamic) blocks.

        Detects evidence end markers used by the writer and verifier prompts.
        Everything up to and including the marker becomes a cached block;
        everything after (feedback, instructions) stays uncached.

        If no marker is found, returns the content as a single uncached block.
        """
        for marker in _EVIDENCE_END_MARKERS:
            idx = content.find(marker)
            if idx != -1:
                split_at = idx + len(marker)
                prefix = content[:split_at].strip()
                suffix = content[split_at:].strip()

                blocks: list[dict] = [
                    {
                        "type": "text",
                        "text": prefix,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
                if suffix:
                    blocks.append({"type": "text", "text": suffix})
                return blocks

        # No evidence marker found -- return as plain content
        return [{"type": "text", "text": content}]
