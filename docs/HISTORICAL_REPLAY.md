# December 1, 2026 stock replay

On a single U.S. session, the morning sector rule kept the strategy in cash. Removing that rule while preserving the stock signals, clock, market-regime sizing, and execution model produced four trades and a simulated gain of $149.28. Both books started with $100,000. The comparison covers the 69 common-share lines held by the iShares Core S&P 500 ETF (IVV) in the two sectors that cleared the prior-close ETF price tests. A conclusion about all U.S. stocks or the expected value of the filter requires a broader sample.

## What determined the decision

| Sector | IVV common-share lines | After liquidity and cap filters | Above or at SMA50 with nonnegative 20-session return | Pre-open decision | Return through 10:15 ET |
|---|---:|---:|---:|---|---:|
| Communication services (XLC) | 22 | 22 | 13 / 22 = 59.09% | Fails the 60% minimum | +0.88% |
| Consumer discretionary (XLY) | 47 | 45 | 29 / 45 = 64.44% | Passes | −0.18% |

The remaining nine sector ETFs failed at least one prior-close price test, so their constituents were unnecessary for the filtered strategy. SPY was up 0.13% through 10:15 ET. XLY missed both the positive-return requirement and the 0.25-percentage-point lead over SPY. SPY's prior-close regime was mixed, setting the risk multiplier to 0.5 in both runs.

| Simulated result | Full strategy | Sector gate disabled |
|---|---:|---:|
| Signals / canceled orders / completed trades | 0 / 0 / 0 | 9 / 5 / 4 |
| Net P&L after modeled costs | $0.00 | +$149.28 |
| Closing equity | $100,000.00 | $100,149.28 |
| Maximum drawdown at five-minute closes | 0.0000% | 0.0968% |

The comparison arm filled three breakouts and one failed breakdown. Two trades reached their targets, one hit its stop, and one exited during the end-of-session flatten. The comparison arm could only select from the same 69 stock lines, even though its sector gate was disabled. Both arms used the default parameters, including 2 basis points of slippage and $0.005 per share each way. The filter's difference in simulated P&L was −$149.28 on this date. One session cannot distinguish a repeatable effect from sampling variation.

## Reproduction and timing

1. Use IVV's holdings labeled November 30, 2026. Select `Type=EQUITY` and `Asset Class=Equity` in the fund sectors `Communication` or `Consumer Discretionary`. The sector report also included one warrant, which was excluded. Treat share classes as separate securities. The source CSV's SHA-256 was `d1e4096b7dae65656603e605f15f410494a530823b6a47695f976b4efe08e58a`. The issuer's “latest” download rolls forward, so a later run needs a copy with the matching as-of date. [Issuer holdings page](https://www.ishares.com/us/products/239726/ishares-core-sp-500-etf) · [Issuer CSV](https://www.ishares.com/us/products/239726/ishares-core-s-p-500-etf/latest-holdings.csv).
2. Determine the $1 billion cap test using dated information. For 23 names, IVV's own November 30 equity position exceeded $1 billion, establishing a lower bound. For 30 names, multiply the issuer's most recent reported common share count with a measurement date between July 1 and November 30 and an SEC filing date through November 27 by the November 30 holdings-file price. Use SEC Company Facts, field `dei.EntityCommonStockSharesOutstanding`, units `shares`. For the remaining 16, use the most recent historical Yahoo Finance `shares_out` observation through November 27 multiplied by that price. These vendor observation dates were November 19 or 26. The smallest computed capitalization among those 46 names was $7.63 billion. These share-based estimates serve only the eligibility threshold. [SEC XBRL data API](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) · [Yahoo Finance share series example](https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/FOXA?symbol=FOXA&type=shares_out&period1=1780000000&period2=1796083200).
3. For each of the 69 stocks, SPY, and the 11 sector ETFs, take Yahoo Finance chart daily close and share volume over the same 90 completed sessions from July 24 through November 30. Use the OHLC close series without dividend adjustment. Compute prior-close features exactly as in `sector_session.data`, including the EMA seeded with a simple average. The checked split histories contained no split inside this window or on the replay date. Two consumer discretionary holdings failed average volume. All other common-share lines passed the price, cap, and volume tests. [Yahoo Finance chart example](https://query1.finance.yahoo.com/v8/finance/chart/SPY?range=1y&interval=1d&events=splits).
4. Use the December 1 regular-session five-minute OHLCV records from the same vendor. Convert bar start times to end times, retain 09:35 through 16:00 New York time, and exclude extended hours. The dataset contained 6,313 of 6,318 possible symbol-bars across 78 consecutive batches. Five missing bars belonged to NVR, which had already failed the prior-close volume threshold. Use the ordinary price/volume signal mode. Optional trade-side volume and volume profiles were unavailable. This historical chart feed does not establish quote-level routing, latency, spread or market impact.
5. Write the prior-close snapshots and bar batches in the repository's CSV format. Set the calendar's November 30 row to `replay=0` and December 1 to `replay=1`. Run `python -m sector_session.compare --data DATA --out RESULTS --holdout 2026-12-01 --equity 100000`. The two books consume the exact same frames. Their JSONL records contain accepted and canceled signals, fills, costs, and session-close equity.

All public data for this illustration were retrieved December 2, 2026. Snapshot dates and filing cutoffs precede the session. Historical feeds can revise observations, and the precise time at which the issuer posted its November 30 holdings was unverified. The selected day was a retrospective integration check on the latest completed session. It was not prospectively reserved for performance testing.
