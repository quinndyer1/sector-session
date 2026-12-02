# Alpaca paper execution

The broker supervisor consumes the strategy's live signal events and sends day limit buys with native brackets to a dedicated Alpaca paper account. Every new order goes to the fixed paper API host. Replay and simulation can run entirely offline.

## Start the supervisor

Use macOS or Linux, a synchronized system clock, and a dedicated paper account with zero positions and zero open orders on first use. Keep the account exclusive to this one process. Set `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` in the supervisor process's environment using your secret manager. Keep signal and state files private. Anyone with write access to the signals file can supply an entry instruction.

From the project directory, run this alongside the strategy process. Replace the signals path with the append-only audit JSONL file written by your forward paper session. The state path must remain stable for this account across restarts.

```sh
python -m sector_session.broker \
  --signals private/strategy-events.jsonl \
  --state private/paper-router.sqlite \
  --dedicated-paper-account
```

In a second shell, set `DATA` to the directory containing the prepared calendar and prior-close snapshot and `DAY` to today's exchange date. Start the producer before the open. Its stdout appends only strategy events to the supervisor's input file. Use the same path and working directory in both shells.

```sh
set -o pipefail
umask 077
mkdir -p private
python -m sector_session.feed live --data "$DATA" --date "$DAY" |
  python -m sector_session paper --data "$DATA" --date "$DAY" \
    --journal "private/strategy-$DAY.sqlite" >> private/strategy-events.jsonl
```

The supervisor's own stdout carries order and halt logs. Send those to a separate file if archiving them. Apply the same `--config path/to/config.json` to both the strategy and the supervisor when overriding defaults. On strategy restart, its journal reconstructs prior state. Previously committed batches return zero duplicate events, so a crash after the journal commit and before stdout append can drop a trade opportunity. The event export command recovers committed events for auditing. The live feed must start at the first batch as described in [Feed setup](FEED.md).

The file can be created after startup. Newline-terminated records with `event="signal"` carry the engine's `symbol`, `sector`, `score`, `shares`, `ceiling`, `stop`, `signal_end`, and `bar_end`. The two times must match on a completed five-minute boundary. The router accepts records up to 30 seconds old and starts at 10:15 New York time. Keep it running through the session even when a data feed stops. The supervisor measures time independently, querying the venue clock and its next close. A poll takes place five seconds after the preceding poll finishes. Signal-file errors leave account supervision active.

## How broker fills differ from bar simulation

- For each poll, the router validates ownership, reconciles known orders and positions, then ranks currently fresh signals by score and ticker. It admits at most one entry per poll and one entry attempt per name per session. A canceled or rejected attempt still consumes its daily slot. Local fill and exit events do not submit orders.
- The router recomputes size from actual paper cash, buying power, outstanding buy reserves, position values, and the smaller of present and previous-close equity. It enforces the default risk, name, gross, sector, and trade-count limits from `Config` and caps quantity at the strategy's requested shares.
- The entry limit is rounded down to cents. The sell stop is rounded down and the limit target is two times the resulting limit-to-stop distance above the entry limit. A better entry price changes the realized reward/risk ratio. A resting buy limit can fill below the stop following a sharp drop. Immediately before submission, the supervisor reads a consolidated bid and ask at most five seconds old and requires stop < bid ≤ ask ≤ entry limit. If the broker later reports an average fill at or below the recorded stop and shares remain, the session enters its cancel-and-flatten procedure. This requires real-time SIP quote entitlement in the supervisor process. [Alpaca latest quote](https://docs.alpaca.markets/us/reference/stocklatestquotesingle-1). The OHLC simulator instead rejects a gap through the stop and models a fill only at the next open. The router requests cancellation of the unfilled entry once 30 seconds have elapsed since the signal bar ended. Network delays, polling and broker cancellation races can extend its lifetime.
- Alpaca activates its bracket exits after the parent buy fills completely. A partial parent fill or a held position without a visible active stop covering its shares halts entries for the session. The supervisor requests cancellation, verifies that interfering orders have cleared, re-reads sellable quantity, and submits a separate market close. A venue delay can leave an interval of unprotected exposure. Broker paper fills and commissions determine account equity. [Alpaca order lifecycle](https://docs.alpaca.markets/us/docs/orders-at-alpaca) and [paper simulation behavior](https://docs.alpaca.markets/us/docs/paper-trading).
- A 1% fall from the broker's previous-close equity, or reaching five minutes before the venue's scheduled regular close, triggers the same halt and flatten procedure. The timer works on early closes. Leave the process running and verify flat positions and zero open orders in the paper dashboard before stopping. Overnight exposure, account identity changes, unexpected positions, or unrecognized orders require operator reconciliation.
- The supervisor records intent in SQLite before posting an order. An acknowledgement lost in transit is resolved by looking up the original client order ID. An unconfirmed order freezes new entries for the session. An ambiguous close is never submitted a second time while unresolved. An unsuccessful submit may leave an unconfirmed client ID that the broker cannot find. If that ID represents a close, inspect the dashboard promptly and reconcile the actual position. The router cannot guarantee an exit after a rejected or unreachable submission. The journal contains account and order identifiers. Preserve it locally and restart with the same path. The OS lock guards simultaneous processes using that path on one host. [Alpaca client order lookup](https://docs.alpaca.markets/us/reference/getorderbyclientorderid).

Unit tests exercise this adapter against an in-memory venue, including ambiguous submissions, partial fills, broker caps, daily loss, and early closes. Authenticated integration with your specific Alpaca paper account requires your credentials and a running supervisor. A stopped process, a market halt, a broker outage, loss of connectivity, or a manual trade can prevent a timely exit. Inspect the broker dashboard if the supervisor reports an ownership or after-hours exposure error.
