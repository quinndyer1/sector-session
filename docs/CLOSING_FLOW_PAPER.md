# Alpaca 3:25 closing-flow paper strategy

The strategy trades IREN, MSTR, and BMNR shares long or short on a separate Alpaca Paper account. It enters at 3:25 p.m. Eastern on full exchange sessions and submits market-on-close orders for actual filled shares. Raw absolute $\Omega$ sizes the positions. Each name is capped at 50% of the paper budget. Capital left after applying the cap stays in cash.

## One-time connection

1. In Alpaca, sign in and create a separate **Paper Trading** account for Closing Flow 3:25. A $100,000 simulated balance matches the study's starting size.
2. Generate API keys for that paper account. Open the [repository's Actions secrets](https://github.com/quinndyer1/sector-session/settings/secrets/actions) and add two new repository secrets named `ALPACA_FLOW_PAPER_KEY_ID` and `ALPACA_FLOW_PAPER_SECRET_KEY`.
3. Open [Alpaca 3:25 Closing Flow Paper](https://github.com/quinndyer1/sector-session/actions/workflows/alpaca-closing-flow-paper.yml) and choose **Run workflow** to verify the connection without submitting an order. Scheduled runs automatically use the new pair when both secrets are present.

The existing `ALPACA_PAPER_KEY_ID` and `ALPACA_PAPER_SECRET_KEY` remain assigned to the SPY strategy. The new workflow compares the two account identifiers in memory before it submits trades. All order requests use Alpaca's paper endpoint. Scheduled entries require the dedicated account to be flat and free of external open orders.

## Signal and funding data

For each stock, multiply its return from the previous session's split-adjusted close to the completed 3:25 bar by the sum of prior-session ETF assets times $(L^2-L)$. Divide by mean dollar volume during the last 30 minutes of the previous 20 full trading sessions. Populate the listed leveraged fund book from public issuer holdings, issuer NAV tables, and ETFIQ's dated AUM archive.

When prior-session AUM is missing, use the latest dated shares outstanding times Alpaca's prior raw ETF closing price. Convert share units with Alpaca splits effective after the share count and through the valuation date. The issuer NAV and reported assets can provide an implied share count when the issuer omits a separate shares field. The starter cache includes public data for all 15 funds. The REX counts come from SEC filings and can be older than the daily sources. The journal records the date and source of each valuation and whether it used fresh AUM or a fallback. A stock stays out if any of its mapped ETF assets cannot be resolved.

For live entries, the program checks whether the paper credentials offer real-time SIP and uses IEX when SIP requires a subscription. The completed-session volume denominator still uses SIP. IEX cutoff prices can differ from the consolidated prices in historical results. Shorts require Alpaca's easy-to-borrow flag and pass the price-based short-sale screen. [Alpaca data feed details](https://docs.alpaca.markets/us/docs/market-data-faq) · [SEC short-sale guidance](https://www.sec.gov/rules-regulations/staff-guidance/trading-markets-frequently-asked-questions-7)

## Execution and monitoring

The first two scheduled starts warm the program before 3:25 p.m. Eastern. A later start can recover existing orders. New entries expire at 3:25:55, and holidays and early closes are skipped. GitHub can delay a scheduled job. Entry uses whole-share marketable IOC limits around the current quote. Repeated runs reconcile broker order IDs before making changes.

Closing orders use Alpaca's market `cls` order type. If a definite rejection or a late recovery closes the auction window, the program attempts to flatten during the regular session. After the bell, it can use an extended-hours emergency limit order for a remaining position. Paper exchange fills, trading halts and broker availability can affect flattening. The run flags errors and retains an encrypted audit and share cache. [Alpaca closing-order rules](https://docs.alpaca.markets/us/docs/orders-at-alpaca) · [GitHub schedule behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

Use the Actions run page to check whether the daily paper session completed. A journal marked as an artifact is encrypted with the dedicated Alpaca Paper secret and retained for 60 days. To pause future scheduled entries, set the repository Actions variable `FLOW_PAPER_PAUSED` to `true` after the current session is flat.
