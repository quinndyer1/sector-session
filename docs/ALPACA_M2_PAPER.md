# Daily Alpaca M2 Paper

This strategy targets `clip(0.25 / vol20, 0.50, 3.00)` using the sample
standard deviation of 20 SPY daily returns multiplied by the square root of
252. It pulls 25 completed, split-adjusted SPY SIP bars and checks their dates
against the Alpaca calendar. The actual exposure is the market value of SPY
plus three times the market value of UPRO, divided by current paper equity.
An absolute difference below 0.25× results in a hold.

A rebalance allocates 99.5% of equity. At or above 1× the UPRO share of that
budget is `(target - 1) / 2` and SPY takes the rest. Below 1×, SPY takes the
target fraction and SGOV takes the rest. The 0.5% cash reserve also reduces
the implemented exposure by 0.5%. Fractional day market sells use share
quantities and complete before fractional day market buys. Purchases use
available cash and buying power, including Alpaca's reported proceeds after
the sells. A $1 order minimum, broker fills, and remaining cash can introduce
small deviations from target weights. [Alpaca fractional orders](https://docs.alpaca.markets/us/docs/fractional-trading)

GitHub starts the weekday job at 9:26 AM New York time so the signal can
prepare before the 9:31 AM execution target. A 9:38 AM backup can recover a
delayed or failed run. Alpaca's clock and calendar govern trading. New
orders are accepted by the runner from 9:31 AM until 9:50 AM. A delayed
GitHub start can shift or miss execution. Completed sessions and broker
client order IDs prevent duplicate rebalances. If a resumed order has not
filled, the job reconciles or cancels its remaining quantity before it
continues. An unconfirmed sell stops new purchases. An unrelated position
or open order triggers a stop. [GitHub workflow scheduling](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

The workflow reuses the repository's existing `ALPACA_PAPER_KEY_ID` and
`ALPACA_PAPER_SECRET_KEY`. Manual runs and deployment checks make read-only
requests. Scheduled runs send orders to the fixed Alpaca Paper endpoint.
The [workflow page](https://github.com/quinndyer1/sector-session/actions/workflows/alpaca-m2-paper.yml)
shows check and execution results. To pause, disable this workflow in
GitHub Actions or set the repository Actions variable `M2_PAPER_PAUSED`
to `true`.

The rolling JSONL ledger includes the volatility signal, target and actual
exposure, equity, positions, and individual fill sizes, prices and timestamps.
The runner checks Alpaca's fill activity again on subsequent runs to pick up
delayed reports. It records the arrival midpoint from Alpaca IEX when a
valid recent quote is available. [Alpaca fill activity](https://docs.alpaca.markets/us/docs/account-activities)
The workflow saves it with AES-256 encryption because this repository is
public. Download the latest `alpaca-m2-paper-ledger` artifact on GitHub
Actions, then decrypt with `gpg --output paper_ledger.jsonl --decrypt
paper_ledger.jsonl.gpg`. Enter the Alpaca Paper secret key at the GPG
prompt. Keep that key available for reading older archives if it is
replaced. The unencrypted ledger only exists in the workflow runner.

The Paper broker simulates the orders. Its fills, financing and dividend
treatment can differ from both the historical model and live execution.
The public-repository workflow may be disabled by GitHub after 60 days of
repository inactivity. [Alpaca Paper](https://docs.alpaca.markets/us/docs/paper-trading) · [GitHub scheduled workflow behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
