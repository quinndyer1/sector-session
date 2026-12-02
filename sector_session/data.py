"""Point-in-time CSV preparation and chronological regular-session replay."""
import argparse
import csv
import math
import os
import tempfile
from bisect import bisect_right
from dataclasses import asdict, fields
from datetime import date, datetime, time, timedelta
from itertools import groupby
from pathlib import Path

from .context import with_footprint
from .strategy import Bar, Daily, NY, SECTORS, STEP

REFERENCE = {"SPY", *SECTORS}
SNAP_FIELDS = tuple(f.name for f in fields(Daily))


def rows(path, required):
    with Path(path).open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        names = reader.fieldnames or []
        if len(names) != len(set(names)) or set(required) - set(names):
            raise ValueError(f"{path}: expected unique columns including {required}")
        for row in reader:
            if None in row or any(v is None for v in row.values()):
                raise ValueError(f"{path}:{reader.line_num}: malformed row")
            yield row


def number(value, *, minimum=None):
    x = float(value)
    if not math.isfinite(x) or (minimum is not None and x < minimum):
        raise ValueError(f"Invalid numeric value: {value!r}")
    return x


def positive(value):
    x = number(value)
    if x <= 0:
        raise ValueError(f"Expected positive value, got {value!r}")
    return x


def symbol(value):
    if not isinstance(value, str) or not value or value != value.strip().upper():
        raise ValueError(f"Invalid uppercase market symbol {value!r}")
    return value


def calendar_rows(root):
    result = {}
    for r in rows(root / "calendar.csv", ("date", "close")):
        day = date.fromisoformat(r["date"])
        close = time.fromisoformat(r["close"])
        flag = r.get("replay", "1")
        if (day in result or day.weekday() >= 5 or close.tzinfo is not None
                or not time(9, 45) <= close <= time(16) or close.minute % 5
                or close.second or close.microsecond or flag not in {"0", "1"}):
            raise ValueError(f"Invalid calendar row for {day}")
        result[day] = datetime.combine(day, close, NY), flag == "1"
    if not result:
        raise ValueError("Empty calendar")
    return dict(sorted(result.items()))


def read_calendar(dir: Path) -> dict[date, datetime]:
    """Session dates and official closes for replay rows."""
    return {d: close for d, (close, selected) in calendar_rows(Path(dir)).items() if selected}


def validate_security(sym, kind, sector):
    symbol(sym)
    if sym in REFERENCE and kind != "etf":
        raise ValueError(f"{sym} must have kind etf")
    if kind not in {"etf", "common", "reit"} or (kind != "etf" and sector not in SECTORS):
        raise ValueError(f"Invalid security type or sector for {sym}")


def load_snapshot(dir: Path, day: date) -> dict[str, Daily]:
    root = Path(dir)
    result = {}
    asofs = set()
    for r in rows(root / "snapshots" / f"{day}.csv", ("asof", *SNAP_FIELDS)):
        sym = r["symbol"]
        validate_security(sym, r["kind"], r["sector"])
        asofs.add(date.fromisoformat(r["asof"]))
        if sym in result:
            raise ValueError(f"Duplicate snapshot row for {sym}")
        values = {k: number(r[k]) for k in SNAP_FIELDS[3:]}
        if (min(values[k] for k in ("close", "sma50", "ema8", "ema21")) <= 0
                or min(values["cap"], values["adv90"]) < 0
                or min(values["ret5"], values["ret20"]) <= -1):
            raise ValueError(f"Invalid daily values for {sym}")
        result[sym] = Daily(sym, r["sector"], r["kind"], **values)
    previous = [d for d in calendar_rows(root) if d < day]
    if not previous or asofs != {previous[-1]} or REFERENCE - result.keys():
        raise ValueError(f"{day}: snapshot must cover all reference ETFs as of the prior session")
    return result


def parse_bar(r: dict) -> Bar:
    sym = symbol(r["symbol"])
    stamp = datetime.fromisoformat(r["end"])
    if stamp.utcoffset() is None:
        raise ValueError("Bar timestamp must include UTC offset")
    stamp = stamp.astimezone(NY)
    if stamp.minute % 5 or stamp.second or stamp.microsecond or not time(9, 30) < stamp.time() <= time(16):
        raise ValueError(f"Invalid regular-session five-minute end {stamp}")
    o, h, l, c = (positive(r[k]) for k in ("open", "high", "low", "close"))
    volume = number(r["volume"], minimum=0)
    buy = r.get("buy_volume")
    buy = None if buy in ("", None) else number(buy, minimum=0)
    if l > min(o, c) or max(o, c) > h or (buy is not None and buy > volume):
        raise ValueError(f"Inconsistent OHLC or volume for {sym} at {stamp}")
    return with_footprint(Bar(sym, stamp, o, h, l, c, volume, buy), r)


def batches(root, day, close, daily):
    path = root / "bars" / f"{day}.csv"
    stream = (parse_bar(r) for r in rows(path, ("symbol", "end", "open", "high", "low", "close", "volume")))
    expected = datetime.combine(day, time(9, 35), NY)
    for stamp, group in groupby(stream, key=lambda b: b.end):
        if stamp != expected or stamp > close:
            raise ValueError(f"{path}: expected batch {expected}, got {stamp}")
        frame = {}
        for bar in group:
            if bar.symbol in frame or bar.symbol not in daily:
                raise ValueError(f"{stamp}: duplicate or unsnapshotted symbol {bar.symbol}")
            frame[bar.symbol] = bar
        if "SPY" not in frame:
            raise ValueError(f"Missing SPY at {stamp}")
        yield frame
        expected += STEP
    if expected != close + STEP:
        raise ValueError(f"{path}: truncated session, expected {expected}")


def sessions(dir: Path):
    """Iterate dated snapshot, close, and lazily validated completed bars."""
    root = Path(dir)
    for day, close in read_calendar(root).items():
        daily = load_snapshot(root, day)
        yield day, close, daily, batches(root, day, close, daily)


def ema(prices, n):
    value = sum(prices[:n]) / n
    for price in prices[n:]:
        value += 2 / (n + 1) * (price - value)
    return value


def adjusted_window(history, days, splits, day, sym):
    """Convert raw prints to trade-day share units with only known splits."""
    multiplier = splits.get((day, sym), 1.0)
    prices = []
    volumes = []
    for d in reversed(days):
        if (d, sym) not in history:
            raise ValueError(f"{sym}: missing mandatory daily price/volume for {d}")
        price, vol = history[d, sym]
        prices.append(price / multiplier)
        volumes.append(vol * multiplier)
        multiplier *= splits.get((d, sym), 1.0)
    return list(reversed(prices)), volumes


def prepare(dir: Path):
    root = Path(dir)
    calendar = calendar_rows(root)
    dates = list(calendar)
    members = {}
    history = {}
    splits = {}
    for r in rows(root / "membership.csv", ("date", "symbol", "sector", "kind", "cap")):
        d = date.fromisoformat(r["date"])
        sym, kind, sector = r["symbol"], r["kind"], r["sector"]
        validate_security(sym, kind, sector)
        cap = number(r["cap"], minimum=0)
        if sym in members.setdefault(d, {}):
            raise ValueError(f"Duplicate metadata {d} {sym}")
        members[d][sym] = (sector, kind, cap)
    member_dates = sorted(members)
    for r in rows(root / "history.csv", ("date", "symbol", "close", "volume")):
        key = date.fromisoformat(r["date"]), symbol(r["symbol"])
        if key in history:
            raise ValueError(f"Duplicate history {key}")
        history[key] = positive(r["close"]), number(r["volume"], minimum=0)
    if (root / "splits.csv").is_file():
        for r in rows(root / "splits.csv", ("date", "symbol", "ratio")):
            key = date.fromisoformat(r["date"]), symbol(r["symbol"])
            if key in splits:
                raise ValueError(f"Duplicate split {key}")
            splits[key] = positive(r["ratio"])
    out = root / "snapshots"
    out.mkdir(exist_ok=True)
    count = 0
    for i, (day, (_, enabled)) in enumerate(calendar.items()):
        if not enabled:
            continue
        prior = dates[max(0, i - 90):i]
        if len(prior) < 90:
            raise ValueError(f"{day}: provide 90 prior sessions in calendar.csv with replay=0 for warmup")
        idx = bisect_right(member_dates, prior[-1]) - 1
        if idx < 0 or REFERENCE - members[member_dates[idx]].keys():
            raise ValueError(f"{day}: prior membership snapshot missing universe or reference ETFs")
        payload = []
        for sym, (sector, kind, cap) in sorted(members[member_dates[idx]].items()):
            prices, volumes = adjusted_window(history, prior, splits, day, sym)
            c = prices[-1]
            snap = Daily(sym, sector, kind, c, cap, sum(volumes) / 90, c / prices[-6] - 1,
                         c / prices[-21] - 1, sum(prices[-50:]) / 50, ema(prices, 8), ema(prices, 21))
            payload.append({"asof": prior[-1], **asdict(snap)})
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=out, delete=False) as stream:
            tmp = Path(stream.name)
            try:
                writer = csv.DictWriter(stream, ("asof", *SNAP_FIELDS))
                writer.writeheader()
                writer.writerows(payload)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        os.replace(tmp, out / f"{day}.csv")
        count += 1
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    print(f"Prepared {prepare(args.data)} prior-close snapshots")


if __name__ == "__main__":
    main()
