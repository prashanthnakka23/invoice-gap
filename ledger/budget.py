"""Per-team budgets, and an argument about what a budget is for.

The obvious design is a hard cap: when a team crosses its monthly budget, refuse
their calls. I have not built that as the default, for the same reason a data
quality checker should not halt a pipeline over a distribution shift.

A hard cap turns a finance problem into an outage. It fires on the 28th, during
business hours, on whichever team's traffic grew legitimately, and the person
paged cannot fix it because the fix is a budget approval. What happens next is
that someone sets every budget to infinity, and then nobody is tracking spend at
all.

So the default decision is WARN, and DENY is opt-in per team. The teams that
should opt in are the ones where an overrun means a runaway loop rather than
real growth: batch jobs, evals, anything with a retry loop and no human waiting.

The number this module actually cares about is not overspend. It is
**unattributed** spend. A team that is 10% over budget is a conversation. Spend
with no owner at all cannot be forecast, charged back or reduced, because nobody
knows what it bought. That is tracked separately and has its own threshold.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

ALLOW, WARN, DENY = "allow", "warn", "deny"

# Share of the period elapsed before a projection means anything. Projecting a
# month from two days of traffic produces a confident number built on a weekend.
MIN_ELAPSED_FRACTION = 0.20


@dataclass
class Budget:
    team: str
    monthly_usd: float
    enforce: bool = False        # opt-in hard stop
    warn_at_pct: float = 80.0


@dataclass
class Verdict:
    team: str
    spent: float
    budget: float
    used_pct: float
    projected: float | None
    decision: str
    reason: str


def load_budgets(path: str | Path) -> dict:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    out = {}
    for entry in raw.get("teams", []):
        missing = {"team", "monthly_usd"} - set(entry)
        if missing:
            raise ValueError(f"{path}: budget entry missing {sorted(missing)}: {entry}")
        if float(entry["monthly_usd"]) <= 0:
            raise ValueError(
                f"{path}: team {entry['team']!r} has a non-positive budget. A zero "
                f"budget with enforce on is an outage scheduled for the first call.")
        out[entry["team"]] = Budget(
            team=entry["team"],
            monthly_usd=float(entry["monthly_usd"]),
            enforce=bool(entry.get("enforce", False)),
            warn_at_pct=float(entry.get("warn_at_pct", 80.0)),
        )
    if not out:
        raise ValueError(f"{path}: no teams defined")
    return out


def evaluate(spend_by_team: dict, budgets: dict,
             elapsed_fraction: float = 1.0) -> list:
    """One verdict per team that has either spend or a budget.

    A team with a budget and no spend still gets a row. Silence there usually
    means their instrumentation broke, not that they stopped working, and a
    report that omits them makes that invisible.
    """
    verdicts = []
    for team in sorted(set(spend_by_team) | set(budgets)):
        spent = spend_by_team.get(team, 0.0)

        if team not in budgets:
            verdicts.append(Verdict(
                team=team, spent=spent, budget=0.0, used_pct=0.0, projected=None,
                decision=WARN,
                reason="spending with no budget defined; it cannot be governed "
                       "until somebody owns a number"))
            continue

        b = budgets[team]
        used = spent / b.monthly_usd * 100.0
        projected = (spent / elapsed_fraction
                     if elapsed_fraction >= MIN_ELAPSED_FRACTION else None)

        if used >= 100.0:
            decision = DENY if b.enforce else WARN
            reason = (f"over budget at {used:.0f}%"
                      + ("; enforcement is on for this team"
                         if b.enforce
                         else "; enforcement is off, so this is a conversation, "
                              "not an outage"))
        elif projected is not None and projected > b.monthly_usd:
            decision = WARN
            reason = (f"on track for ${projected:,.0f} against a "
                      f"${b.monthly_usd:,.0f} budget")
        elif used >= b.warn_at_pct:
            decision = WARN
            reason = f"at {used:.0f}% of budget"
        else:
            decision = ALLOW
            reason = f"at {used:.0f}% of budget"

        verdicts.append(Verdict(team=team, spent=spent, budget=b.monthly_usd,
                                used_pct=used, projected=projected,
                                decision=decision, reason=reason))
    return verdicts
