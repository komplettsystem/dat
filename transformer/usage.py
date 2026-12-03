"""What each customer has used: runs, model spend, and the results kept so the same input need not be processed twice.

SQLite under `state/` (runtime data, not versioned). Windows are UTC: the day and the calendar month.
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path


def now() -> datetime:
    return datetime.now(timezone.utc)


def day_start(t: datetime) -> datetime:
    return t.replace(hour=0, minute=0, second=0, microsecond=0)


def month_start(t: datetime) -> datetime:
    return day_start(t).replace(day=1)


def next_month(t: datetime) -> datetime:
    m = month_start(t)
    return (m.replace(year=m.year + 1, month=1) if m.month == 12 else m.replace(month=m.month + 1))


def next_day(t: datetime) -> datetime:
    return day_start(t) + timedelta(days=1)


class Usage:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, customer TEXT NOT NULL, job TEXT NOT NULL,
                status TEXT NOT NULL, model_calls INTEGER NOT NULL, cost_usd REAL NOT NULL, rows INTEGER NOT NULL, cached INTEGER NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS runs_customer ON runs (customer, at)")
            db.execute("CREATE TABLE IF NOT EXISTS results (key TEXT PRIMARY KEY, at TEXT NOT NULL, customer TEXT NOT NULL, record TEXT NOT NULL)")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def add_run(self, customer: str, job: str, status: str, model_calls: int, cost_usd: float, rows: int, cached: bool = False, at: datetime | None = None) -> None:
        with self._db() as db:
            db.execute("INSERT INTO runs (at, customer, job, status, model_calls, cost_usd, rows, cached) VALUES (?,?,?,?,?,?,?,?)",
                       ((at or now()).isoformat(timespec="seconds"), customer, job, status, model_calls, cost_usd, rows, int(cached)))

    def _one(self, sql: str, *args):
        with self._db() as db:
            return db.execute(sql, args).fetchone()[0]

    def runs_since(self, customer: str, since: datetime) -> int:
        """Runs that were actually processed (not answered from the result cache)."""
        return self._one("SELECT COUNT(*) FROM runs WHERE customer=? AND at>=? AND cached=0", customer, since.isoformat())

    def model_runs_since(self, customer: str, since: datetime) -> int:
        return self._one("SELECT COUNT(*) FROM runs WHERE customer=? AND at>=? AND model_calls>0", customer, since.isoformat())

    def cost_since(self, customer: str, since: datetime) -> float:
        return self._one("SELECT COALESCE(SUM(cost_usd),0) FROM runs WHERE customer=? AND at>=?", customer, since.isoformat())

    def last_run_at(self, customer: str, job: str) -> datetime | None:
        v = self._one("SELECT MAX(at) FROM runs WHERE customer=? AND job=? AND cached=0 AND status NOT IN ('error','needs_match','matched')", customer, job)
        return datetime.fromisoformat(v) if v else None

    def put_result(self, key: str, customer: str, record: dict) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO results (key, at, customer, record) VALUES (?,?,?,?)",
                       (key, now().isoformat(timespec="seconds"), customer, json.dumps(record, default=str)))

    def get_result(self, key: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT record FROM results WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def drop_results_before(self, customer: str, cutoff: datetime) -> int:
        with self._db() as db:
            return db.execute("DELETE FROM results WHERE customer=? AND at<?", (customer, cutoff.isoformat())).rowcount
