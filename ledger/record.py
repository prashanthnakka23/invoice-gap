"""What a single billable call looks like, and what a dashboard usually records.

The distinction this module exists to make: a **logical request** is what your
product did once. A **call** is what the provider billed. Those are not the same
number, and nearly every cost dashboard conflates them.

One logical request becomes several billed calls when:

    the first two attempts time out and the client retries
    the user closes the tab and the stream is abandoned half-written
    a tool-use loop makes four round trips to answer one question

A meter that increments once per logical request undercounts all three. The
ledger here records one row per *call*, carries the logical request id, and
keeps the attempt number, so the gap can be decomposed later instead of showing
up as an unexplained lump at the end of the month.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime

from pricing import rate_for

# Outcomes. The ones that matter are the ones people assume are free.
OK = "ok"
RETRIED = "retried"          # failed, a later attempt succeeded. Still billed.
ABORTED = "aborted"          # client went away mid-stream. Billed for what was generated.
FILTERED = "filtered"        # refused or safety-filtered. Input is still billed.
FAILED = "failed"            # provider-side error. Usually not billed, sometimes is.

BILLED_OUTCOMES = {OK, RETRIED, ABORTED, FILTERED}


@dataclass
class Call:
    """One billable call.

    `request_id` groups attempts belonging to the same logical request.
    `attempt` is 1-based. The labels are the whole point of the exercise: spend
    you cannot attribute is spend you cannot govern, and attribution has to be
    captured at call time because nothing downstream can reconstruct it.
    """
    call_id: str
    request_id: str
    ts: str                       # ISO-8601
    model: str
    outcome: str = OK
    attempt: int = 1

    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0

    # Attribution. Empty string means unattributed, which is tracked rather than
    # hidden: the share of spend with no owner is the number that decides
    # whether any of this is usable for chargeback.
    team: str = ""
    feature: str = ""
    customer: str = ""
    environment: str = "prod"

    extra: dict = field(default_factory=dict)

    @property
    def day(self) -> date:
        return datetime.fromisoformat(self.ts.replace("Z", "+00:00")).date()

    @property
    def attributed(self) -> bool:
        return bool(self.team)

    def cost(self) -> float:
        """What this call actually costs, at the rate in force on its own day.

        An aborted stream bills for the tokens that were generated before the
        client disconnected, not zero and not the full requested length. That is
        the case client-side meters miss most often, because the client is gone
        and never receives the usage payload that would have told it.
        """
        if self.outcome not in BILLED_OUTCOMES:
            return 0.0
        r = rate_for(self.model, self.day)
        return r.cost(
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_input_tokens,
            cache_write_tokens=self.cache_write_tokens,
            output_tokens=self.output_tokens,
        )

    def naive_cost(self) -> float:
        """What a typical dashboard would report for this call.

        Three errors, all of them ordinary:

        1. every input token billed at the plain input rate, so cache reads are
           overcounted and cache writes undercounted
        2. only the successful attempt counted, so retries vanish
        3. aborted and filtered calls counted as free

        This is not a strawman. It is what you get from summing a client SDK's
        usage object and multiplying by two numbers from a pricing page.
        """
        if self.outcome != OK:
            return 0.0
        r = rate_for(self.model, self.day)
        all_input = self.input_tokens + self.cached_input_tokens + self.cache_write_tokens
        return r.cost(input_tokens=all_input, output_tokens=self.output_tokens)


def load_jsonl(path) -> list:
    out = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                out.append(Call(**json.loads(line)))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{n}: bad ledger row: {exc}") from exc
    return out


def dump_jsonl(path, calls) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for c in calls:
            fh.write(json.dumps(asdict(c)) + "\n")
