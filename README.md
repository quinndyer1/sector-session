# Sector Session

A Python trading engine for US stocks that lead their sectors. It narrows eleven sectors to a fixed list at 10:15 a.m. New York time, waits for a stock to confirm a setup, sizes a long position from its stop distance, and closes exposure before the session ends. Historical replay and forward paper trading use the same decision engine. An optional supervisor can send fresh orders to an Alpaca **paper** account.

## Run a complete example

From this repository with Python 3.11+ and the IANA time zone database installed (macOS/Linux; on Windows use `python -m pip install .`):

```sh
python -m sector_session.demo --out private/demo
python -m sector_session screen --data private/demo --date 2024-11-26
python -m sector_session backtest --data private/demo --out runs/demo --holdout 2024-11-29
python -m unittest discover -s tests
```

The fixture constructs two stock signals per session, favorable and adverse price paths, and a half day. It tests execution and accounting. Read `runs/demo/summary.json` for development and holdout results, or `trades.jsonl` for individual fills. Run directories must be new. Results on artificial prices have no predictive interpretation.

## How a trade qualifies

1. **Before the open.** Use the previous close for all eleven sector ETFs and SPY. A sector must rank in the top four by 20-session price return, have positive 20- and 5-session returns, and lead SPY by at least 1.0 and 0.5 percentage points respectively. Alphabetical ETF order breaks ties. In that sector, count common stocks and REITs priced at least $5, with market cap of at least $1 billion and 90-session average volume of at least 500,000 shares. Require at least 20 such securities and at least 60% with a nonnegative 20-session return and close at or above the 50-session average.
2. **At 10:15 ET.** Compare the synchronized five-minute ETF closes with yesterday’s close. Keep a prequalified sector if it is positive and beats SPY by at least 0.25 percentage points. Freeze the list. A day with zero qualifying sectors produces zero trades.
3. **Choose a leading stock.** Require prior close ≥ EMA8 > EMA21 > SMA50, and a 20-session return at least equal to the sector’s. At the trigger its day return must be positive and at least as high as both its sector and SPY. The stock must have an uninterrupted bar history since the open.
4. **Confirm the entry.** A green five-minute candle must close in the upper third of its range, above session VWAP approximated from bar typical prices, on at least 1.5× the median volume of the previous eight bars. If classified volume is supplied, at least 55% of current volume must be buyer-initiated. No future bars enter these tests.

| Setup in priority order | Additional trigger | Basis for the stop |
|---|---|---|
| Two tests with order flow | A sweep and reclaim, a buyer response above the first test high, a second sell-dominated test near that support, then a second buyer response above the retest high. Requires measured trade-side volume on all four bars. | Lowest low of both tests and trigger |
| Failed breakdown | Undercut the preceding five-bar low by at least one cent and close back above it. | Trigger low |
| Breakout | Last three bars fit within twice the prior eight-bar mean true range and their average volume is at most that of the preceding five. Close above the highs of the previous six bars. | Three-bar base low |
| Pullback | An impulse closes above the preceding three highs, then two successively lower closes on average volume no greater than the impulse. Trigger closes above the second pullback bar’s high. | Lowest low of both pullback bars and trigger |

The engine places the stop below that basis by the larger of $0.01 and 10% of the mean true range of the preceding eight bars. For simultaneous candidates it ranks the sum of the stock's 20-session and intraday leads over the sector (in percentage points), plus the trigger volume multiple capped at five. Ties go by ticker. [Exact definitions](sector_session/strategy.py)

The optional [volume profile and order-flow overlay](docs/CONTEXT.md) derives value areas from classified trades, locates setups relative to the prior session, and uses seller absorption at the lows on the measured-flow setup. A timestamped negative dealer-gamma estimate halves the planned risk. Gamma describes potential volatility here. The decision log identifies the confirmation data and the risk multiplier used.

## Position size and execution

Default planned trade risk is 0.25% of the smaller of starting and current session equity. The prior-close SPY trend scales that budget. Use full risk for close ≥ EMA8 ≥ EMA21 ≥ SMA50, one-quarter for close < EMA8 < EMA21 < SMA50, and half otherwise. These scale factors are design choices. Quantity is rounded down using the worst permitted entry, slipped stop, and fees on both sides. The price ceiling allows modeled buy slippage plus one quarter of the signal-close-to-stop distance. The engine checks the next opening price against the ceiling and stop. A target sits two initial price-risk units above the modeled fill.

| Default | Limit |
|---|---|
| Exposure | 20% of equity per stock, 60% gross, cash only |
| Concurrency | 3 open positions, 1 per sector |
| Frequency | 6 filled entries per session, 1 per stock |
| Liquidity and cost | Up to 1% of the completed signal bar’s share volume. 2 basis points of slippage and $0.005 per share on each side |
| Loss halt | At a 1% session equity decline, cancel new entries and flatten at the next modeled executable open. A gap can produce a larger loss. |
| Close | Stop issuing signals in the final 30 minutes. Flatten at the opening of the final five-minute bar, including half days. |

Stops take precedence when a single bar touches both stop and target. A gap below a held position’s stop fills at the worse opening price, with slippage. Five-minute bars cannot identify the actual sequence, queue position, or executable volume at each price. Missing SPY bars or bars for an open position interrupt replay. A missing stock bar disqualifies that stock's subsequent setups for the session. Risk and cost settings accept JSON overrides via `--config` on the research and local paper commands. [Engine defaults](sector_session/engine.py)

## Supply market data

Use completed regular-session bars and historical membership that was knowable at the time, including delisted names. Financial values use USD, volume uses shares, and returns in the data model are fractions. The sector field uses its ETF symbol. SPY and the eleven sector ETFs must be included in every snapshot. [ETF ticker mapping](https://www.ssga.com/us/en/intermediary/capabilities/equities/sector-investing/select-sector-etfs)

| File under the data directory | Columns and convention |
|---|---|
| `calendar.csv` | `date,close,replay`. Supply actual trading dates and local closing times. Mark 90 prior warmup sessions with 0 and the sessions to run with 1. |
| `membership.csv` | `date,symbol,kind,sector,cap`. Each update is a **complete** universe known by that close. Kinds are common, reit, etf. A subsequent session uses the latest earlier update. Update caps and memberships as often as the research requires. |
| `history.csv` | `date,symbol,close,volume`. Raw regular-session close and volume. The preparation step requires all 90 prior sessions for each included security. |
| `splits.csv` (optional) | `date,symbol,ratio`. New shares per old share effective on that date. Features convert to the session’s share units using only effective splits. Returns exclude dividends. |
| `bars/YYYY-MM-DD.csv` | `symbol,end,open,high,low,close,volume[,buy_volume]`. ISO timestamps with UTC offsets, stamped at interval **end**, ordered by time, at most one row per symbol and end. |

Run `python -m sector_session.data --data private/market` to build the prior-close snapshots. An ETF-only input can check prices and timing, but its stock breadth is zero. The authenticated [Alpaca market data adapter](docs/FEED.md) can download an intraday tape or supply a forward session. The demo shows all required file layouts.

## Run an Alpaca backtest on GitHub

The manual **Alpaca historical backtest** workflow downloads consolidated historical bars, compares the original rules with sector filtering disabled, and reruns both at doubled costs. It uses a dated large-cap sample. [Connect Alpaca Paper and run the workflow](docs/ALPACA_BACKTEST.md)

## Paper execution

Replay a saved day through the paper journal:

```sh
python -m sector_session stream --data private/demo --date 2024-11-26 |
  python -m sector_session paper --data private/demo --date 2024-11-26 --journal private/demo-26.sqlite
python -m sector_session events --journal private/demo-26.sqlite
```

For forward operation, start before the open on a prepared session date and substitute the current date for `YYYY-MM-DD`. Signals and decisions go to an append-only file. Keep one journal for each trading day.

```sh
DAY=YYYY-MM-DD
python -m sector_session.feed live --data private/market --date "$DAY" |
  python -m sector_session paper --data private/market --date "$DAY" \
    --journal "private/$DAY.sqlite" >> "private/$DAY-events.jsonl"
```

A journal commits each batch and its decisions together. Redelivering identical batches produces no duplicate decisions. Conflicting revisions, a changed engine or snapshot, and out-of-sequence input are rejected. An early input disconnection exits with status 2 and retains the committed state. Use `events` to inspect all durable decisions. Stdout delivery can be interrupted after a commit. Freshness checks may therefore skip an entry. With the optional [Alpaca broker supervisor](docs/BROKER.md), keep its independent clock and order supervision running even if the feed stops.

## Evidence and interpretation

The stock-selection sequence comes from Sean’s trend and sector work. The pullback and failed-break patterns draw on the two Mind Math Money courses. The two-test pattern adapts the supplied Chris interview’s location, failed selling, and buyer confirmation to US equities. Chris discusses index futures, dealer gamma, volume profiles, and price-level order flow; Sean also describes multi-day holds. This implementation uses a single long-stock, flat-overnight mandate. Our breadth cutoffs, intraday numerical definitions, ranking, and risk defaults are engineering choices. The videos supply no comparative test establishing an optimal combination. [Sean’s course](https://www.youtube.com/watch?v=P1GS3KQE7Eo&t=1231s) · [First Mind Math Money course](https://www.youtube.com/watch?v=9A28tTKjBuA) · [Second course](https://www.youtube.com/watch?v=wr_ymjRtORw&t=3759s)

On December 1, 2026, the full strategy stayed in cash. Communication services missed the 60% breadth cutoff by one security (13 of 22 passed); consumer discretionary passed breadth but failed at 10:15. Disabling just the sector gate produced four simulated trades and **+$149.28** after modeled costs on $100,000. This retrospective check used 69 large-cap stock lines in two sectors. The exact publication time of the fund holdings was unverified. One session provides no estimate of expected profitability. [Stock replay, data sources, and assumptions](docs/HISTORICAL_REPLAY.md)

The [matched sector-filter comparison](docs/COMPARE.md) lets you repeat that experiment across a preselected date range. The [real ETF replay](docs/REAL_DATA_CHECK.md) checks the sector calculations and exchange clock. The [research guide](docs/RESEARCH.md) explains date-based holdouts, a doubled-cost replay, drawdowns and P&L reconciliation. The broker adapter has a fixed paper endpoint. Live capital deployment would require separate broker implementation and verification.
