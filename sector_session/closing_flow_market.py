"""Read historical Alpaca SIP data for the closing-flow experiment."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from csv import DictWriter
from datetime import date, datetime, time, timedelta
import gzip
import json
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sector_session.broker import DATA, PaperAPI
from sector_session.feed import Alpaca, utc_stamp

NY = ZoneInfo("America/New_York")
UNDERLYINGS = {"AXTI", "BMNR", "MSTR", "AAOI", "IREN", "TSLA", "NVDA", "COIN", "AMD"}
ROUTES = {"AXTX", "BMNU", "BMNZ", "MSTU", "MSTZ", "AAOX", "IRE", "IREZ", "TSLL", "TSLS",
          "NVDL", "NVDS", "CONL", "CONI", "AMDL", "AMDS", "TSLQ", "NVD", "TSL", "TSLR", "TSDD"}
FIRST = date(2022, 6, 1)
LAST = date(2026, 12, 3)
FOCUS = {"AXTX", "BMNU", "BMNZ", "MSTU", "MSTZ", "AAOX", "IRE", "IREZ"}
QUOTE_START = date(2024, 9, 18)
PER_MINUTE = 181


class Download:
    def __init__(self):
        self.feed = Alpaca()
        self.paper = PaperAPI()
        self.lock = Lock()
        self.next = 0.

    def pace(self):
        with self.lock:
            start = monotonic()
            if self.next > start:
                sleep(self.next - start)
            self.next = monotonic() + 60 / PER_MINUTE

    def page(self, resource, params):
        self.pace()
        if resource == "bars":
            return self.feed(params)
        for retry in range(4):
            try:
                return self.paper._request(DATA, "GET", "/stocks/quotes?" + urlencode(params))
            except RuntimeError as e:
                if retry == 3 or "HTTP 4" in str(e) and "HTTP 429" not in str(e):
                    raise
                sleep(2 ** retry)
                self.pace()

    def pages(self, resource, params):
        query = dict(params, limit=10000, feed="sip", sort="asc", asof="-")
        tokens = set()
        while True:
            page = self.page(resource, query)
            entries = page.get(resource)
            if not isinstance(entries, dict):
                raise ValueError(f"Alpaca did not return a dictionary of {resource}")
            for symbol, rows in entries.items():
                for row in rows:
                    yield symbol, row
            token = page.get("next_page_token")
            if not token:
                break
            if token in tokens:
                raise ValueError("Alpaca repeated a pagination token")
            tokens.add(token)
            query["page_token"] = token


def local_at(d, hh, mm, ss=0):
    return datetime.combine(d, time(hh, mm, ss), NY)


def write_csv(path, columns, rows):
    with gzip.open(path, "wt", encoding="utf-8", newline="") as stream:
        writer = DictWriter(stream, columns, lineterminator="\n")
        writer.writeheader()
        return sum(1 for row in rows if writer.writerow(row) is not None)


def daily(client, symbols):
    # Alpaca applies price and inverse share-count adjustments consistently.
    params = dict(
        symbols=",".join(symbols), timeframe="1Day", adjustment="split",
        start=utc_stamp(local_at(FIRST, 0, 0)),
        end=utc_stamp(local_at(LAST + timedelta(days=1), 0, 0) - timedelta(microseconds=1)),
    )
    for symbol, bar in client.pages("bars", params):
        d = datetime.fromisoformat(bar["t"]).astimezone(NY).date()
        if FIRST <= d <= LAST:
            yield dict(symbol=symbol, date=d, open=bar["o"], close=bar["c"], volume=bar["v"])


def minutes(client, symbols, cal):
    d = date.fromisoformat(cal["date"])
    # Every day has the same 15:30 signal. Early closes remain out of this tape.
    params = dict(
        symbols=",".join(symbols), timeframe="1Min", adjustment="split",
        start=utc_stamp(local_at(d, 15, 28)),
        end=utc_stamp(local_at(d, 16, 0) - timedelta(microseconds=1)),
    )
    return [
        dict(symbol=symbol, date=d, timestamp=bar["t"], open=bar["o"], high=bar["h"],
             low=bar["l"], close=bar["c"], volume=bar["v"], vwap=bar.get("vw"),
             trades=bar.get("n"))
        for symbol, bar in client.pages("bars", params)
    ]


def quotes(client, day, slot):
    d = date.fromisoformat(day["date"])
    times = {"entry": ((15, 29, 30), (15, 30, 5)), "exit": ((15, 59, 15), (15, 59, 55))}
    start, end = times[slot]
    target = local_at(d, 15, 30) if slot == "entry" else local_at(d, 15, 59, 45)
    params = dict(
        symbols=",".join(sorted(FOCUS)), start=utc_stamp(local_at(d, *start)),
        end=utc_stamp(local_at(d, *end)),
    )
    last_before, first_after = {}, {}
    for symbol, row in client.pages("quotes", params):
        when = datetime.fromisoformat(row["t"]).astimezone(NY)
        if (row["bp"] <= 0 or row["ap"] < row["bp"] or row["bs"] <= 0 or row["as"] <= 0
                or when.date() != d):
            continue
        latest = when <= target
        found = last_before if latest else first_after
        previous = found.get(symbol)
        if previous is None or (when > previous[0] if latest else when < previous[0]):
            found[symbol] = (when, row)
    return [
        dict(symbol=symbol, date=d, slot=slot, side_of_cutoff=label, timestamp=q["t"],
             bid=q["bp"], ask=q["ap"], bid_size=q["bs"], ask_size=q["as"])
        for label, found in (("before", last_before), ("after", first_after))
        for symbol, (_, q) in found.items()
    ]


def run(out, work):
    out.mkdir(exist_ok=False, parents=True)
    client = Download()
    sessions = client.paper.request("GET", "/calendar?" + urlencode(
        dict(start=FIRST, end=LAST),
    ))
    regular = [r for r in sessions if r["open"] == "09:30" and r["close"] == "16:00"]
    if not regular or regular[-1]["date"] != str(LAST):
        raise ValueError("Alpaca calendar missing study cutoff")
    (out / "calendar.json").write_text(json.dumps(sessions) + "\n")
    daily_fields = ("symbol", "date", "open", "close", "volume")
    minute_fields = ("symbol", "date", "timestamp", "open", "high", "low", "close",
                     "volume", "vwap", "trades")
    quote_fields = ("symbol", "date", "slot", "side_of_cutoff", "timestamp",
                    "bid", "ask", "bid_size", "ask_size")
    status = {"first": str(FIRST), "last": str(LAST), "regular_sessions": len(regular),
              "work": work, "feed": "sip", "adjustment_bars": "split", "rows": {}}
    if work == "bars":
        symbols = sorted(UNDERLYINGS | ROUTES)
        status["rows"]["daily"] = write_csv(out / "daily.csv.gz", daily_fields, daily(client, symbols))
        counts = Counter()
        def flat_rows(executor):
            for i, rows in enumerate(executor.map(lambda d: minutes(client, symbols, d), regular), 1):
                counts.update(r["symbol"] for r in rows)
                yield from rows
                if i % 125 == 0 or i == len(regular):
                    print(f"Prepared {i} of {len(regular)} closing windows", flush=True)
        with ThreadPoolExecutor(max_workers=8) as pool:
            status["rows"]["minutes"] = write_csv(out / "minutes.csv.gz", minute_fields, flat_rows(pool))
        status["per_symbol_minutes"] = dict(sorted(counts.items()))
    else:
        queries = [(r, slot) for r in regular if r["date"] >= str(QUOTE_START) for slot in ("entry", "exit")]
        def flatten(executor):
            for i, rows in enumerate(executor.map(lambda x: quotes(client, *x), queries), 1):
                yield from rows
                if i % 175 == 0 or i == len(queries):
                    print(f"Prepared {i} of {len(queries)} quote windows", flush=True)
        with ThreadPoolExecutor(max_workers=8) as pool:
            status["rows"]["quotes"] = write_csv(out / "quotes.csv.gz", quote_fields, flatten(pool))
    (out / "market_manifest.json").write_text(json.dumps(status,indent=2) + "\n")
    print(json.dumps(status,sort_keys=True),flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--work", choices=("bars", "quotes"), required=True)
    args = p.parse_args()
    run(args.out, args.work)
