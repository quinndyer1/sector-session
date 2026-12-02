"""Download or follow Alpaca consolidated stock bars using the session snapshot."""
import argparse
import csv
from datetime import date, datetime, time as clock_time, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .data import load_snapshot, parse_bar, read_calendar
from .strategy import NY, STEP

ENDPOINT = "https://data.alpaca.markets/v2/stocks/bars"
FIELDS = ("symbol", "end", "open", "high", "low", "close", "volume")
MAX_LIVE_AGE = 75
SETTLE_SECONDS = 5


class NoRedirect(HTTPRedirectHandler):
    """Keep credential headers restricted to the pinned provider origin."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_delay(headers, attempt):
    retry = headers.get("Retry-After")
    if retry:
        try:
            return max(0, float(retry))
        except ValueError:
            return max(0, parsedate_to_datetime(retry).timestamp() - time.time())
    if headers.get("X-RateLimit-Reset"):
        return max(1, float(headers["X-RateLimit-Reset"]) - time.time() + 1)
    return 2 ** attempt


class Alpaca:
    def __init__(self):
        self.headers = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
                        "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}
        self.client = build_opener(NoRedirect())

    def __call__(self, params):
        request = Request(ENDPOINT + "?" + urlencode(params), headers=self.headers)
        for attempt in range(5):
            try:
                with self.client.open(request, timeout=20) as response:
                    return json.load(response)
            except HTTPError as error:
                if error.code not in (429, 500, 502, 503, 504) or attempt == 4:
                    detail = ""
                    try:
                        body = json.loads(error.read(4096))
                        message = body.get("message", "") if isinstance(body, dict) else ""
                        if isinstance(message, str):
                            for value in self.headers.values():
                                if value:
                                    message = message.replace(value, "[redacted]")
                            detail = " " + " ".join(message.split())[:300] if message else ""
                    except (ValueError, OSError):
                        pass
                    raise RuntimeError(f"Market-data provider HTTP {error.code}.{detail}") from None
                wait = retry_delay(error.headers, attempt)
                if wait > 120:
                    raise RuntimeError(f"Provider requested a {wait:.0f}s delay; retry later")
            except (URLError, TimeoutError) as error:
                if attempt == 4:
                    raise RuntimeError("Market-data request failed after five attempts") from error
                wait = 2 ** attempt
            time.sleep(wait)


def utc_stamp(stamp):
    return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def frames(fetch, symbols, start, end):
    """Fetch bars in [start,end), validate each symbol page, then order by end."""
    symbols = sorted(symbols)
    grouped = {}
    for i in range(0, len(symbols), 100):
        chunk = symbols[i:i+100]
        params = dict(symbols=",".join(chunk), timeframe="5Min", feed="sip",
                      adjustment="raw", asof=start.astimezone(NY).date().isoformat(),
                      start=utc_stamp(start), end=utc_stamp(end - timedelta(microseconds=1)),
                      limit=10000, sort="asc")
        tokens = set()
        while True:
            page = fetch(dict(params))
            table = page.get("bars")
            if not isinstance(table, dict):
                raise ValueError("Expected a symbol-to-bars map in provider response")
            for symbol, items in table.items():
                if symbol not in chunk:
                    raise ValueError(f"Unexpected provider symbol {symbol}")
                for data in items:
                    begin = datetime.fromisoformat(data["t"])
                    if begin.utcoffset() is None or not start <= begin < end:
                        raise ValueError(f"Bar {symbol} outside requested window")
                    stamp = (begin + STEP).astimezone(NY)
                    row = dict(symbol=symbol, end=stamp.isoformat(), open=data["o"],
                               high=data["h"], low=data["l"], close=data["c"], volume=data["v"])
                    parse_bar(row)
                    batch = grouped.setdefault(stamp, {})
                    if symbol in batch:
                        raise ValueError(f"Duplicate provider bar {symbol} at {stamp}")
                    batch[symbol] = row
            token = page.get("next_page_token")
            if not token:
                break
            if token in tokens:
                raise ValueError("Repeated provider page token")
            tokens.add(token)
            params["page_token"] = token
    stamp = start + STEP
    while stamp <= end:
        batch = grouped.get(stamp, {})
        if "SPY" not in batch:
            raise ValueError(f"Missing SPY bar at {stamp}; session incomplete")
        yield [batch[s] for s in sorted(batch)]
        stamp += STEP


def download(fetch, symbols, start, close, path, now):
    if now < close + timedelta(seconds=SETTLE_SECONDS):
        raise ValueError("Historical download requires a completed session")
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", newline="", encoding="utf-8",
                                         dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            writer = csv.DictWriter(stream, FIELDS)
            writer.writeheader()
            for batch in frames(fetch, symbols, start, close):
                writer.writerows(batch)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def wall_clock():
    return datetime.now(NY)


def live(fetch, symbols, start, close, *, now=wall_clock, sleep=time.sleep):
    if now().astimezone(NY).date() != start.date():
        raise ValueError("Live feed date must be today's exchange date")
    end = start + STEP
    while end <= close:
        wait = (end - now()).total_seconds() + SETTLE_SECONDS
        if wait > 0:
            sleep(wait)
        if (now() - end).total_seconds() > MAX_LIVE_AGE:
            raise ValueError(f"Stale live bar {end}; restart in replay mode for this session")
        batch, = frames(fetch, symbols, end - STEP, end)
        if (now() - end).total_seconds() > MAX_LIVE_AGE:
            raise ValueError(f"Provider delivery missed {MAX_LIVE_AGE}s deadline at {end}")
        yield batch
        end += STEP


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("download", "live"))
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    args = parser.parse_args()
    try:
        calendar = read_calendar(args.data)
        if args.date not in calendar:
            raise ValueError(f"{args.date} is absent from enabled calendar sessions")
        symbols = load_snapshot(args.data, args.date)
        start = datetime.combine(args.date, clock_time(9, 30), NY)
        stop = calendar[args.date]
        client = Alpaca()
        if args.mode == "live":
            for batch in live(client, symbols, start, stop):
                print(json.dumps(batch, allow_nan=False, separators=(",", ":")), flush=True)
        else:
            path = args.data / "bars" / f"{args.date}.csv"
            download(client, symbols, start, stop, path, wall_clock())
            print(path)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(1, f"feed: {error}\n")


if __name__ == "__main__":
    main()
