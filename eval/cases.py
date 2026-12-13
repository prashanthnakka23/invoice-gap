#!/usr/bin/env python3
"""Does the reconciliation actually explain the bill?

Four numbers, checked against a month whose true answer was constructed:

    ties out            the four causes sum to the naive-vs-ledger gap, exactly
    cause accuracy      each cause matches the known amount it was built from
    explained share     how much of the invoice the ledger accounts for
    attribution error   how close per-team spend is to the known per-team truth

The third one is the honest one. It is not 100% and it is not supposed to be:
part of the invoice comes from calls that never reached the ledger. A
reconciler that reports 100% has either been given a perfect world or is
absorbing what it cannot explain into whichever bucket makes the total tie out.

    python eval/cases.py            run and print
    python eval/cases.py --check    compare against eval/baseline.json
    python eval/cases.py --write    relock the baseline
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ledger"))
sys.path.insert(0, str(ROOT / "eval"))

from budget import evaluate, load_budgets
from reconcile import by_label, reconcile, waste
from simulate import generate

LOCK = Path(__file__).resolve().parent / "baseline.json"

# Per-team ground truth is rebuilt from the same calls, so it is a check that
# attribution survives the pipeline, not that the simulator agrees with itself.
BLIND_SPOTS = [
    ("calls that never reach the ledger",
     "an uninstrumented service, a console session, a batch job run by hand. "
     "Reported as residual. Nothing can recover them after the fact, and "
     "spreading them across the known causes to make the total tie out would "
     "be the single most dishonest thing this tool could do."),
    ("a price book that is out of date",
     "if a rate changed and nobody updated PRICE_BOOK, the ledger is wrong by "
     "that much and the error lands in the residual, indistinguishable from "
     "dark spend. The residual tells you something is wrong, not which."),
    ("provider-side rounding and minimum billing units",
     "not modelled. On a large bill this is noise; on a small one it is not, "
     "and this repository does not pretend to know the rules."),
    ("whether a retry was anybody's fault",
     "a retry after a genuine provider timeout is correct behaviour that costs "
     "money. The tool reports the cost and declines to assign blame, because "
     "the log cannot tell the two apart."),
    ("spend that arrived without a label",
     "attribution has to be captured at call time. No amount of later analysis "
     "recovers which team owned an unlabelled call; it can only be counted and "
     "named, which is what the unattributed share is for."),
]


def run() -> dict:
    calls, invoice, gt = generate()
    r = reconcile(calls, invoice)

    cause_checks = []
    for cause, truth_key in (("retries", "retries"),
                             ("aborted_streams", "aborted_streams"),
                             ("filtered", "filtered")):
        got, want = r.by_cause[cause], gt[truth_key]
        err = abs(got - want)
        cause_checks.append({
            "cause": cause, "reported": round(got, 2), "truth": round(want, 2),
            "abs_error": round(err, 4),
            "ok": err < 0.01,
        })

    # Retries in the gap are the failed attempts only, which is a subset of the
    # ground-truth "retries" figure (that one includes the successful attempt).
    # Check the subset relation explicitly rather than quietly comparing
    # different things.
    retry_row = next(c for c in cause_checks if c["cause"] == "retries")
    retry_row["ok"] = retry_row["reported"] <= retry_row["truth"] + 0.01
    retry_row["note"] = "failed attempts only; truth includes the successful retry"

    team_truth: dict = {}
    for c in calls:
        team_truth[c.team or "(unattributed)"] = \
            team_truth.get(c.team or "(unattributed)", 0.0) + c.cost()
    team_got = by_label(calls, "team")
    attribution_error = max(
        (abs(team_got.get(k, 0.0) - v) for k, v in team_truth.items()), default=0.0)

    budgets = load_budgets(ROOT / "examples" / "budgets.json")
    verdicts = evaluate({k: v for k, v in team_got.items() if k != "(unattributed)"},
                        budgets, elapsed_fraction=1.0)
    w = waste(calls)

    return {
        "ties_out": r.ties_out,
        "gap": round(r.gap, 4),
        "explained_gap": round(r.explained_gap, 4),
        "tie_error": round(abs(r.gap - r.explained_gap), 6),
        "naive_usd": round(r.naive, 2),
        "ledger_usd": round(r.ledger, 2),
        "invoice_usd": round(r.invoice, 2),
        "naive_error_pct": round(r.naive_error_pct, 2),
        "explained_pct": round(r.explained_pct, 2),
        "residual_usd": round(r.residual, 2),
        "dark_spend_usd": round(gt["dark_spend"], 2),
        "residual_matches_dark_spend": abs(r.residual - gt["dark_spend"]) < 0.01,
        "waste_share_pct": round(w["share_pct"], 2),
        "unattributed_pct": round(r.unattributed_pct, 2),
        "max_attribution_error_usd": round(attribution_error, 6),
        "cause_checks": cause_checks,
        "calls": r.calls,
        "logical_requests": r.logical_requests,
        "by_cause": {k: round(v, 2) for k, v in r.by_cause.items()},
        "pinned_rate_error_usd": round(r.pinned_rate_error, 2),
        "by_team": {k: round(v, 2) for k, v in team_got.items()},
        "verdicts": [{"team": v.team, "decision": v.decision,
                      "used_pct": round(v.used_pct, 1)} for v in verdicts],
    }


def summarise(r: dict) -> str:
    o = ["", "  INVOICE-GAP EVAL", ""]
    o.append(f"  {r['calls']:,} billed calls over {r['logical_requests']:,} "
             f"logical requests")
    o.append("")
    o.append(f"  dashboard says      ${r['naive_usd']:,.2f}")
    o.append(f"  ledger says         ${r['ledger_usd']:,.2f}")
    o.append(f"  invoice says        ${r['invoice_usd']:,.2f}")
    o.append("")
    o.append(f"  dashboard error     {r['naive_error_pct']:+.2f}%   "
             f"<- looks fine, and is an accident")
    o.append(f"  invoice explained   {r['explained_pct']:.1f}%   "
             f"residual ${r['residual_usd']:,.2f}")
    o.append(f"  decomposition ties  {r['ties_out']} "
             f"(error ${r['tie_error']:.6f})")
    o.append("")
    o.append("  what the dashboard got wrong, gross:")
    for k, v in r["by_cause"].items():
        o.append(f"    {k:<20} {v:>+10,.2f}")
    o.append(f"    {'(pinned rate)':<20} {r['pinned_rate_error_usd']:>+10,.2f}"
             f"   separate: a dashboard with a hardcoded rate is wrong by this "
             f"much again")
    o.append("")
    o.append("  cause accuracy against known truth:")
    for c in r["cause_checks"]:
        mark = "ok  " if c["ok"] else "FAIL"
        note = f"   {c['note']}" if c.get("note") else ""
        o.append(f"    {mark}  {c['cause']:<18} reported {c['reported']:>9,.2f}  "
                 f"truth {c['truth']:>9,.2f}{note}")
    o.append("")
    o.append(f"  waste               {r['waste_share_pct']:.1f}% of spend bought "
             f"nothing a user saw")
    o.append(f"  unattributed        {r['unattributed_pct']:.1f}% of spend has "
             f"no owner")
    o.append(f"  attribution error   ${r['max_attribution_error_usd']:.6f} worst team")
    o.append("")
    o.append("  budget verdicts:")
    for v in r["verdicts"]:
        o.append(f"    {v['decision']:<6} {v['team']:<12} {v['used_pct']:>6.1f}% of budget")
    o.append("")
    o.append("  blind spots")
    o.append("")
    for name, why in BLIND_SPOTS:
        o.append(f"    {name}")
        for line in _wrap(why, 68):
            o.append(f"        {line}")
    o.append("")
    return "\n".join(o)


def _wrap(text: str, width: int) -> list:
    words, line, out = text.split(), "", []
    for w in words:
        if len(line) + len(w) + 1 > width:
            out.append(line)
            line = w
        else:
            line = f"{line} {w}".strip()
    if line:
        out.append(line)
    return out


LOCKED = ["ties_out", "tie_error", "naive_usd", "ledger_usd", "invoice_usd",
          "naive_error_pct", "explained_pct", "residual_usd",
          "residual_matches_dark_spend", "waste_share_pct", "unattributed_pct",
          "max_attribution_error_usd", "calls", "logical_requests"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    r = run()
    print(json.dumps(r, indent=2) if args.json else summarise(r))

    if args.write:
        LOCK.write_text(json.dumps({k: r[k] for k in LOCKED}, indent=2) + "\n",
                        encoding="utf-8")
        print(f"  locked {LOCK}")
        return 0

    if args.check:
        # Hard invariants first. These are not thresholds anyone should be
        # allowed to relax by relocking the baseline.
        if not r["ties_out"]:
            print(f"  FAIL decomposition does not tie out: "
                  f"gap {r['gap']} vs explained {r['explained_gap']}",
                  file=sys.stderr)
            return 1
        if not r["residual_matches_dark_spend"]:
            print("  FAIL residual does not equal the spend the ledger cannot "
                  "see; something is being absorbed", file=sys.stderr)
            return 1
        bad_causes = [c["cause"] for c in r["cause_checks"] if not c["ok"]]
        if bad_causes:
            print(f"  FAIL cause accuracy: {bad_causes}", file=sys.stderr)
            return 1
        if r["max_attribution_error_usd"] > 0.01:
            print(f"  FAIL attribution error "
                  f"${r['max_attribution_error_usd']}", file=sys.stderr)
            return 1

        if not LOCK.exists():
            print("no locked baseline; run --write first", file=sys.stderr)
            return 1
        locked = json.loads(LOCK.read_text(encoding="utf-8"))
        drift = [f"{k}: {locked[k]} -> {r[k]}" for k in LOCKED if locked[k] != r[k]]
        if drift:
            print("  REGRESSION against eval/baseline.json", file=sys.stderr)
            for d in drift:
                print(f"    {d}", file=sys.stderr)
            return 1
        print("  invariants hold, no drift against eval/baseline.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
