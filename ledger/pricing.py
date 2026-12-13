"""The price book, and why it is dated rather than a constant.

Every LLM cost dashboard I have seen multiplies tokens by a number someone
pasted into the code six months ago. Two things go wrong with that.

Rates change, and they change mid-month. A price book without an effective date
silently reprices January at March's rates, and the error is invisible because
the output still looks like money.

And there is not one rate per model. There are four, and they differ by an order
of magnitude:

    input           the baseline
    cached_input    cheaper, often 10x cheaper
    cache_write     MORE expensive than plain input, often 1.25x
    output          most expensive, often 3-5x input

A meter that counts "tokens" and applies one rate gets cache reads wrong in one
direction and cache writes wrong in the other, which is how a dashboard can be
20% under on the invoice while every individual number in it looks sane.

The rates below are illustrative and shaped like real public pricing. They are
not any provider's current rates, and nothing here should be used to predict a
bill. The point of the repository is the reconciliation, not the price book.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Rate:
    """USD per million tokens."""
    input: float
    cached_input: float
    cache_write: float
    output: float

    def cost(self, *, input_tokens: int = 0, cached_input_tokens: int = 0,
             cache_write_tokens: int = 0, output_tokens: int = 0) -> float:
        return (
            input_tokens * self.input
            + cached_input_tokens * self.cached_input
            + cache_write_tokens * self.cache_write
            + output_tokens * self.output
        ) / 1_000_000


# model -> list of (effective_from, Rate), newest last.
PRICE_BOOK: dict = {
    "frontier-large": [
        (date(2026, 1, 1), Rate(input=3.00, cached_input=0.30,
                                cache_write=3.75, output=15.00)),
        # A mid-month cut. Deliberately mid-month, because that is when they
        # actually happen and it is the case a flat constant cannot express.
        (date(2026, 11, 12), Rate(input=2.50, cached_input=0.25,
                                  cache_write=3.13, output=12.50)),
    ],
    "frontier-small": [
        (date(2026, 1, 1), Rate(input=0.80, cached_input=0.08,
                                cache_write=1.00, output=4.00)),
    ],
    "embed-small": [
        # Embeddings have no output and no cache. Modelling them with the same
        # four-rate shape and zeroes is less clever than a separate type and far
        # less likely to silently drop a cost category later.
        (date(2026, 1, 1), Rate(input=0.02, cached_input=0.02,
                                cache_write=0.02, output=0.0)),
    ],
}


class UnknownModel(KeyError):
    """Raised rather than defaulted.

    Defaulting an unknown model to zero means a new model quietly costs nothing
    on the dashboard, which is the single easiest way to lose a five-figure line
    item. Defaulting it to the most expensive rate is no better: it invents
    spend that never happened. Refusing is the only honest option.
    """


def rate_for(model: str, on: date) -> Rate:
    entries = PRICE_BOOK.get(model)
    if not entries:
        raise UnknownModel(
            f"no price book entry for model {model!r}. Add it to PRICE_BOOK "
            f"with an effective date; do not let it bill at zero.")
    chosen = None
    for effective_from, rate in entries:
        if on >= effective_from:
            chosen = rate
    if chosen is None:
        raise UnknownModel(
            f"model {model!r} has no rate effective on {on}; earliest is "
            f"{entries[0][0]}")
    return chosen


def models() -> list:
    return sorted(PRICE_BOOK)
