"""CASE — conservative prompt-size estimates for the shared Ollama client.

No tokenizer is installed for the workspace model, and the model is chosen in
Workspace Settings at run time (``qwen3.5:9b`` by default). A tokenizer that does
not match the served model would give a false sense of precision, so this module
uses one deliberately small ratio instead: 3 characters per token. English prose
averages about 4 characters per token and Malay about 3.5, so the estimate
overstates the prompt on purpose. A fixed safety margin covers the chat template
and a small estimation error.

The estimate can only make the client more careful. It is a budget check before
a request is sent, never a replacement for a real token count and never a cut
applied to user text.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from .config import (
    CONTEXT_SAFETY_TOKENS,
    DEFAULT_NUM_CTX,
    DEFAULT_NUM_PREDICT,
)

CHARS_PER_TOKEN = 3.0
# Room kept free when the catalogue is sized against a token budget.
CATALOGUE_CHAR_MARGIN = 200


def estimate_tokens(text: str | None) -> int:
    """A conservative token estimate for one message's content.

    Role markers and separators are not counted here; the 256-token safety
    margin in `CONTEXT_SAFETY_TOKENS` covers them several times over.
    """
    if not text:
        return 0
    return int(math.ceil(len(text) / CHARS_PER_TOKEN))


def estimate_messages_tokens(messages: Sequence[dict[str, str]]) -> int:
    """Estimate a whole chat request, one message at a time."""
    return sum(estimate_tokens(str(message.get("content") or "")) for message in messages)


def tokens_to_chars(tokens: int) -> int:
    """How many characters the conservative estimate allows for `tokens`."""
    return max(0, int(tokens * CHARS_PER_TOKEN))


def default_prompt_token_budget() -> int:
    """The budget of a client built from the shipped defaults."""
    return max(0, DEFAULT_NUM_CTX - DEFAULT_NUM_PREDICT - CONTEXT_SAFETY_TOKENS)


def prompt_fits(messages: Sequence[dict[str, str]], budget_tokens: int) -> bool:
    """True when the request is estimated to fit inside the prompt budget."""
    return estimate_messages_tokens(messages) <= budget_tokens


__all__ = [
    "CHARS_PER_TOKEN",
    "CATALOGUE_CHAR_MARGIN",
    "default_prompt_token_budget",
    "estimate_messages_tokens",
    "estimate_tokens",
    "prompt_fits",
    "tokens_to_chars",
]
