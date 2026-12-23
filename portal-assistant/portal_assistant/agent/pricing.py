"""Cost of a model call in micro-dollars (1 USD = 1 000 000)."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, fields
from decimal import ROUND_CEILING, Decimal
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)

MICROS = 1_000_000
# 10 USD per 1000 searches of the web, whatever the model. Failed ones are not billed.
SEARCH_MICROS = 10_000


@dataclass(frozen=True)
class Price:
    """USD per million tokens, which equals micro-dollars per token."""

    input: Decimal
    output: Decimal
    cache_read: Decimal
    cache_write_5m: Decimal
    cache_write_1h: Decimal


def _price(*values: str) -> Price:
    return Price(*(Decimal(value) for value in values))


PRICES = {
    "claude-opus-5-6": _price("4", "20", "0.20", "5", "8"),
    "claude-opus-5-5": _price("4", "20", "0.20", "5", "8"),
    "claude-opus-5": _price("5", "25", "0.50", "6.25", "10"),
    "claude-fable-5-2": _price("8", "40", "0.20", "10", "16"),
    "claude-fable-5-1": _price("10", "50", "0.25", "12.50", "20"),
    "claude-fable-5": _price("10", "50", "1", "12.50", "20"),
}

# An unknown model must not make the daily limit useless: the highest price of each kind.
HIGHEST = Price(*(max(getattr(price, item.name) for price in PRICES.values()) for item in fields(Price)))


@dataclass(frozen=True)
class Tokens:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    # Not tokens, but billed with the same call.
    web_searches: int = 0

    @property
    def context(self) -> int:
        """Size of the conversation after the call."""
        return self.input + self.output + self.cache_read + self.cache_write_5m + self.cache_write_1h


def tokens_of(usage: Any) -> Tokens:
    """`usage` of a Messages API response."""

    def count(source: Any, name: str) -> int:
        return int(getattr(source, name, None) or 0)

    written = count(usage, "cache_creation_input_tokens")
    split = getattr(usage, "cache_creation", None)
    long = min(count(split, "ephemeral_1h_input_tokens"), written) if split is not None else written
    # Without the split by lifetime the write counts at the higher price.
    return Tokens(
        input=count(usage, "input_tokens"),
        output=count(usage, "output_tokens"),
        cache_read=count(usage, "cache_read_input_tokens"),
        cache_write_5m=written - long,
        cache_write_1h=long,
        web_searches=count(getattr(usage, "server_tool_use", None), "web_search_requests"),
    )


def last_pass_of(usage: Any) -> Tokens | None:
    """A search makes the model read the conversation several times in one call, and `usage` is the sum of it.
    The last pass alone shows the size of the conversation. None: the API did not tell the passes."""
    passes = [item for item in getattr(usage, "iterations", None) or [] if item["type"] == "message"]
    return tokens_of(SimpleNamespace(**passes[-1])) if passes else None


def price_of(model: str) -> Price:
    price = PRICES.get(re.sub(r"-\d{8}$", "", model))
    if price is None:
        logger.warning("no price for model %s, the highest known price is used", model)
        return HIGHEST
    return price


def cost_micros(model: str, tokens: Tokens) -> int:
    price = price_of(model)
    total = sum(getattr(tokens, item.name) * getattr(price, item.name) for item in fields(Price))
    return int(Decimal(total).to_integral_value(rounding=ROUND_CEILING)) + tokens.web_searches * SEARCH_MICROS
