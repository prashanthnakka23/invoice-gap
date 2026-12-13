# invoice-gap

**A token count is not a bill.**

Your cost dashboard multiplies tokens by a number from a pricing page. The
provider bills you for retried attempts, for streams the user walked away from,
for cache writes at a premium and cache reads at a discount, and for the
embedding job that re-ingested the whole corpus on Tuesday. Those are not the
same arithmetic, and the difference does not show up until finance asks why the
invoice is bigger than the dashboard.

This reconciles the two, decomposes the difference into causes you can act on,
and refuses to make the numbers tie out when they don't.

```bash
make report
```

No API key, no services, no install. Standard library only. Python 3.10+.

Built by [Prashanth Nakka](https://www.linkedin.com/in/prashanthnakka) — six
years running production data platforms and infrastructure.

## The result that made this worth building

Run against a synthetic month with known ground truth:

```
dashboard says      $3,524.16
ledger says         $3,254.58
invoice says        $3,415.09

dashboard error     +3.19%
```

Three percent off. On any review slide that is a rounding error and the meeting
moves on.

Here is what those three percent are made of:

| | |
|---|---|
| cache mispricing | **−$489.65** |
| retries | +$125.09 |
| abandoned streams | +$71.21 |
| filtered responses | +$23.78 |
| *(pinned rate, counted separately)* | *−$268.94* |

The dashboard is wrong by about **$710 gross on a $3,415 bill** — a fifth of
total spend — and lands within three percent because the errors point in
opposite directions and cancel.

That is not stable. It holds only while the cache hit rate and the retry rate
stay where they are. The week caching improves, the same unchanged dashboard
becomes badly wrong, and nobody will think to look at it, because it was
accurate last month.

There is an alert for exactly this in `observability/spend.rules.yml`, called
`DashboardRightByAccident`. It fires when net error is small and gross error is
large. It is the rule I would most want in a real deployment and the one I have
never seen anybody write.

## The four causes, and why there are exactly four

| Cause | What the dashboard does |
|---|---|
| `retries` | counts the attempt that succeeded, ignores the two that billed and returned nothing |
| `aborted_streams` | counts nothing — the client disconnected, so it never received the usage payload |
| `filtered` | counts nothing — the response was refused, but the input was still billed |
| `cache_mispricing` | prices cached reads and cache writes at the plain input rate, wrong in both directions |

These four sum to the gap between the dashboard number and the ledger number
**exactly, to the cent**, and CI fails if they ever don't:

```
these four sum to the gap exactly: -269.58 vs -269.58
```

That invariant is the whole design. A decomposition whose parts don't add up to
the whole is a list of plausible-sounding contributors, which is what most cost
attribution actually is. If a fifth cause exists, the tie-out breaks and the
build goes red — which is a far better outcome than a report that looks
complete and isn't.

## What it refuses to do

The ledger explains **95.3%** of that invoice. The remaining $160.51 has no
ledger rows behind it: an uninstrumented service, a console session, a batch job
someone ran by hand.

It would be trivial to spread that residual across the four causes and report
100%. The eval asserts that it doesn't — `residual_matches_dark_spend` is a hard
invariant in CI, not a tunable threshold. A reconciler that always balances has
stopped being a reconciler.

Same principle in three other places:

- **An unknown model raises** instead of pricing at zero. A new model that
  silently costs nothing is the easiest way to lose a five-figure line item.
  Defaulting to the most expensive rate is no better — it invents spend. CI
  tests the refusal.
- **Unattributed spend is a named row**, not dropped. Dropping it makes the
  remaining percentages add to 100 and makes the report wrong.
- **A zero budget with enforcement on is rejected at load time.** That is an
  outage scheduled for the first call of the month.

## Budgets warn by default

A hard cap turns a finance problem into an outage. It fires on the 28th, during
business hours, on whichever team's traffic grew for good reasons, and the
person paged cannot fix it because the fix is a budget approval. What happens
next is that every budget gets set to infinity and nobody tracks spend at all.

So `enforce` defaults to false. Teams opt in where an overrun means a runaway
loop rather than real growth — eval harnesses, batch jobs, anything with retries
and no human waiting on the answer.

```
ALLOW  growth            $204.26 / $300.00    at 68% of budget
DENY   platform          $346.84 / $250.00    over budget at 139%; enforcement is on
WARN   search          $2,065.97 / $2,400.00  at 86% of budget
ALLOW  support           $340.80 / $500.00    at 68% of budget
```

Exit 1 only on an enforced breach. A large unexplained residual does **not**
fail the job — it is more important than a budget overrun, but failing a
scheduled job over it just means the job gets disabled. It goes to Prometheus
instead, where the people who own the instrumentation will see it.

## The two numbers worth acting on

```
waste           11.0%  $358.43 across 13,641 calls bought nothing a user saw
unattributed     9.1%  $296.72 has no owner, so it cannot be forecast or charged back
```

Neither is "you spent too much." **Waste** is spend that produced no output any
user saw — retries, abandonments, refusals. It is not automatically a defect: a
retry after a genuine provider timeout is correct behaviour that costs money.
The tool reports the cost and declines to assign blame, because the log cannot
tell a necessary retry from a bug.

**Unattributed** is the one that decides whether any of this is usable.
Attribution is captured at call time and cannot be reconstructed afterwards. A
team 10% over budget is a conversation; spend with no owner is invisible.

## Alert ordering is the argument

The first three alerts in `observability/spend.rules.yml` are not about spending
too much money:

```yaml
- alert: SpendNotFullyExplained
  expr: invoice_gap_explained_ratio < 0.90
```

> Do not start a chargeback conversation while this is firing.

Then `SpendAttributionDegrading`, then `SpendReportStale` — because a stale
textfile shows last month's number as if it were current, and a reconciliation
that stopped running looks exactly like a bill that stopped growing.

Only after those does `TeamOverEnforcedBudget` appear, as a ticket. The one page
in the file is `WasteShareSpiking`, because a retry storm against a failing
upstream really is an incident: it burns a month of budget in an afternoon and
the monthly view won't show it until the money is gone.

## Blind spots

Printed on every eval run, so they're a property of the repository rather than
something you discover in production:

| Not caught | Why |
|---|---|
| calls that never reach the ledger | nothing recovers them after the fact; reported as residual |
| a stale price book | the error lands in the residual, indistinguishable from dark spend |
| provider rounding and minimum billing units | not modelled; this doesn't pretend to know the rules |
| whether a retry was anybody's fault | the log can't tell a provider timeout from a bug |
| spend that arrived without a label | attribution is call-time only |

## Running it

```bash
make data      # synthetic month, 125,576 billed calls, known ground truth
make report    # reconcile and print
make eval      # check the reconciliation against that ground truth
make ci        # everything the workflow runs
```

```bash
python ledger/cli.py --calls data/calls-2026-11.jsonl \
                     --invoice data/invoice-2026-11.json \
                     --budgets examples/budgets.json \
                     --by feature --metrics /var/lib/node_exporter/textfile_collector/spend.prom
```

`--by` groups by team, feature, customer, environment or model. Per-customer is
the one that turns an infrastructure bill into a gross-margin number.

## About the numbers

The month is synthetic and seeded, so CI gets the same figures every run. The
rates in `ledger/pricing.py` are shaped like real public pricing but are not any
provider's current rates, and nothing here should be used to predict a bill.

The percentages are what the repository is actually about, and they hold at any
volume. The absolute dollars are there so the reader doesn't assume a problem
this size stops mattering at scale.

## Related

- [release-gate](https://github.com/prashanthnakka23/release-gate) — decides whether a model version ships
- [contract-drift](https://github.com/prashanthnakka23/contract-drift) — a green Airflow task is not correct data
- [what-changed](https://github.com/prashanthnakka23/what-changed) — root-cause analysis that ranks what changed, not what looks similar
- [fde-preflight](https://github.com/prashanthnakka23/fde-preflight) — find out what breaks in a customer environment before you promise a date
- [rag-platform](https://github.com/prashanthnakka23/rag-platform) — a 200 tells you nothing about whether retrieval worked
- [gpu-truth](https://github.com/prashanthnakka23/gpu-truth) — GPU metrics that report healthy while the hardware sits idle

Same argument throughout: the number everyone watches cannot tell working from
broken. Build the one that can.

## License

MIT
