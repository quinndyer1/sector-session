"""Stream a dated, matched comparison of both sector policies on Alpaca SIP bars."""

from argparse import ArgumentParser
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time as clock_time, timedelta, timezone
from hashlib import sha256
from math import isfinite
from pathlib import Path
import gzip
import json
import os
import sys
import tempfile
import threading
import time

from .alpaca_backfill import (HISTORY_FIELDS, HISTORICAL_DELAY, _checksum,
                              _intraday_symbols, _member_snapshots, _replay_inputs, daily_history)
from .compare import UnrestrictedSession
from .context import load_context
from .data import REFERENCE, adjusted_window, calendar_rows, ema, number, parse_bar, positive, rows
from .engine import Config, Session
from .feed import Alpaca, ENDPOINT, utc_stamp
from .research import Replay, _new_run, _write
from .strategy import Daily, NY, STEP


class RequestPacer:
    """Space actual HTTP calls across workers, including transport retries."""

    def __init__(self, requests_per_minute):
        if not isfinite(requests_per_minute) or requests_per_minute <= 0:
            raise ValueError("Request rate must be positive and finite")
        self.interval = 60 / requests_per_minute
        self.next = 0.
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            current = time.monotonic()
            reserved = max(current, self.next)
            self.next = reserved + self.interval
        if reserved > current:
            time.sleep(reserved - current)

    def alpaca_fetch(self):
        self.locals = threading.local()

        def fetch(params):
            if not hasattr(self.locals, "client"):
                client = Alpaca()
                http_open = client.client.open

                def open_paced(*args, **kwargs):
                    self.wait()
                    return http_open(*args, **kwargs)

                client.client.open = open_paced
                self.locals.client = client
            return self.locals.client(params)

        return fetch


def _chunks(items, size=100):
    ordered = sorted(items)
    return (ordered[i:i + size] for i in range(0, len(ordered), size))


def _cached(cache, label, signature, acquire):
    if cache is None:
        return acquire()
    digest = sha256(json.dumps(signature, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    path = cache / f"{label}-{digest[:20]}.json.gz"
    if path.is_file():
        with gzip.open(path, "rt", encoding="utf-8") as file:
            return json.load(file)
    payload = acquire()
    # Cache files never contain credentials or request headers.
    with tempfile.NamedTemporaryFile(dir=cache, delete=False) as temporary:
        tmp = Path(temporary.name)
    try:
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=1) as file:
            json.dump(payload, file, allow_nan=False, separators=(",", ":"))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return payload


def _history(executor, fetch, symbols, dates, last_close, cache):
    def load(group):
        key = [1, ENDPOINT, "sip", "raw", "1Day", "-", group,
               [d.isoformat() for d in sorted(dates)], last_close.isoformat()]

        def request():
            data = daily_history(fetch, group, dates, last_close)
            return [[d.isoformat(), s, c, v] for (d, s), (c, v) in sorted(data.items())]

        return _cached(cache, "daily", key, request)

    result = {}
    date_map = {d.isoformat(): d for d in dates}
    for table in executor.map(load, _chunks(symbols)):
        for day, symbol, close, volume in table:
            if day in date_map:
                key = date_map[day], symbol
                if key in result:
                    raise ValueError(f"Duplicate cached daily row for {symbol} {day}")
                result[key] = positive(close), number(volume, minimum=0)
    return result


def _history_file(path):
    result = {}
    for row in rows(path, HISTORY_FIELDS):
        key = datetime.strptime(row["date"], "%Y-%m-%d").date(), row["symbol"]
        if key in result:
            raise ValueError(f"Duplicate daily row for {key[1]} {key[0]}")
        result[key] = positive(row["close"]), number(row["volume"], minimum=0)
    return result


def _splits(source):
    path = source / "splits.csv"
    result = {}
    if path.is_file():
        for row in rows(path, ("date", "symbol", "ratio")):
            key = datetime.strptime(row["date"], "%Y-%m-%d").date(), row["symbol"]
            if key in result:
                raise ValueError(f"Duplicate split for {key[1]} {key[0]}")
            result[key] = positive(row["ratio"])
    return result


def _snapshot(history, prior, splits, day, members):
    daily, missing = {}, {}
    for symbol, row in sorted(members.items()):
        gaps = sum((d, symbol) not in history for d in prior)
        if gaps:
            if symbol in REFERENCE:
                raise ValueError(f"{day}: {symbol} lacks {gaps} required prior daily bars")
            missing[symbol] = gaps
            continue
        prices, volumes = adjusted_window(history, prior, splits, day, symbol)
        close = prices[-1]
        daily[symbol] = Daily(symbol, row["sector"], row["kind"], close, float(row["cap"]),
                              sum(volumes) / 90, close / prices[-6] - 1,
                              close / prices[-21] - 1, sum(prices[-50:]) / 50,
                              ema(prices, 8), ema(prices, 21))
    return daily, missing


def _request_tape(fetch, symbols, start, close):
    for chunk in _chunks(symbols):
        params = dict(symbols=",".join(chunk), timeframe="5Min", feed="sip",
                      adjustment="raw", asof=start.date().isoformat(),
                      start=utc_stamp(start), end=utc_stamp(close - timedelta(microseconds=1)),
                      limit=10_000, sort="asc")
        group = set(chunk)
        seen = set()
        while True:
            page = fetch(dict(params))
            table = page.get("bars")
            if not isinstance(table, dict):
                raise ValueError("Expected a symbol-to-bars map in Alpaca response")
            for symbol, bars in table.items():
                if symbol not in group:
                    raise ValueError(f"Unexpected intraday symbol {symbol}")
                for bar in bars:
                    begin = datetime.fromisoformat(bar["t"])
                    if begin.utcoffset() is None or not start <= begin < close:
                        raise ValueError(f"Bar {symbol} outside requested session")
                    elapsed = (begin - start) // STEP
                    if begin != start + elapsed * STEP:
                        raise ValueError(f"Bar {symbol} not on a five-minute grid")
                    yield [elapsed, symbol, bar["o"], bar["h"], bar["l"], bar["c"], bar["v"]]
            token = page.get("next_page_token")
            if not token:
                break
            if token in seen:
                raise ValueError("Repeated intraday Alpaca page token")
            seen.add(token)
            params["page_token"] = token


@dataclass
class Tape:
    frames: list
    reference_gaps: dict
    candidate_gaps: dict
    downloaded_bars: int


def _session_tape(fetch, symbols, close, cache):
    start = close.replace(hour=9, minute=30, second=0, microsecond=0)
    expected = (close - start) // STEP
    signature = [1, ENDPOINT, "sip", "raw", "5Min",
                 start.isoformat(), close.isoformat(), sorted(symbols)]
    table = _cached(cache, str(start.date()), signature,
                    lambda: list(_request_tape(fetch, symbols, start, close)))

    batches = [{} for _ in range(expected)]
    timestamps = [(start + (i + 1) * STEP).isoformat() for i in range(expected)]
    counts = Counter()
    for index, symbol, o, h, l, c, v in table:
        if not isinstance(index, int) or not 0 <= index < expected or symbol not in symbols:
            raise ValueError(f"{start.date()}: invalid index or symbol for cached bar")
        batch = batches[index]
        if symbol in batch:
            raise ValueError(f"{start.date()}: duplicate {symbol} bar at {timestamps[index]}")
        b = parse_bar(dict(symbol=symbol, end=timestamps[index], open=o, high=h, low=l,
                           close=c, volume=v))
        batch[symbol] = b
        if b.volume > 0:
            counts[symbol] += 1
    gaps = {s: expected - counts[s] for s in sorted(symbols) if expected != counts[s]}
    refs = {s: n for s, n in gaps.items() if s in REFERENCE}
    candidates = {s: n for s, n in gaps.items() if s not in REFERENCE}
    if candidates and not refs:
        for batch in batches:
            for symbol in candidates.keys() & batch.keys():
                del batch[symbol]
    return Tape(batches, refs, candidates, len(table))


def _paired(books):
    full, control = books["filtered"], books["unrestricted"]
    return {key: full[key] - control[key] for key in (
        "net_return", "net_pnl", "trades", "max_bar_close_drawdown", "no_trade_days"
    )}


def study(source, out, fetch, *, now, cache=None, workers=8, equity=100_000.,
          config=Config(), use_existing_history=False):
    """Run four portfolios on a common calendar and data-quality policy."""
    source, out = Path(source), Path(out)
    if not isfinite(equity) or equity <= 0 or not 1 <= workers <= 16:
        raise ValueError("Equity must be positive and finite, workers must be 1–16")
    if now.utcoffset() is None:
        raise ValueError("Current time needs a UTC offset")
    cache = Path(cache) if cache else None
    if cache:
        cache.mkdir(exist_ok=True, parents=True)
    calendar = calendar_rows(source)
    sessions = _replay_inputs(calendar, _member_snapshots(source / "membership.csv"))
    if any(close + HISTORICAL_DELAY > now for close, _, _ in sessions.values()):
        raise ValueError("All enabled sessions must have closed at least 15 minutes ago for historical SIP access")
    dates = {d for _, prior, _ in sessions.values() for d in prior}
    symbols = {s for _, _, members in sessions.values() for s in members}
    splits = _splits(source)
    costs = {"base": config, "double_cost": replace(config, slippage_bps=2 * config.slippage_bps,
                                                   fee_per_share=2 * config.fee_per_share)}
    with _new_run(out) as target, ThreadPoolExecutor(workers) as workers_pool, ExitStack() as stack:
        if use_existing_history:
            history = _history_file(source / "history.csv")
        else:
            print(f"Fetching {len(symbols)} symbols of daily SIP data.", flush=True)
            history = _history(workers_pool, fetch, symbols, dates, calendar[max(dates)][0], cache)

        books = {}
        no_trade_days = Counter()
        for label, cfg in costs.items():
            (target / label).mkdir()
            for policy, engine in (("filtered", Session), ("unrestricted", UnrestrictedSession)):
                books[label, policy] = Replay(target / label / policy, equity, cfg, stack, engine)

        coverage = stack.enter_context((target / "data-coverage.jsonl").open("w", encoding="utf-8"))
        queued = deque()
        schedule = iter(sessions.items())

        def enqueue():
            item = next(schedule, None)
            if item is None:
                return
            day, (close, prior, members) = item
            daily, missing_history = _snapshot(history, prior, splits, day, members)
            candidates = _intraday_symbols(daily)
            tape = workers_pool.submit(_session_tape, fetch, candidates, close, cache)
            queued.append((day, close, daily, missing_history, len(candidates) - len(REFERENCE), tape))

        for _ in range(workers):
            enqueue()
        processed = excluded_session_count = candidate_days = incomplete_candidate_days = 0
        excluded = {}
        warmup_exclusions = downloaded_bars = 0
        while queued:
            day, close, daily, missing_history, candidates, future = queued.popleft()
            tape = future.result()
            enqueue()
            processed += 1
            candidate_days += candidates
            incomplete_candidate_days += len(tape.candidate_gaps)
            warmup_exclusions += len(missing_history)
            downloaded_bars += tape.downloaded_bars
            _write(coverage, dict(date=str(day), requested_equity_intraday=candidates,
                                  excluded_incomplete_warmup=missing_history,
                                  incomplete_candidate_sessions=tape.candidate_gaps,
                                  incomplete_reference_sessions=tape.reference_gaps,
                                  downloaded_bars=tape.downloaded_bars))
            if tape.reference_gaps:
                excluded_session_count += 1
                excluded[str(day)] = tape.reference_gaps
            else:
                context = load_context(source, day)
                for book in books.values():
                    book.start(day, close, daily, str(day.year), profiles=context)
                for frame in tape.frames:
                    for book in books.values():
                        book.step(frame)
                for key, book in books.items():
                    book.finish()
                    if not book.session.trades:
                        no_trade_days[key, "all"] += 1
                        no_trade_days[key, str(day.year)] += 1
            if processed == len(sessions) or processed % 25 == 0:
                print(f"Processed {processed}/{len(sessions)} sessions, "
                      f"{excluded_session_count} excluded for reference tape gaps.", flush=True)
        if processed == excluded_session_count:
            raise ValueError("No complete session with all twelve reference ETFs")
        files = [p for p in ("membership.csv", "calendar.csv", "splits.csv",
                             *(("history.csv",) if use_existing_history else ()))
                 if (source / p).is_file()]
        result = dict(
            first_requested_session=str(min(sessions)), last_requested_session=str(max(sessions)),
            requested_sessions=len(sessions), excluded_sessions=excluded,
            coverage=dict(requested_symbols=len(symbols), bars_observed=downloaded_bars,
                          equity_candidate_days=candidate_days,
                          incomplete_candidate_days=incomplete_candidate_days,
                          equity_warmup_exclusions=warmup_exclusions),
            data=dict(endpoint=ENDPOINT, feed="sip", adjustment="raw",
                      daily_price_source="caller_supplied" if use_existing_history else "alpaca_sip",
                      daily_ticker_mapping="none", intraday_ticker_mapping="session_asof",
                      corporate_actions="dated_splits" if splits else "no_splits_supplied",
                      complete_case_intraday=True, profile_overlay=(source / "profiles").is_dir(),
                      input_sha256={p: _checksum(source / p) for p in files}),
            costs={})
        for label, cfg in costs.items():
            policies = {}
            for policy in ("filtered", "unrestricted"):
                key = label, policy
                policies[policy] = {
                    segment: dict(metrics.summary(), no_trade_days=no_trade_days[key, segment])
                    for segment, metrics in books[key].segments.items()
                }
            result["costs"][label] = dict(config=asdict(cfg), **policies, differences={
                segment: _paired({policy: segments[segment] for policy, segments in policies.items()})
                for segment in policies["filtered"]
            })
        (target / "comparison.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n",
                                                encoding="utf-8")
    return result


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Input calendar, membership and split files")
    parser.add_argument("--out", type=Path, required=True, help="A new results directory")
    parser.add_argument("--cache", type=Path, help="Optional local cache of historical market data")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent session downloads (1–16)")
    parser.add_argument("--requests-per-minute", type=float, default=185)
    parser.add_argument("--equity", type=float, default=100_000.)
    parser.add_argument("--config", type=Path, help="JSON config shared by both policies")
    parser.add_argument("--use-existing-history", action="store_true", help="Use input history.csv")
    args = parser.parse_args()
    try:
        if not all(os.environ.get(k) for k in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")):
            raise ValueError("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY")
        config = Config(**json.loads(args.config.read_text())) if args.config else Config()
        result = study(args.data, args.out, RequestPacer(args.requests_per_minute).alpaca_fetch(),
                       now=datetime.now(timezone.utc), cache=args.cache, workers=args.workers,
                       equity=args.equity, config=config, use_existing_history=args.use_existing_history)
    except (OSError, ValueError, RuntimeError, ArithmeticError, KeyError, TypeError) as error:
        parser.exit(1, f"Alpaca study: {error}\n")
    base = result["costs"]["base"]
    print(f"Compared {base['filtered']['all']['sessions']} complete sessions at "
          f"{args.out / 'comparison.json'}")


if __name__ == "__main__":
    main()
