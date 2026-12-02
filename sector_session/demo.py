"""Generate deterministic artificial market data covering targets, stops, and an early close."""
import argparse
import csv
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .data import prepare
from .strategy import NY, SECTORS, STEP


def write_csv(path, columns, records):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns.split(","))
        writer.writerows(records)


def make_demo(root):
    """Write a self-contained fixture. Refuse to overwrite existing data."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError(f"Choose an empty demo directory: {root}")
    (root / "bars").mkdir()
    start = date(2024, 11, 26)
    day = start
    warmup = []
    while len(warmup) < 90:
        day -= timedelta(days=1)
        if day.weekday() < 5 and day != date(2024, 9, 2):
            warmup.append(day)
    replay = [start, date(2024, 11, 27), date(2024, 11, 29)]
    calendar = sorted(warmup) + replay
    write_csv(root / "calendar.csv", "date,close,replay",
              ((d, "13:00" if d == replay[-1] else "16:00", int(d in replay)) for d in calendar))
    metadata = {s: ("etf", "" if s == "SPY" else s, 0) for s in ("SPY", *SECTORS)}
    for prefix, sector in (("A", "XLK"), ("B", "XLE")):
        for i in range(24):
            metadata[f"DEMO{prefix}{i:02}"] = "common", sector, 5_000_000_000
    write_csv(root / "membership.csv", "date,symbol,kind,sector,cap",
              ((calendar[0], s, *data) for s, data in metadata.items()))
    hist = []
    prev = {}
    for index, d in enumerate(sorted(warmup)):
        for n, (s, (kind, sector, _)) in enumerate(metadata.items()):
            daily_gain = .005 if kind == "common" else .003 if sector in {"XLE", "XLK"} else .0002
            price = round((25 + n / 2) * (1 + daily_gain) ** index, 4)
            prev[s] = price
            hist.append((d, s, price, 1_200_000))
    for day_number, d in enumerate(replay):
        last_price = dict(prev)
        volume_sum = dict.fromkeys(metadata, 0)
        count = 42 if d == replay[-1] else 78
        stamp = datetime.combine(d, time(9, 30), NY)
        contents = []
        for i in range(count):
            stamp += STEP
            for s, (kind, sector, _) in metadata.items():
                base = prev[s]
                if kind == "etf":
                    growth = .006 if sector in {"XLE", "XLK"} else .0008
                    fraction = growth + .00001 * i
                else:
                    fraction = .01 + .00010 * min(i, 8)
                activity = 16_000
                leading = s in {"DEMOA00", "DEMOB00"}
                if leading and i >= 10:
                    winner = (s == "DEMOA00") == (day_number != 1)
                    fraction = .016 if i == 10 else .045 if winner else -.01
                    activity = 48_000 if i == 10 else 16_000
                close = round(base * (1 + fraction), 4)
                opened = last_price[s] if i else round(close - .03, 4)
                high, low = round(max(opened, close) + .025, 4), round(min(opened, close) - .025, 4)
                contents.append((s, stamp.isoformat(), opened, high, low, close, activity,
                                 int(activity * (.72 if i == 10 else .52))))
                last_price[s] = close
                volume_sum[s] += activity
        write_csv(root / "bars" / f"{d}.csv", "symbol,end,open,high,low,close,volume,buy_volume", contents)
        for s, p in last_price.items():
            hist.append((d, s, p, volume_sum[s]))
        prev = last_price
    write_csv(root / "history.csv", "date,symbol,close,volume", hist)
    return prepare(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    print(f"Created {make_demo(args.out)} synthetic sessions at {args.out}")


if __name__ == "__main__":
    main()
