"""Build an isolated replay dataset from the Alpaca historical SIP stock bars API."""
from argparse import ArgumentParser
from bisect import bisect_right
from collections import Counter
import csv
from datetime import datetime, time, timedelta, timezone
from hashlib import file_digest
import json
import os
from pathlib import Path
from shutil import copyfile
import sys

from .data import REFERENCE, calendar_rows, load_snapshot, number, positive, prepare, rows, validate_security
from .feed import Alpaca, ENDPOINT, FIELDS, frames, utc_stamp
from .research import _new_run
from .strategy import NY, STEP, liquid_stock

MEMBERSHIP_FIELDS = ("date", "symbol", "kind", "sector", "cap")
HISTORY_FIELDS = ("date", "symbol", "close", "volume")
HISTORICAL_DELAY = timedelta(minutes=15)


def daily_history(fetch, symbols, dates, end):
    """Fetch exact-ticker raw daily data (no automatic ticker aliasing)."""
    start = datetime.combine(min(dates), time(), NY)
    history = {}
    symbols = sorted(symbols)
    for start_index in range(0, len(symbols), 100):
        group = set(symbols[start_index:start_index + 100])
        query = dict(symbols=",".join(sorted(group)), timeframe="1Day", feed="sip",
                     adjustment="raw", asof="-", start=utc_stamp(start),
                     end=utc_stamp(end), limit=10_000, sort="asc")
        tokens = set()
        while True:
            page = fetch(dict(query))
            bars = page.get("bars")
            if not isinstance(bars, dict):
                raise ValueError("Expected a daily symbol-to-bars map in provider response")
            for symbol, items in bars.items():
                if symbol not in group:
                    raise ValueError(f"Unexpected daily provider symbol {symbol}")
                for row in items:
                    begin = datetime.fromisoformat(row["t"])
                    if begin.utcoffset() is None or not start <= begin <= end:
                        raise ValueError(f"{symbol}: daily bar outside the requested window")
                    day = begin.astimezone(NY).date()
                    if day in dates:
                        key = (day, symbol)
                        if key in history:
                            raise ValueError(f"Duplicate {symbol} daily bar for {day}")
                        history[key] = (positive(row["c"]), number(row["v"], minimum=0))
            token = page.get("next_page_token")
            if not token:
                break
            if token in tokens:
                raise ValueError("Repeated daily provider page token")
            tokens.add(token)
            query["page_token"] = token
    return history


def _member_snapshots(path):
    snapshots = {}
    for row in rows(path, MEMBERSHIP_FIELDS):
        day = datetime.strptime(row["date"], "%Y-%m-%d").date()
        symbol = row["symbol"]
        validate_security(symbol, row["kind"], row["sector"])
        number(row["cap"], minimum=0)
        day_rows = snapshots.setdefault(day, {})
        if symbol in day_rows:
            raise ValueError(f"Duplicate membership for {symbol} on {day}")
        day_rows[symbol] = {k: row[k] for k in MEMBERSHIP_FIELDS}
    return snapshots


def _replay_inputs(calendar, snapshots):
    days = list(calendar)
    member_dates = sorted(snapshots)
    sessions = {}
    for i, (day, (close, replay)) in enumerate(calendar.items()):
        if not replay:
            continue
        prior = days[max(0, i - 90):i]
        if len(prior) != 90:
            raise ValueError(f"{day}: append 90 prior trading sessions to calendar.csv as warmup")
        j = bisect_right(member_dates, prior[-1]) - 1
        if j < 0 or REFERENCE - snapshots[member_dates[j]].keys():
            raise ValueError(f"{day}: preceding membership snapshot must include all 12 reference ETFs")
        sessions[day] = (close, prior, snapshots[member_dates[j]])
    if not sessions:
        raise ValueError("Calendar does not contain any enabled historical sessions")
    return sessions


def _validate_history(sessions, history, exclude_incomplete):
    """Determine any warmup exclusions using only sessions preceding each replay date."""
    records, absent = [], {}
    for day, (_, prior, symbols) in sessions.items():
        for symbol, row in sorted(symbols.items()):
            missing = sum((lookback_day, symbol) not in history for lookback_day in prior)
            if missing:
                if exclude_incomplete and row["kind"] in {"common", "reit"}:
                    absent.setdefault(day.isoformat(), {})[symbol] = missing
                    continue
                raise ValueError(f"{day}: {symbol} lacks {missing} required prior daily bars")
            records.append(dict(row, date=prior[-1].isoformat()))
    return records, absent


def _intraday_symbols(daily):
    """Both replay policies require this prior-close liquidity and trend signal."""
    selected = set(REFERENCE)
    for symbol, row in daily.items():
        if (liquid_stock(row) and row.close >= row.ema8 > row.ema21 > row.sma50 > 0
                and row.ret20 >= daily[row.sector].ret20):
            selected.add(symbol)
    return selected


def _csv(path, fields, items):
    with path.open("w", newline="", encoding="utf-8") as file:
        w = csv.writer(file)
        w.writerow(fields)
        w.writerows(items)


def _write_intraday(fetch, path, symbols, start, close):
    expected_bars = (close - start) // STEP
    counts = Counter()

    def records():
        for batch in frames(fetch, symbols, start, close):
            liquid = {r["symbol"] for r in batch if r["volume"] > 0}
            missing = REFERENCE - liquid
            if missing:
                raise ValueError(f"{batch[0]['end']}: missing positive-volume reference bars: "
                                 f"{', '.join(sorted(missing))}")
            counts.update(liquid)
            yield from ([r[k] for k in FIELDS] for r in batch)

    _csv(path, FIELDS, records())
    missing_all = symbols - counts.keys()
    if missing_all:
        raise ValueError(f"{start.date()}: no usable intraday bars for {', '.join(sorted(missing_all))}")
    return {s: expected_bars - counts[s] for s in sorted(symbols) if counts[s] != expected_bars}


def _checksum(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def backfill(source, target, fetch, *, now, existing_history=False, exclude_incomplete=False):
    source, target = Path(source), Path(target)
    if now.utcoffset() is None:
        raise ValueError("Current time needs a UTC offset")
    calendar = calendar_rows(source)
    sessions = _replay_inputs(calendar, _member_snapshots(source / "membership.csv"))
    if any(close + HISTORICAL_DELAY > now for close, _, _ in sessions.values()):
        raise ValueError("All enabled sessions must have closed at least 15 minutes ago for historical SIP access")
    with _new_run(target) as output:
        copyfile(source / "calendar.csv", output / "calendar.csv")
        copyfile(source / "membership.csv", output / "membership-source.csv")
        files = ["calendar.csv", "membership.csv"]
        if (source / "splits.csv").exists():
            files.append("splits.csv")
            copyfile(source / "splits.csv", output / "splits.csv")
        if (source / "profiles").exists():
            (output / "profiles").mkdir()
            for day in sessions:
                rel = f"profiles/{day}.csv"
                files.append(rel)
                copyfile(source / rel, output / rel)

        days = {lookback_day for _, prior, _ in sessions.values() for lookback_day in prior}
        symbols = {symbol for _, _, members in sessions.values() for symbol in members}
        if existing_history:
            files.append("history.csv")
            copyfile(source / "history.csv", output / "history.csv")
            history = {(datetime.strptime(r["date"], "%Y-%m-%d").date(), r["symbol"])
                       for r in rows(output / "history.csv", HISTORY_FIELDS)}
        else:
            print(f"Downloading daily SIP bars for {len(symbols)} symbols.", flush=True)
            history = daily_history(fetch, symbols, days, calendar[max(days)][0])
            _csv(output / "history.csv", HISTORY_FIELDS,
                 ((d, s, *history[d, s]) for d, s in sorted(history)))
        revised, absent = _validate_history(sessions, history, exclude_incomplete)
        _csv(output / "membership.csv", MEMBERSHIP_FIELDS,
             ((r[k] for k in MEMBERSHIP_FIELDS) for r in revised))
        prepare(output)

        bars = output / "bars"
        bars.mkdir()
        gaps = {}
        for number_done, (day, (close, _, _)) in enumerate(sessions.items(), 1):
            daily = load_snapshot(output, day)
            selected = _intraday_symbols(daily)
            print(f"Downloading {day} ({number_done}/{len(sessions)}), {len(selected)} symbols.", flush=True)
            start = datetime.combine(day, time(9, 30), NY)
            incomplete = _write_intraday(fetch, bars / f"{day}.csv", selected, start, close)
            if incomplete:
                gaps[day.isoformat()] = incomplete
        info = dict(
            endpoint=ENDPOINT, feed="sip", adjustment="raw",
            generated_at_utc=now.astimezone(timezone.utc).isoformat(),
            first_session=min(sessions).isoformat(), last_session=max(sessions).isoformat(),
            sessions=len(sessions), requested_daily_symbols=len(symbols),
            daily_price_source="caller_supplied" if existing_history else "alpaca_sip_1day",
            daily_ticker_matching="caller_supplied" if existing_history else "exact_ticker_no_alias",
            intraday_ticker_matching="as_of_each_replay_session",
            incomplete_equities_excluded=absent, intraday_missing_or_zero_volume_bars=gaps,
            input_sha256={s: _checksum(source / s) for s in files},
        )
        (output / "alpaca-source.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    return info


def main():
    p = ArgumentParser(description=__doc__)
    p.add_argument("--data", required=True, type=Path, help="Folder containing calendar and membership CSV files")
    p.add_argument("--out", required=True, type=Path, help="New dataset path")
    p.add_argument("--use-existing-history", action="store_true", help="Use input history.csv for daily data")
    p.add_argument("--exclude-incomplete-equities", action="store_true",
                   help="Exclude equity names lacking 90 earlier daily bars and log their exclusions")
    args = p.parse_args()
    try:
        if not all(os.environ.get(k) for k in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")):
            raise ValueError("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY before downloading Alpaca data")
        result = backfill(args.data, args.out, Alpaca(), now=datetime.now(timezone.utc),
                          existing_history=args.use_existing_history,
                          exclude_incomplete=args.exclude_incomplete_equities)
        print(f"Prepared {result['sessions']} historical sessions at {args.out}")
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        print(f"Alpaca backfill: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
