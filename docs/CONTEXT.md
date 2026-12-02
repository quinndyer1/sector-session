# Volume profiles, footprint and dealer gamma

The optional profile overlay makes the location of an entry testable. For example, a long failed breakdown must trade below yesterday's value area and recover its lower boundary. The source interview describes volatility and gamma around 09:18–14:10, value migration and discount around 14:15–17:00, and seller absorption, lower-wick volume, and the shift back to buyers around 18:10–22:25 and 27:45–30:00. The speaker uses five-minute futures footprints. Here the unit is equity shares and the underlying is the candidate stock. This implementation uses prior cash-session profiles, defines exact price and volume bins, and applies the agreed equity strategy's entries and exits. The interview also describes discretionary swing anchors and Fibonacci discount levels around 25:35–27:55. This overlay does not attempt to reconstruct those hand-drawn swings.

## Supply prior-close context

With no `profiles/` directory the core strategy can run from five-minute bars. To enable the overlay, provide `profiles/YYYY-MM-DD.csv` for each session to replay. A missing dated file stops the run. A missing symbol in a supplied profile fails its entry check.

```csv
symbol,prior_session,older_session,available_at,val,poc,vah,older_poc,gamma,gamma_unit,gamma_asof,call_wall,put_wall,gamma_flip
DEMO,2024-11-26,2024-11-25,2024-11-27T09:15:00-05:00,49.51,50.00,50.61,49.87,-1750000,USD_per_1pct,2024-11-27T09:10:00-05:00,52,48,50.20
```

The example is artificial. VAL, POC, and VAH are the prior regular session's value-area low, modal volume price and value-area high. The older POC comes from the immediately preceding session. All prices must be in USD per trade-day share, including prior prices after splits. `available_at` is when all supplied profile information was observable, between the prior close (inclusive) and the trading-day open (exclusive). Dates must match the supplied calendar. Export revision-aware snapshots for historical studies.

Gamma and walls are optional. If supplied, gamma is the provider's signed estimate of dealer **dollar delta change for a 1% rise** in the stock. Use a consistent sign, option-expiration universe and valuation method across sessions, preserve their provenance upstream and supply the observation timestamp. The gamma estimate must have been available after or at the prior close and by `available_at`. Wall and flip prices are retained as context. Estimated dealer positioning cannot be observed directly from public open interest.

| Condition | Effect on an otherwise eligible signal |
|---|---|
| Prior POC below older POC | Skip every long setup. Equal or rising POC passes the migration check. |
| Failed breakdown | Minimum low of the latest three completed bars is strictly below prior VAL and the signal closes at or above VAL. If the signal bar includes a footprint, at least one of the last two bars must have traded below VAL, had its POC bin entirely in the lower wick, and had negative delta at POC and cumulatively in the lower wick. |
| Trend pullback | At least one of prior VAL, POC or VAH is at or above the latest three bars' minimum low and strictly below the signal close. |
| Breakout | The latest three bars' minimum low is at or below prior VAH and the signal closes above VAH. |
| Gamma below zero | Halve the trade's risk budget after the location checks pass. Other portfolio and exposure constraints still apply. Zero, positive or unavailable gamma leaves the budget at its base value. |

The three-bar lookback, 50% risk reduction, 70% value-area coverage and tie rules are engineering choices. They can be studied separately by comparing runs with the same dataset and costs.

## Generate context from classified trades

Provide cleaned, deduplicated, exchange-sequenced **regular-session** prints. Required columns are `timestamp,symbol,price,size,side,trade_id`; a timestamp includes UTC offset and `side` is `buy` for buyer-initiated volume or `sell` for seller-initiated volume. Size is a positive integer share count. Consolidate venues consistently and resolve corrections, late reports, duplicates and ambiguous classifications upstream. File order must be chronological. Trade sequence determines OHLC for equal timestamps. The converter accepts intervals [09:30 ET, scheduled close); apply the same convention to independent totals. These boundaries exclude auction prints time-stamped exactly at the scheduled close.

```bash
python -m sector_session.context aggregate --data DATA --day 2024-11-25 --trades tape25.csv --bin-size .01 --available-at 2024-11-25T16:02:00-05:00
python -m sector_session.context aggregate --data DATA --day 2024-11-26 --trades tape26.csv --bin-size .01 --available-at 2024-11-26T16:02:00-05:00
python -m sector_session.context profiles --data DATA --day 2024-11-27 --gamma gamma27.csv
```

The optional `--totals totals.csv` on `aggregate` checks each symbol's classified shares against an independent file with `symbol,volume`. Without that cross-check, coverage depends on the supplied tape. `--available-at` records when the complete historical input was available. The converter writes incremental five-minute `bars/{date}.csv` records and `distributions/{date}.csv` with completed-session profiles. It refuses to overwrite either output. For a strategy replay, supply the usual market and sector bars along with stocks. You may use the aggregate step on a separate source directory and copy the desired dated profiles or complete bars into an existing dataset.

Price bins use a single explicitly selected width in USD. Decimal arithmetic maps each trade into the half-open bin whose lower bound is `floor(price / width) × width`. Choose a width meaningful for the symbols in the input. Profile levels are the lower-bound prices of their occupied bins. POC is the bin with most volume, with ties assigned to the lower price. Starting at POC, the value area expands one occupied neighbor at a time toward the side with more volume; ties expand downward. It stops at 70% or more of total shares. The same deterministic tie rule sets the bar POC. Lower-wick statistics include only bins entirely below the lower of the opening and closing prices. Delta is buyer-initiated shares minus seller-initiated shares.

Each enriched bar has the core OHLCV fields plus `buy_volume,bin_size,bar_poc,poc_delta,lower_wick_volume,lower_wick_delta`. For the session-level `profiles` command, the two prior distributions must overlap by symbol. Supply `splits.csv` as in the data guide to normalize historical levels. Gamma CSV columns are `symbol,gamma,gamma_unit,gamma_asof` plus optional `call_wall,put_wall,gamma_flip`. Those reference prices must already use trade-day units. Completed trade tapes and historical option snapshots are provider inputs. The included real ETF data check covers price bars only.
