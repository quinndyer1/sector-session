# Backtest with Alpaca historical data on GitHub

The **Alpaca historical backtest** workflow downloads historical consolidated SIP bars from Alpaca, then runs the same stock strategy with and without the sector filter. Each portfolio starts with $100,000 of simulated capital. The workflow repeats both runs with doubled slippage and fees. It runs from `main` when dispatched manually, and uses read-only market data requests. [Alpaca historical bars](https://docs.alpaca.markets/us/reference/stockbars)

## Connect your Alpaca Paper account

1. Open the [Alpaca dashboard](https://app.alpaca.markets/dashboard/overview). Select **Paper Trading**, then find **API Keys** on Home. The endpoint shown there ends in `paper-api.alpaca.markets/v2`. Use your saved paper Key ID and Secret Key. If you no longer have the secret, **Regenerate** replaces the existing key, so update any other apps that use it.
2. Open [GitHub Actions repository secrets](https://github.com/quinndyer1/sector-session/settings/secrets/actions). Click **New repository secret** twice to add the pair below. Enter each corresponding paper credential only in the **Secret** field. [GitHub Actions secrets documentation](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)

   | Secret name | Value |
   |---|---|
   | `ALPACA_PAPER_KEY_ID` | Alpaca Paper Key ID |
   | `ALPACA_PAPER_SECRET_KEY` | Alpaca Paper Secret Key |

3. Open [Alpaca historical backtest](https://github.com/quinndyer1/sector-session/actions/workflows/alpaca-backtest.yml). Choose **Run workflow**, branch **main**, and sample **smoke** for December 1, 2026. Once that succeeds, run sample **study** for October 6 through December 1, 2026.
4. Open the run's **Summary** for the base cost comparison. Download the result artifact for both comparisons, the market data coverage manifest, trade and session ledgers, and the audit trail.

GitHub encrypts the repository secrets. Keep both values out of repository files and issues. Give write access to the repository only to people you trust to edit and run workflows that could access those secrets. Compare artifacts contain simulated fills and aggregate coverage. The downloaded source tape stays on the workflow runner. Alpaca's free plan can query SIP history if the requested end is at least 15 minutes old. Forward broker execution has a separate fresh SIP quote requirement. [Alpaca market data FAQ](https://docs.alpaca.markets/us/docs/market-data-faq)

## Included study inputs

`research/ivv-2026-09-30/` contains a fixed large-cap universe derived from IVV holdings dated September 30, 2026. The list contains 493 stocks and REIT share lines, with all 11 sectors and SPY as references. Included stocks cleared a $1 billion market cap screen using the issuer holding value as a lower bound or shares outstanding available by the holdings date and the holdings-date price. The `cap` field stores **the known $1 billion floor only**, since the strategy uses it as a binary minimum. A $0 value for each ETF is unused. The source snapshot's exact website posting time is unverified. [IVV holdings](https://www.ishares.com/us/products/239726/ishares-core-sp-500-etf) · [SEC Company Facts API](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)

The seed omits the HOLX contingent value right and ten equity names flagged for corporate actions in the source lookback (APH, CRWD, CTVA, DD, FDX, HON, KLAC, MNST, SNDK and SPGI), so the example does not assume how to convert those actions into raw share and price units. This is a fixed subset of the large-cap market. Its roster and vendor can differ from independent historical tests. Missing equity warmup data causes a logged pre-open exclusion. Missing required reference bars or a missing bar in a held stock can stop the replay. No prices or fills are imputed.

## Run on another prepared universe

Supply `calendar.csv`, `membership.csv` and split records as required by the [data contract](../README.md#supply-market-data). Put the Paper credentials in the local process environment using your OS secret store. Keep downloaded and session data outside Git.

```sh
python -m sector_session.alpaca_backfill --data research/ivv-2026-09-30 \
  --out private/alpaca-history --exclude-incomplete-equities
python -m sector_session.compare --data private/alpaca-history \
  --out runs/alpaca-study --holdout 2026-10-06
```
