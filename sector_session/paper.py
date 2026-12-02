"""Crash-recoverable forward paper sessions built from immutable bar batches."""
import hashlib
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

from .data import parse_bar
from .engine import Config, Session


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def unpack(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("Each input line must contain a nonempty JSON array of completed bars")
    frame = {}
    for row in rows:
        b = parse_bar(row)
        if b.symbol in frame:
            raise ValueError(f"Duplicate symbol {b.symbol}")
        frame[b.symbol] = b
    return frame


def pack(frame):
    return encode([dict(asdict(b), end=b.end.isoformat()) for _, b in sorted(frame.items())])


class PaperSession:
    """One SQLite journal per day. Transactions own both the bars and decisions.

    Replaying identical input is harmless. An overlapping writer with stale
    in-memory state must reopen the journal before it can advance the session.
    """
    def __init__(self, path: Path, daily, equity, close, config=Config(), *, profiles=None):
        self.session = Session(daily, equity, close, config, profiles=profiles)
        code = hashlib.sha256()
        for name in ("engine.py", "strategy.py", "data.py", "paper.py", "context.py"):
            code.update(Path(__file__).with_name(name).read_bytes())
        settings = encode({"code": code.hexdigest(), "close": close.isoformat(),
                           "profiles": None if profiles is None else [asdict(p) for _, p in sorted(profiles.items())],
                           "equity": float(equity), "config": asdict(config),
                           "universe": [asdict(x) for _, x in sorted(daily.items())]})
        fingerprint = hashlib.sha256(settings.encode()).hexdigest()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        try:
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS manifest (id INTEGER PRIMARY KEY CHECK(id=1), hash TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS batches (stamp TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
            """)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                manifest = self.db.execute("SELECT hash FROM manifest").fetchone()
                if manifest is None:
                    self.db.execute("INSERT INTO manifest VALUES(1,?)", (fingerprint,))
                    self._events(self.session.audit)
                elif manifest != (fingerprint,):
                    raise ValueError("Journal belongs to a different snapshot, engine, or configuration")
                for payload, in self.db.execute("SELECT payload FROM batches ORDER BY stamp"):
                    self.session.step(unpack(json.loads(payload)))
        except BaseException:
            self.db.close()
            raise

    def _events(self, events):
        self.db.executemany("INSERT INTO events(payload) VALUES(?)",
                            [(encode(event),) for event in events])

    def accept(self, rows):
        frame = unpack(rows)
        payload = pack(frame)
        stamp = next(iter(frame.values())).end.isoformat()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.db.execute("SELECT payload FROM batches WHERE stamp=?", (stamp,)).fetchone()
            if previous:
                if previous[0] != payload:
                    raise ValueError(f"Conflicting revision for completed batch {stamp}")
                return []
            persisted, = self.db.execute("SELECT max(stamp) FROM batches").fetchone()
            if persisted != (self.session.last_end.isoformat() if self.session.last_end else None):
                raise ValueError("Another writer advanced this journal; restart before continuing")
            cursor = len(self.session.audit)
            self.session.step(frame)
            self.db.execute("INSERT INTO batches VALUES(?,?)", (stamp, payload))
            events = self.session.audit[cursor:]
            self._events(events)
        return events

    def close(self):
        self.db.close()
