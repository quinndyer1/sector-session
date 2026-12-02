# Backtest and holdout reports

Run the backtest on a point-in-time market dataset and choose a fresh output directory. Specify a holdout start date before reviewing strategy performance. The development period includes sessions before that date. The holdout starts on the first session on or after that date and must contain at least one session. Replay carries closing cash forward across session boundaries. A fixed chronological split evaluates one unchanged rule set. Reselecting cutoffs after observing the holdout uses up its independence.

The Python entry point accepts a path to the data directory, a new output path, initial USD equity, the execution configuration, and an optional date.

```python
from datetime import date
from pathlib import Path
from sector_session.engine import Config
from sector_session.research import run

result = run(Path("example"), Path("reports/first"), 100_000, Config(),
             holdout=date(2024, 11, 27))
print(result["segments"]["holdout"])
```

## Interpreting the files

| Output | Contents |
|---|---|
| `summary.json` | Execution parameters, net account return and dollar P&L, wins and trade counts, costs, drawdown, and per-setup results for the entire run and each date segment. |
| `trades.jsonl` | One round trip per line, including setup, size, signal and fill times, exit reason, modeled slippage, entry notional, explicit round-trip fees, net P&L, and net R multiple. |
| `audit.jsonl` | Engine decisions across every session, including pre-open sector checks, intraday activation, orders, cancellations, fills, halts, and scheduled closes. |
| `equity.jsonl` | Cash, position count, and marked equity at each completed five-minute bar. |
| `sessions.jsonl` | Each session's starting and ending equity, net P&L, trade count, eligible sectors at activation, and SPY benchmark. Includes sessions with zero trades. |
| `holdout_double_cost/` | Second replay of exactly the held-out batches with doubled per-share fees and doubled slippage. Holds starting cash, dates, and strategy rules fixed. Counts, fills, and sizes may change when costs change. The metrics are in the top-level summary. Pass `stress=False` to skip this second run. |

Segment return equals ending equity divided by starting equity minus one. Net P&L must reconcile to the equity change for every session. Slippage measures the dollar difference between modeled executions and their pre-slippage reference prices. Gross price P&L minus that slippage and round-trip fees equals each trade's net P&L. Per-setup contribution divides its net dollar P&L by segment starting equity. Net return on entry notional divides its net dollar P&L by the sum spent opening trades of that setup, so frequent turnover changes this denominator. R divides net trade P&L by the initial dollar risk including estimated execution costs.

Drawdown uses the largest percentage drop from an earlier peak in account equity sampled at the opening balance and each bar close. Moves that reverse within the bar can exceed the reported drawdown. The benchmark compounds each session's SPY return from the first bar's open to the last bar's close, assumes full exposure during regular hours, and excludes overnight returns and transaction costs. The strategy can hold cash and flatten before the close, so the benchmark has a different exposure profile.

Runs publish the report directory after all sessions, cost scenarios, and reconciliation checks complete. A failed run leaves no published partial output. Concurrent runs targeting the same output name are rejected. A process killed by the operating system may leave a hidden lock or staging directory adjacent to the intended output. Verify that the writer has stopped before removing those leftovers.
