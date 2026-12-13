"""Reconcile three numbers that are never the same.

    naive      what your dashboard says you spent
    ledger     what this repository computes from the call log
    invoice    what the provider actually charged

Most tooling stops at the first number and most finance conversations start at
the third. The work is in the middle: explaining the distance between them in
terms somebody can act on.

The decomposition below is deliberately causal rather than statistical. "Retries
cost you $412 this month" is a sentence an engineer can do something about.
"Spend is 18% above forecast" is not.

One honest limit, stated up front rather than discovered later: the ledger can
only explain what it recorded. Anything the provider billed that never produced
a ledger row - a call from a service that is not instrumented, a console
experiment, a batch job someone ran by hand - lands in the residual. The
residual is reported, never absorbed, and never quietly distributed across the
causes to make the numbers tie out. A reconciler that always balances is a
reconciler that is lying about something.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from record import ABORTED, FILTERED, OK, RETRIED, Call

# The causes, in the order they are worth reading.
#
# These four and only these four, because together they are exactly the
# difference between the naive number and the ledger number. Not approximately:
# exactly, to the cent, and CI asserts it. A decomposition whose parts do not
# sum to the whole is a list of plausible-sounding contributors, which is what
# most cost "attribution" actually is.
CAUSES = ["retries", "aborted_streams", "filtered", "cache_mispricing"]

HUMAN = {
    "retries": "failed attempts that billed and produced nothing",
    "aborted_streams": "streams the client abandoned, billed for what was generated",
    "filtered": "refused or filtered responses, input still billed",
    "cache_mispricing": "cache reads and writes priced as plain input",
}


@dataclass
class Reconciliation:
    naive: float
    ledger: float
    invoice: float | None
    by_cause: dict = field(default_factory=dict)
    residual: float = 0.0
    calls: int = 0
    logical_requests: int = 0
    unattributed_spend: float = 0.0
    # Not a gap component. What a dashboard with one pinned rate per model would
    # have been wrong by, reported separately because the naive number here
    # already prices each call on its own day. Kept visible because pinning a
    # rate is the most common of all these mistakes and the easiest to fix.
    pinned_rate_error: float = 0.0

    @property
    def explained_gap(self) -> float:
        return sum(self.by_cause.values())

    @property
    def gap(self) -> float:
        """ledger minus naive. The causes sum to this exactly."""
        return self.ledger - self.naive

    @property
    def ties_out(self) -> bool:
        return abs(self.explained_gap - self.gap) < 0.005

    @property
    def naive_error_pct(self) -> float:
        """How wrong the dashboard is, as a share of the real bill."""
        truth = self.invoice if self.invoice is not None else self.ledger
        if truth <= 0:
            return 0.0
        return (self.naive - truth) / truth * 100.0

    @property
    def explained_pct(self) -> float:
        """Share of the invoice this reconciliation accounts for."""
        if not self.invoice or self.invoice <= 0:
            return 0.0
        return self.ledger / self.invoice * 100.0

    @property
    def unattributed_pct(self) -> float:
        if self.ledger <= 0:
            return 0.0
        return self.unattributed_spend / self.ledger * 100.0


def _pinned_rate_error(calls) -> float:
    """What pinning one rate for the whole period would cost you.

    A dashboard that hardcodes today's price and applies it to the whole month
    gets this wrong in whichever direction the price moved. Computed by
    repricing every call at the rate in force on the period's first day, which
    is exactly the mistake being measured.

    Reported on its own rather than folded into the gap, because the naive
    number here is already generous: it prices each call on the correct day. Any
    real dashboard is wrong by this much again, on top of everything else.
    """
    from datetime import date as _date

    from pricing import rate_for
    billed = [c for c in calls if c.cost() > 0]
    if not billed:
        return 0.0
    first_day: _date = min(c.day for c in billed)
    delta = 0.0
    for c in billed:
        actual = c.cost()
        r0 = rate_for(c.model, first_day)
        pinned = r0.cost(
            input_tokens=c.input_tokens,
            cached_input_tokens=c.cached_input_tokens,
            cache_write_tokens=c.cache_write_tokens,
            output_tokens=c.output_tokens,
        )
        delta += actual - pinned
    return delta


def _cache_mispricing_delta(calls) -> float:
    """What the dashboard's uniform input rate costs you, net.

    Only over calls the naive meter actually counts, which is the successful
    ones. Charging it for cache mispricing on a call it never saw at all would
    double-count against the retries line.

    Signed, and the sign is the interesting part. Cache reads make the naive
    number too high; cache writes make it too low. Reporting only the absolute
    size of the error hides that these cancel, which is why teams with heavy
    caching sometimes see a dashboard that looks roughly right while both of its
    halves are badly wrong.
    """
    from pricing import rate_for
    delta = 0.0
    for c in calls:
        if c.outcome != OK:
            continue
        r = rate_for(c.model, c.day)
        naive_input = (c.input_tokens + c.cached_input_tokens
                       + c.cache_write_tokens) * r.input
        true_input = (c.input_tokens * r.input
                      + c.cached_input_tokens * r.cached_input
                      + c.cache_write_tokens * r.cache_write)
        delta += (true_input - naive_input) / 1_000_000
    return delta


def reconcile(calls, invoice_total: float | None = None) -> Reconciliation:
    naive = sum(c.naive_cost() for c in calls)
    ledger = sum(c.cost() for c in calls)

    by_cause = dict.fromkeys(CAUSES, 0.0)

    # Each of these is a billed call the naive meter scores at zero, because it
    # only counts calls that succeeded. The successful attempt of a retried
    # request IS counted by the naive meter, so it does not belong here; what
    # the meter missed is the attempts that billed and returned nothing.
    by_cause["retries"] = sum(c.cost() for c in calls if c.outcome == RETRIED)
    by_cause["aborted_streams"] = sum(
        c.cost() for c in calls if c.outcome == ABORTED)
    by_cause["filtered"] = sum(c.cost() for c in calls if c.outcome == FILTERED)
    by_cause["cache_mispricing"] = _cache_mispricing_delta(calls)

    residual = (invoice_total - ledger) if invoice_total is not None else 0.0

    unattributed = sum(c.cost() for c in calls if not c.attributed)

    return Reconciliation(
        naive=naive,
        ledger=ledger,
        invoice=invoice_total,
        by_cause=by_cause,
        residual=residual,
        calls=len(calls),
        logical_requests=len({c.request_id for c in calls}),
        unattributed_spend=unattributed,
        pinned_rate_error=_pinned_rate_error(calls),
    )


def by_label(calls, label: str) -> dict:
    """Spend grouped by one attribution label, unattributed kept as its own key.

    Dropping unattributed rows from a chargeback report makes the remaining
    percentages add to 100 and makes the report wrong. It stays in, named.
    """
    if label not in {"team", "feature", "customer", "environment", "model"}:
        raise ValueError(f"not an attribution label: {label!r}")
    out: dict = defaultdict(float)
    for c in calls:
        key = getattr(c, label) or "(unattributed)"
        out[key] += c.cost()
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def waste(calls) -> dict:
    """Spend that bought nothing a user ever saw.

    Not the same as spend that was a mistake. A retry after a provider timeout
    is correct behaviour and still costs money; an aborted stream usually means
    the product was too slow. Both belong in this number, and neither is a
    defect on its own.
    """
    wasted = [c for c in calls
              if c.outcome in {RETRIED, ABORTED, FILTERED}
              or (c.attempt > 1 and c.outcome == OK)]
    total = sum(c.cost() for c in calls)
    amount = sum(c.cost() for c in wasted)
    return {
        "amount": amount,
        "share_pct": (amount / total * 100.0) if total > 0 else 0.0,
        "calls": len(wasted),
    }


def filter_calls(calls, *, team: str | None = None,
                 environment: str | None = None, model: str | None = None) -> list:
    out = list(calls)
    if team:
        out = [c for c in out if c.team == team]
    if environment:
        out = [c for c in out if c.environment == environment]
    if model:
        out = [c for c in out if c.model == model]
    return out


__all__ = ["CAUSES", "HUMAN", "Call", "Reconciliation", "by_label",
           "filter_calls", "reconcile", "waste"]
