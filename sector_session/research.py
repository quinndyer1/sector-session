"""Replay synchronized bars and reconcile net performance to simulated account equity."""
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from datetime import date
import json
from math import isclose, isfinite
import os
from pathlib import Path
import shutil
import tempfile

from .context import load_context
from .data import read_calendar, sessions
from .engine import Config, Session


def _write(stream, obj):
    stream.write(json.dumps(obj, allow_nan=False, separators=(",", ":")) + "\n")


@contextmanager
def _new_run(out):
    """Publish a complete result tree; concurrent runs cannot claim the same destination."""
    out.parent.mkdir(parents=True, exist_ok=True)
    lock = out.with_name(f".{out.name}.lock")
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    staging = None
    try:
        if os.path.lexists(out):
            raise FileExistsError(f"Output already exists: {out}")
        staging = Path(tempfile.mkdtemp(prefix=f".{out.name}-", dir=out.parent))
        yield staging
        if os.path.lexists(out):
            raise FileExistsError(f"Output already exists: {out}")
        staging.rename(out)
    finally:
        if staging and staging.is_dir():
            shutil.rmtree(staging)
        lock.unlink()


def _economics(trade, config):
    slip = config.slippage_bps / 10000
    raw_entry = trade["entry"] / (1 + slip)
    raw_exit = trade["exit"] / (1 - slip)
    gross = trade["shares"] * (raw_exit - raw_entry)
    slippage = trade["shares"] * ((trade["entry"] - raw_entry) + (raw_exit - trade["exit"]))
    net = gross - slippage - trade["fees"]
    if not isclose(net, trade["pnl"], rel_tol=1e-10, abs_tol=1e-7):
        raise ArithmeticError("Trade execution cost reconciliation failed")
    return dict(gross_price_pnl=gross, estimated_slippage=slippage,
                entry_notional=trade["entry"] * trade["shares"])


class Segment:
    def __init__(self, start):
        self.start = self.last = self.peak = start
        self.max_drawdown = 0.
        self.peak_time = self.dd_start = self.dd_end = None
        self.first = self.final = None
        self.day_count = 0
        self.spy_factor = 1.
        self.setups = {}

    def mark(self, equity, stamp):
        if self.peak_time is None or equity > self.peak:
            if equity >= self.peak:
                self.peak = equity
            self.peak_time = stamp
        drawdown = 1 - equity / self.peak
        if drawdown > self.max_drawdown:
            self.max_drawdown = drawdown
            self.dd_start, self.dd_end = self.peak_time, stamp

    def end_day(self, day, equity, benchmark, trades):
        if self.first is None:
            self.first = str(day)
        self.final = str(day)
        self.last = equity
        self.day_count += 1
        self.spy_factor *= 1 + benchmark
        for t in trades:
            stats = self.setups.setdefault(t["setup"], dict(trades=0, wins=0, net_pnl=0.,
                fees=0., gross_price_pnl=0., estimated_slippage=0., entry_notional=0., sum_r=0.))
            stats["trades"] += 1
            stats["wins"] += t["pnl"] > 0
            stats["sum_r"] += t["r_multiple"]
            stats["net_pnl"] += t["pnl"]
            for key in ("fees", "gross_price_pnl", "estimated_slippage", "entry_notional"):
                stats[key] += t[key]

    def summary(self):
        setups = {name: dict(s, mean_net_r=s["sum_r"] / s["trades"],
                             net_return_on_entry_notional=s["net_pnl"] / s["entry_notional"],
                             contribution_to_segment_return=s["net_pnl"] / self.start)
                  for name, s in self.setups.items()}
        return dict(first_session=self.first, last_session=self.final, sessions=self.day_count,
                    starting_equity=self.start, ending_equity=self.last, net_pnl=self.last - self.start,
                    net_return=self.last / self.start - 1,
                    spy_open_to_close_compound_return=self.spy_factor - 1,
                    max_bar_close_drawdown=self.max_drawdown, drawdown_peak_time=self.dd_start,
                    drawdown_trough_time=self.dd_end, trades=sum(s["trades"] for s in setups.values()),
                    wins=sum(s["wins"] for s in setups.values()), fees=sum(s["fees"] for s in setups.values()),
                    estimated_slippage=sum(s["estimated_slippage"] for s in setups.values()), by_setup=setups)


class Replay:
    def __init__(self, directory, equity, config, stack, session_factory=Session):
        self.session_factory = session_factory
        directory.mkdir(exist_ok=True)
        self.config = config
        self.equity = equity
        self.segments = {"all": Segment(equity)}
        self.logs = {name: stack.enter_context((directory / f"{name}.jsonl").open("w", encoding="utf-8"))
                     for name in ("trades", "audit", "sessions", "equity")}

    def start(self, day, close, daily, group=None, profiles=None):
        self.day = day
        self.session = self.session_factory(daily, self.equity, close, self.config, profiles=profiles)
        self.active_segments = [self.segments["all"]]
        if group:
            if group not in self.segments:
                self.segments[group] = Segment(self.equity)
            self.active_segments.append(self.segments[group])
        start = close.replace(hour=9, minute=30, second=0, microsecond=0).isoformat()
        for s in self.active_segments:
            s.mark(self.equity, start)
        self.spy_open = None
        self.spy_last = None

    def step(self, bars):
        self.session.step(bars)
        spy = bars["SPY"]
        if self.spy_open is None:
            self.spy_open = spy.open
        self.spy_last = spy.close
        stamp = spy.end.isoformat()
        for s in self.active_segments:
            s.mark(self.session.equity, stamp)
        _write(self.logs["equity"], dict(end=stamp, equity=self.session.equity,
                                        cash=self.session.cash, positions=len(self.session.positions)))

    def finish(self):
        s = self.session
        if not s.closed or s.positions or s.pending:
            raise ValueError(f"Incomplete replay at {self.day}")
        trades = [dict(t, **_economics(t, self.config)) for t in s.trades]
        total = sum(t["pnl"] for t in trades)
        if not isclose(total, s.equity - self.equity, rel_tol=1e-10, abs_tol=1e-6):
            raise ArithmeticError(f"{self.day}: P&L does not reconcile to the account")
        benchmark = self.spy_last / self.spy_open - 1
        for segment in self.active_segments:
            segment.end_day(self.day, s.equity, benchmark, trades)
        _write(self.logs["sessions"], dict(date=str(self.day), opening_equity=self.equity,
               closing_equity=s.equity, net_return=s.equity / self.equity - 1, net_pnl=total,
               trades=len(trades), spy_open_to_close_return=benchmark, active_sectors=sorted(s.active),
               daily_loss_halt=s.halted))
        for name, records in (("audit", s.audit), ("trades", trades)):
            for record in records:
                _write(self.logs[name], dict(record, date=str(self.day)))
        self.equity = s.equity


def run(data: Path, out: Path, equity: float, config: Config, holdout: date | None = None, *, stress=True):
    """Publish reports after successful completion. Cut date is inclusive for the holdout."""
    data, out = Path(data), Path(out)
    if not isfinite(equity) or equity <= 0:
        raise ValueError("Opening equity must be positive and finite")
    calendar = read_calendar(data)
    if not calendar or (holdout is not None and not (min(calendar) < holdout <= max(calendar))):
        raise ValueError("Need replay sessions and, for a holdout, at least one session on each side")
    with _new_run(out) as target:
        with ExitStack() as stack:
            base = Replay(target, equity, config, stack)
            stressed = None
            for day, close, daily, bars in sessions(data):
                holdout_day = holdout is not None and day >= holdout
                group = ("holdout" if holdout_day else "development") if holdout else None
                profiles = load_context(data, day)
                base.start(day, close, daily, group, profiles)
                branches = [base]
                if holdout_day and stress:
                    if stressed is None:
                        costly = replace(config, slippage_bps=config.slippage_bps * 2,
                                         fee_per_share=config.fee_per_share * 2)
                        stressed = Replay(target / "holdout_double_cost", base.equity, costly, stack)
                    stressed.start(day, close, daily, profiles=profiles)
                    branches.append(stressed)
                for batch in bars:
                    for replay in branches:
                        replay.step(batch)
                for replay in branches:
                    replay.finish()
            summary = dict(config=asdict(config), holdout_start=str(holdout) if holdout else None,
                           segments={k: v.summary() for k, v in base.segments.items()})
            if stressed:
                summary["holdout_double_cost"] = dict(config=asdict(stressed.config),
                                                     metrics=stressed.segments["all"].summary())
        with (target / "summary.json").open("w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2, allow_nan=False)
            f.write("\n")
    return summary
