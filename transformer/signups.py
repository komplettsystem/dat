"""Requests for an invitation: a person leaves an email address, the operator reads the list and sends an invitation link by hand.

Nothing is sent to anyone: no mail to the requester, none to the operator, and no account is made. The list is personal data, so it is small
and short-lived: at most MAX_PENDING waiting at once, at most MAX_PER_DAY new ones in 24 hours (a flood fills the list, not the disk), an address
is stored once, and a request is deleted when the operator marks it handled or after `invitation_request_days` (purge). The answer to a visitor is
the same whether the address was new or known, so the form cannot be used to find out who has asked.
"""
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_PENDING = 200
MAX_PER_DAY = 50
# Plain ASCII addresses only: the operator reads them in a terminal, so nothing the sender chose can contain control or escape characters.
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")


def clean_email(value) -> str:
    email = str(value or "").strip().lower()
    if len(email) > 254 or not _EMAIL.fullmatch(email) or ".." in email:
        raise ValueError("that does not look like an email address")
    return email


def _now() -> datetime:
    return datetime.now(timezone.utc)


class InvitationRequests:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, requested_at TEXT NOT NULL)")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, email: str, now: datetime | None = None) -> str:
        """'stored', 'known' (already waiting: nothing changes) or 'full' (a cap is reached). A bad address is a ValueError."""
        email = clean_email(email)
        t = now or _now()
        with self._db() as db:
            if db.execute("SELECT 1 FROM requests WHERE email=?", (email,)).fetchone():
                return "known"
            waiting = db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
            today = db.execute("SELECT COUNT(*) FROM requests WHERE requested_at > ?", ((t - timedelta(days=1)).isoformat(timespec="seconds"),)).fetchone()[0]
            if waiting >= MAX_PENDING or today >= MAX_PER_DAY:
                return "full"
            db.execute("INSERT INTO requests (email, requested_at) VALUES (?,?)", (email, t.isoformat(timespec="seconds")))
        return "stored"

    def list(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT id, email, requested_at FROM requests ORDER BY id").fetchall()
        return [dict(zip(("id", "email", "requested_at"), r)) for r in rows]

    def done(self, request_id: int) -> dict:
        """The operator has dealt with a request (invited the person or decided not to): the address is deleted."""
        with self._db() as db:
            if db.execute("DELETE FROM requests WHERE id=?", (request_id,)).rowcount == 0:
                raise KeyError("not found")
        return {"removed": request_id}

    def expire(self, before: datetime) -> int:
        with self._db() as db:
            return db.execute("DELETE FROM requests WHERE requested_at <= ?", (before.isoformat(timespec="seconds"),)).rowcount
