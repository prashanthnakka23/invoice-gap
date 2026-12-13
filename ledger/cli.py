#!/usr/bin/env python3
"""Reconcile a month and say who spent what.

    python ledger/cli.py --calls data/calls-2026-11.jsonl \
                         --invoice data/invoice-2026-11.json \
                         --budgets examples/budgets.json

Exit codes, which matter because this is meant to run unattended:

    0  reconciled; no enforced budget breached
    1  a team with enforcement on is over budget
    2  could not run

Note what is NOT an exit 1: a large unexplained residual. That means your
instrumentation has a hole, which is important and is reported loudly, but
failing a scheduled job over it just means the job gets disabled. It goes to
Prometheus, where `invoice_gap_explained_ratio` can be alerted on by whoever
owns the instrumentation.

    --metrics PATH   Prometheus textfile for the node exporter
    --by LABEL       group spend by team, feature, customer, environment, model
    --json           machine-readable
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from budget import ALLOW, DENY, WARN, evaluate, load_budgets
from pricing import UnknownModel
from reconcile import HUMAN, by_label, reconcile, waste
from record import load_jsonl

BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"
RED, YEL, GRN = "\033[31m", "\033[33m", "\033[32m"


def money(x: float) -> str:
    return f"${x:,.2f}"


def render(r, calls, verdicts, group_label: str, color: bool) -> str:
    def p(s, c):
        return f"{c}{s}{RESET}" if color else s

    w = waste(calls)
    out = ["",
           p("  INVOICE GAP", BOLD),
           p(f"  {r.calls:,} billed calls · {r.logical_requests:,} logical "
             f"requests", DIM),
           ""]

    out.append(f"  dashboard would say   {money(r.naive):>12}")
    out.append(f"  ledger says           {money(r.ledger):>12}")
    if r.invoice is not None:
        out.append(f"  invoice says          {money(r.invoice):>12}")
    out.append("")

    if r.invoice is not None:
        err = r.naive_error_pct
        tone = GRN if abs(err) < 5 else (YEL if abs(err) < 15 else RED)
        out.append(p(f"  dashboard is {err:+.1f}% off the invoice", tone))
        out.append(p(f"  this reconciliation explains {r.explained_pct:.1f}% of it; "
                     f"{money(abs(r.residual))} is unexplained", DIM))
        out.append("")

    out.append(p("  where the dashboard goes wrong", BOLD))
    out.append("")
    for cause, amount in sorted(r.by_cause.items(), key=lambda kv: -abs(kv[1])):
        if abs(amount) < 0.005:
            continue
        direction = "under" if amount > 0 else "over"
        out.append(f"    {cause:<20} {amount:>+10,.2f}   "
                   f"{p('dashboard ' + direction + 'counts', DIM)}")
        out.append(f"    {'':<20} {'':>10}   {p(HUMAN[cause], DIM)}")
    out.append("")
    pinned_note = p("a dashboard with one hardcoded rate per model is wrong by "
                    "this much again", DIM)
    out.append(f"    {'(pinned rate)':<20} {r.pinned_rate_error:>+10,.2f}   "
               f"{p('not counted above', DIM)}")
    out.append(f"    {'':<20} {'':>10}   {pinned_note}")
    out.append("")
    out.append(f"  these four sum to the gap exactly: "
               f"{r.explained_gap:+,.2f} vs {r.gap:+,.2f}")
    out.append("")

    out.append(p(f"  spend by {group_label}", BOLD))
    out.append("")
    grouped = by_label(calls, group_label)
    total = sum(grouped.values()) or 1.0
    for key, amount in list(grouped.items())[:12]:
        share = amount / total * 100
        bar = "#" * max(1, round(share / 3))
        label = p(key, DIM) if key == "(unattributed)" else key
        out.append(f"    {label:<28} {money(amount):>11}  {share:>5.1f}%  {bar}")
    out.append("")

    out.append(p("  the two numbers worth acting on", BOLD))
    out.append("")
    out.append(f"    waste          {w['share_pct']:>5.1f}%  {money(w['amount'])} "
               f"across {w['calls']:,} calls bought nothing a user saw")
    out.append(f"    unattributed   {r.unattributed_pct:>5.1f}%  "
               f"{money(r.unattributed_spend)} has no owner, so it cannot be "
               f"forecast or charged back")
    out.append("")

    if verdicts:
        out.append(p("  budgets", BOLD))
        out.append("")
        for v in verdicts:
            tone = {ALLOW: GRN, WARN: YEL, DENY: RED}[v.decision]
            tag = p(f"{v.decision.upper():<6}", tone)
            out.append(f"    {tag} {v.team:<14} "
                       f"{money(v.spent):>10} / {money(v.budget):<10} "
                       f"{p(v.reason, DIM)}")
        out.append("")

    denied = [v for v in verdicts if v.decision == DENY]
    if denied:
        out.append(p(f"  FAIL  {len(denied)} team(s) over an enforced budget", RED + BOLD))
    else:
        warns = [v for v in verdicts if v.decision == WARN]
        out.append(p(f"  PASS  {len(warns)} warning(s), no enforced breach",
                     YEL + BOLD if warns else GRN + BOLD))
    out.append("")
    return "\n".join(out)


def write_metrics(path: str, r, calls, verdicts) -> None:
    """Prometheus textfile.

    `invoice_gap_explained_ratio` is the one to alert on. It falling means a
    service stopped writing ledger rows, and that shows up as a drop here weeks
    before it shows up as a surprise on an invoice.
    """
    w = waste(calls)
    lines = [
        "# HELP invoice_gap_spend_usd Spend for the period, by source of truth.",
        "# TYPE invoice_gap_spend_usd gauge",
        f'invoice_gap_spend_usd{{source="naive"}} {r.naive:.4f}',
        f'invoice_gap_spend_usd{{source="ledger"}} {r.ledger:.4f}',
    ]
    if r.invoice is not None:
        lines.append(f'invoice_gap_spend_usd{{source="invoice"}} {r.invoice:.4f}')
        lines += [
            "# HELP invoice_gap_explained_ratio Share of the invoice the ledger",
            "# accounts for. Below 1 means spend with no ledger rows behind it.",
            "# TYPE invoice_gap_explained_ratio gauge",
            f"invoice_gap_explained_ratio {r.ledger / r.invoice if r.invoice else 0:.6f}",
        ]
    lines += [
        "# HELP invoice_gap_cause_usd The naive-vs-ledger gap, by cause.",
        "# TYPE invoice_gap_cause_usd gauge",
    ]
    for cause, amount in r.by_cause.items():
        lines.append(f'invoice_gap_cause_usd{{cause="{cause}"}} {amount:.4f}')
    lines += [
        "# HELP invoice_gap_waste_ratio Share of spend that bought nothing a user saw.",
        "# TYPE invoice_gap_waste_ratio gauge",
        f"invoice_gap_waste_ratio {w['share_pct'] / 100:.6f}",
        "# HELP invoice_gap_unattributed_ratio Share of spend with no owning team.",
        "# TYPE invoice_gap_unattributed_ratio gauge",
        f"invoice_gap_unattributed_ratio {r.unattributed_pct / 100:.6f}",
        "# HELP invoice_gap_team_spend_usd Spend by team.",
        "# TYPE invoice_gap_team_spend_usd gauge",
    ]
    for v in verdicts:
        team = v.team.replace('"', "")
        lines.append(f'invoice_gap_team_spend_usd{{team="{team}"}} {v.spent:.4f}')
        if v.budget:
            lines.append(f'invoice_gap_team_budget_usd{{team="{team}"}} {v.budget:.4f}')
    lines += [
        "# HELP invoice_gap_last_run_timestamp_seconds When this file was written.",
        "# Alert on its age: a stale textfile reports last month's spend forever.",
        "# TYPE invoice_gap_last_run_timestamp_seconds gauge",
        f"invoice_gap_last_run_timestamp_seconds {time.time():.0f}",
    ]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--calls", required=True, help="ledger JSONL")
    ap.add_argument("--invoice", help="provider invoice JSON with total_usd")
    ap.add_argument("--budgets", help="budgets JSON")
    ap.add_argument("--by", default="team",
                    choices=["team", "feature", "customer", "environment", "model"])
    ap.add_argument("--metrics")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args()

    try:
        calls = load_jsonl(args.calls)
    except (OSError, ValueError) as exc:
        print(f"ledger error: {exc}", file=sys.stderr)
        return 2
    if not calls:
        print(f"{args.calls}: no rows. An empty ledger is not a zero bill.",
              file=sys.stderr)
        return 2

    invoice_total = None
    if args.invoice:
        try:
            doc = json.loads(Path(args.invoice).read_text(encoding="utf-8"))
            invoice_total = float(doc["total_usd"])
        except (OSError, ValueError, KeyError) as exc:
            print(f"invoice error: {exc}", file=sys.stderr)
            return 2

    try:
        r = reconcile(calls, invoice_total)
    except UnknownModel as exc:
        print(f"pricing error: {exc}", file=sys.stderr)
        return 2

    verdicts = []
    if args.budgets:
        try:
            budgets = load_budgets(args.budgets)
        except (OSError, ValueError) as exc:
            print(f"budget error: {exc}", file=sys.stderr)
            return 2
        spend = {k: v for k, v in by_label(calls, "team").items()
                 if k != "(unattributed)"}
        verdicts = evaluate(spend, budgets)

    if args.json:
        print(json.dumps({
            "naive_usd": round(r.naive, 2),
            "ledger_usd": round(r.ledger, 2),
            "invoice_usd": round(r.invoice, 2) if r.invoice else None,
            "gap": round(r.gap, 2),
            "ties_out": r.ties_out,
            "by_cause": {k: round(v, 2) for k, v in r.by_cause.items()},
            "pinned_rate_error_usd": round(r.pinned_rate_error, 2),
            "explained_pct": round(r.explained_pct, 2),
            "residual_usd": round(r.residual, 2),
            "waste": waste(calls),
            "unattributed_pct": round(r.unattributed_pct, 2),
            f"by_{args.by}": {k: round(v, 2)
                              for k, v in by_label(calls, args.by).items()},
            "verdicts": [v.__dict__ for v in verdicts],
        }, indent=2))
    else:
        color = not args.no_color and sys.stdout.isatty()
        print(render(r, calls, verdicts, args.by, color))

    if args.metrics:
        write_metrics(args.metrics, r, calls, verdicts)

    return 1 if any(v.decision == DENY for v in verdicts) else 0


if __name__ == "__main__":
    raise SystemExit(main())
