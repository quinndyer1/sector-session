# Consolidated US equity bars

The read-only Alpaca adapter supplies intraday prices and volume for the exact symbols in each session's snapshot. It uses the consolidated SIP feed, five-minute aggregates, raw prices and the session date for ticker mapping. It requires an Alpaca data key with entitlement for the requested time range. Recent SIP data generally requires a paid real-time subscription. Authentication errors and missing entitlements stop the run. [Historical bars API](https://docs.alpaca.markets/us/reference/stockbars)

Set `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` in the process environment, using a secret manager or a local shell session. Keep credentials and licensed data outside the repository. HTTP requests use the platform's verified HTTPS trust store. The adapter calls only the market-data endpoint and refuses redirects.

### Historical replay

Prepare `calendar.csv` and the dated prior-close snapshot according to the project data schema. The adapter needs the actual trading calendar, including shortened sessions. For a session already closed, run:

```sh
python -m sector_session.feed download --data /path/to/data --date 2025-11-28
```

This creates or replaces `bars/2025-11-28.csv` after the complete session passes validation. It requests batches of up to 100 symbols, follows every page, and sorts the resulting rows by bar end and ticker. A missing SPY interval aborts the download and preserves any existing file. A constituent can lack a print during a halt or an illiquid interval. Such bars stay absent. OHLCV bars omit aggressor side, so the separate double-test flow pattern requires an input feed with measured buyer-initiated volume.

Alpaca labels bars by **interval start**. This adapter adds five minutes and writes **interval end** in New York time. On November 28, 2025 a 12:55 ET bar becomes the 13:00 ET closing batch. The trading calendar controls the last batch for each date.

### Forward paper sessions

Run the feed before the first 09:35 ET batch. Replace the sample date with the current trading session. The output format is one JSON array per line with the same keys as the historical CSV. Pipe stdout into the project's paper command as described in the README.

```sh
python -m sector_session.feed live --data /path/to/data --date YYYY-MM-DD
```

The process waits until five seconds after each exchange interval ends and retrieves that interval for the entire snapshot. A batch must arrive within 75 seconds of the bar end. Late starts, slow delivery, missing SPY bars or API errors stop the session. For a failed intraday run, use a completed-session download and replay to reconcile the day. The API can later revise historical bars. Archive the original emitted stream when reproducing a paper run. Simulated fills from five-minute prices can differ from executable prices when data arrives.

### Required upstream data

A price feed alone cannot reconstruct sector breadth. Supply security type, historical sector membership, market cap, daily split events, daily price/volume history, delisted names and the exchange calendar as they were knowable on each date. Reusing today's constituent list in history would introduce survivorship bias. The historical adapter supports the tickers as supplied on the trading date. Symbol changes can require coordinated mapping in the snapshot and the underlying daily price history.
