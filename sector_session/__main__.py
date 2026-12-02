"""Command line entry point for screening, research, and local paper execution."""
import argparse
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

from .context import load_context
from .data import batches, load_snapshot, read_calendar
from .engine import Config
from .paper import PaperSession, encode, pack
from .strategy import shortlist


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    screen = sub.add_parser("screen", help="Print prior-close sector decisions")
    stream = sub.add_parser("stream", help="Convert one archived CSV session to paper input")
    paper = sub.add_parser("paper", help="Process newline-delimited bar arrays from stdin")
    report = sub.add_parser("backtest", help="Replay data and save evidence")
    export = sub.add_parser("events", help="Read all committed paper decisions")
    export.add_argument("--journal", type=Path, required=True)
    for cmd in (screen, stream, paper, report):
        cmd.add_argument("--data", type=Path, required=True)
    for cmd in (screen, stream, paper):
        cmd.add_argument("--date", type=date.fromisoformat, required=True)
    for cmd in (paper, report):
        cmd.add_argument("--equity", type=float, default=100000.0)
        cmd.add_argument("--config", type=Path, help="JSON overrides for engine.Config")
    paper.add_argument("--journal", type=Path, required=True)
    report.add_argument("--out", type=Path, required=True)
    report.add_argument("--holdout", type=date.fromisoformat, help="First evaluation session, inclusively")
    args = p.parse_args()
    if args.command == "events":
        with sqlite3.connect(args.journal.resolve().as_uri() + "?mode=ro", uri=True) as db:
            for payload, in db.execute("SELECT payload FROM events ORDER BY id"):
                print(payload)
        return 0
    config = Config(**json.loads(args.config.read_text())) if getattr(args, "config", None) else Config()
    if args.command == "backtest":
        from .research import run
        run(args.data, args.out, args.equity, config, args.holdout)
        print(args.out)
        return 0
    calendar = read_calendar(args.data)
    if args.date not in calendar:
        raise ValueError("Requested date is not a selected trading session")
    close = calendar[args.date]
    daily = load_snapshot(args.data, args.date)
    if args.command == "screen":
        sectors, audit = shortlist(daily)
        print(json.dumps(dict(date=str(args.date), sectors=sorted(sectors), evidence=audit), indent=2))
    elif args.command == "stream":
        for frame in batches(args.data, args.date, close, daily):
            print(pack(frame), flush=True)
    else:
        book = PaperSession(args.journal, daily, args.equity, close, config, profiles=load_context(args.data, args.date))
        try:
            for line in sys.stdin:
                for event in book.accept(json.loads(line)):
                    print(encode(event), flush=True)
            s = book.session
            print(f"Paper session closed={s.closed} equity={s.equity:.2f} trades={len(s.trades)}",
                  file=sys.stderr)
            return 0 if s.closed else 2
        finally:
            book.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as error:
        sys.exit(str(error))
