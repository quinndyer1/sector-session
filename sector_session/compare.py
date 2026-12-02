"""Measure the incremental effect of the morning sector screen on a fixed holdout."""
import argparse
from contextlib import ExitStack
from dataclasses import asdict
from datetime import date
import json
from math import isfinite
from pathlib import Path

from .context import load_context
from .data import batches, load_snapshot, read_calendar
from .engine import Config, Session
from .research import Replay, _new_run
from .strategy import SECTORS


class UnrestrictedSession(Session):
    def _active_sectors(self, liquid):
        # Require the same 10:15 observation opportunity; missing quotes stay missing.
        return set(SECTORS).intersection(liquid)


def compare(data: Path, out: Path, holdout: date, equity=100000., config=Config()):
    """Replay both policies on the same observed batches, with independent cash books."""
    data, out = Path(data), Path(out)
    if not isfinite(equity) or equity <= 0:
        raise ValueError("Starting equity must be positive and finite")
    calendar = read_calendar(data)
    if holdout not in calendar:
        raise ValueError("Holdout start must be an enabled exchange session")
    with _new_run(out) as staging:
        with ExitStack() as stack:
            runs = dict(
                filtered=Replay(staging / "filtered", equity, config, stack),
                unrestricted=Replay(staging / "unrestricted", equity, config, stack,
                                    session_factory=UnrestrictedSession))
            no_trades = dict.fromkeys(runs, 0)
            for day, close in calendar.items():
                if day < holdout:
                    continue
                daily = load_snapshot(data, day)
                context = load_context(data, day)
                for run in runs.values():
                    run.start(day, close, daily, profiles=context)
                for frame in batches(data, day, close, daily):
                    for run in runs.values():
                        run.step(frame)
                for name, run in runs.items():
                    run.finish()
                    no_trades[name] += not run.session.trades
            metrics = {}
            for name, run in runs.items():
                summary = run.segments["all"].summary()
                metrics[name] = {key: summary[key] for key in
                                 ("first_session", "last_session", "sessions", "starting_equity",
                                  "ending_equity", "trades", "net_pnl", "net_return",
                                  "max_bar_close_drawdown")}
                metrics[name]["no_trade_days"] = no_trades[name]
                metrics[name]["no_trade_day_fraction"] = no_trades[name] / summary["sessions"]
        difference = {key: metrics["filtered"][key] - metrics["unrestricted"][key] for key in
                      ("ending_equity", "trades", "net_pnl", "net_return",
                       "max_bar_close_drawdown", "no_trade_days", "no_trade_day_fraction")}
        result = dict(holdout_start=holdout.isoformat(), config=asdict(config), **metrics,
                      filtered_minus_unrestricted=difference)
        (staging / "comparison.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n",
                                                encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--holdout", required=True, type=date.fromisoformat)
    parser.add_argument("--equity", type=float, default=100000.)
    parser.add_argument("--config", type=Path, help="Shared JSON Config overrides")
    args = parser.parse_args()
    cfg = Config(**json.loads(args.config.read_text())) if args.config else Config()
    print(json.dumps(compare(args.data, args.out, args.holdout, args.equity, cfg), indent=2))


if __name__ == "__main__":
    main()
