"""Access tokens: how a customer, a script or an agent says who it is, without a username or a password.

A token is a long random string handed out once. Only its SHA-256 hash is stored, so a copy of the database does not hold usable tokens.
Each token belongs to one customer, has a label (what it is for), a scope, and can be revoked without restarting anything:

  customer  everything a customer may do: run its jobs, upload, download, flag, read usage, make and revoke tokens
  push      only what a script that sends data needs: upload files, start a run, read a run's state and the usage. It cannot download
            results, read flags or tokens, or change a schedule, so a token kept inside a spreadsheet script is worth little if it leaks

Tokens from `TRANSFORMER_API_CUSTOMER_TOKENS` still work and always have the `customer` scope.

Invitations. The operator creates an invitation for a customer and sends the link by hand. Opening the link claims the invitation and shows
a new token once, on the setup page. An invitation works once, expires (72 hours by default, 30 days at most) and can be revoked. Like
tokens, only its hash is stored.

A token that may have leaked is replaced with `rotate` (a new token with the same scope and label, the old one revoked at once). If the
holder of the leaked token has already rotated it, the operator revokes every token of the customer with `revoke_all` and sends a new invitation.
"""
import hashlib
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCOPES = ("customer", "push")
PREFIX = "rw_"
MAX_ACTIVE = 20  # per customer
INVITE_PREFIX = "inv_"
INVITE_HOURS = 72
INVITE_MAX_HOURS = 24 * 30


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TokenStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT, hash TEXT NOT NULL UNIQUE, customer TEXT NOT NULL, scope TEXT NOT NULL, label TEXT NOT NULL,
                created_at TEXT NOT NULL, last_used_at TEXT, revoked_at TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS invitations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, hash TEXT NOT NULL UNIQUE, customer TEXT NOT NULL, scope TEXT NOT NULL, label TEXT NOT NULL,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL, claimed_at TEXT, token_id INTEGER, revoked_at TEXT)""")
            have = {r[1] for r in db.execute("PRAGMA table_info(invitations)")}
            for column, kind in (("accepted_version", "INTEGER"), ("accepted_at", "TEXT")):  # the notice the customer confirmed when it claimed the invitation
                if column not in have:
                    db.execute(f"ALTER TABLE invitations ADD COLUMN {column} {kind}")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, customer: str, scope: str = "customer", label: str = "") -> dict:
        """A new token. The returned dict is the only place the token itself ever appears."""
        with self._db() as db:
            return self._create(db, customer, scope, label)

    @staticmethod
    def _create(db, customer: str, scope: str, label: str) -> dict:
        if scope not in SCOPES:
            raise ValueError(f"scope must be one of {SCOPES}")
        label = " ".join(str(label).split())[:80]
        active = db.execute("SELECT COUNT(*) FROM tokens WHERE customer=? AND revoked_at IS NULL", (customer,)).fetchone()[0]
        if active >= MAX_ACTIVE:
            raise ValueError(f"{customer} already has {MAX_ACTIVE} active tokens; revoke one first")
        token = PREFIX + secrets.token_urlsafe(32)
        cur = db.execute("INSERT INTO tokens (hash, customer, scope, label, created_at) VALUES (?,?,?,?,?)", (_hash(token), customer, scope, label, _now()))
        return {"id": cur.lastrowid, "token": token, "customer": customer, "scope": scope, "label": label,
                "note": "This is the only time the token is shown. Keep it secret: whoever holds it can act as this customer within its scope."}

    # ---- invitations
    def invite(self, customer: str, scope: str = "customer", label: str = "", hours: float = INVITE_HOURS) -> dict:
        """A one-time invitation. The returned dict is the only place its code appears."""
        if scope not in SCOPES:
            raise ValueError(f"scope must be one of {SCOPES}")
        if not 0 < hours <= INVITE_MAX_HOURS:
            raise ValueError(f"an invitation lasts more than 0 and at most {INVITE_MAX_HOURS} hours")
        code = INVITE_PREFIX + secrets.token_urlsafe(32)
        t = datetime.now(timezone.utc)
        with self._db() as db:
            cur = db.execute("INSERT INTO invitations (hash, customer, scope, label, created_at, expires_at) VALUES (?,?,?,?,?,?)",
                             (_hash(code), customer, scope, " ".join(str(label).split())[:80], t.isoformat(timespec="seconds"), (t + timedelta(hours=hours)).isoformat(timespec="seconds")))
        return {"id": cur.lastrowid, "code": code, "path": f"/invite/{code}", "customer": customer, "scope": scope,
                "expires_at": (t + timedelta(hours=hours)).isoformat(timespec="seconds"),
                "note": "Send the link to the customer. It works once and is not shown again."}

    def claim(self, code: str, accepted_version: int | None = None) -> dict:
        """Turn an invitation into a token, once, and record which version of the notice about the language model was confirmed (and when). An unknown,
        used, expired or revoked invitation is the same KeyError, so nothing can be probed."""
        if not code.startswith(INVITE_PREFIX):
            raise KeyError("this invitation link is not valid any more; ask for a new one")
        with self._db() as db:
            row = db.execute("SELECT id, customer, scope, label, expires_at, claimed_at, revoked_at FROM invitations WHERE hash=?", (_hash(code),)).fetchone()
            if row is None or row[5] or row[6] or row[4] <= _now():
                raise KeyError("this invitation link is not valid any more; ask for a new one")
            made = self._create(db, row[1], row[2], row[3] or "invitation")  # may refuse (too many tokens): then the claim is rolled back too
            db.execute("UPDATE invitations SET claimed_at=?, token_id=?, accepted_version=?, accepted_at=? WHERE id=?",
                       (_now(), made["id"], accepted_version, _now() if accepted_version is not None else None, row[0]))
            return made

    def invitations(self, customer: str | None = None) -> list[dict]:
        sql = "SELECT id, customer, scope, label, created_at, expires_at, claimed_at, revoked_at, accepted_version, accepted_at FROM invitations" + (" WHERE customer=?" if customer else "") + " ORDER BY id"
        with self._db() as db:
            rows = db.execute(sql, (customer,) if customer else ()).fetchall()
        now = _now()
        out = []
        for r in rows:
            d = dict(zip(("id", "customer", "scope", "label", "created_at", "expires_at", "claimed_at", "revoked_at", "accepted_version", "accepted_at"), r))
            d["status"] = "revoked" if d["revoked_at"] else "claimed" if d["claimed_at"] else "expired" if d["expires_at"] <= now else "pending"
            out.append(d)
        return out

    def revoke_invitation(self, invitation_id: int) -> dict:
        with self._db() as db:
            if db.execute("SELECT 1 FROM invitations WHERE id=?", (invitation_id,)).fetchone() is None:
                raise KeyError("not found")
            db.execute("UPDATE invitations SET revoked_at=COALESCE(revoked_at, ?) WHERE id=?", (_now(), invitation_id))
        return {"revoked_invitation": invitation_id}

    def lookup(self, token: str) -> dict | None:
        """{id, customer, scope} for a live token, else None. Records when it was last used."""
        if not token.startswith(PREFIX):
            return None
        with self._db() as db:
            row = db.execute("SELECT id, customer, scope FROM tokens WHERE hash=? AND revoked_at IS NULL", (_hash(token),)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE tokens SET last_used_at=? WHERE id=?", (_now(), row[0]))
        return {"id": row[0], "customer": row[1], "scope": row[2]}

    def list(self, customer: str | None = None) -> list[dict]:
        sql = "SELECT id, customer, scope, label, created_at, last_used_at, revoked_at FROM tokens" + (" WHERE customer=?" if customer else "") + " ORDER BY id"
        with self._db() as db:
            rows = db.execute(sql, (customer,) if customer else ()).fetchall()
        return [dict(zip(("id", "customer", "scope", "label", "created_at", "last_used_at", "revoked_at"), r)) for r in rows]

    def rotate(self, token_id: int, customer: str | None = None) -> dict:
        """Replace a live token by a new one with the same scope and label. The old one stops working in the same step."""
        with self._db() as db:
            row = db.execute("SELECT customer, scope, label, revoked_at FROM tokens WHERE id=?", (token_id,)).fetchone()
            if row is None or row[3] or (customer is not None and row[0] != customer):
                raise KeyError("not found")
            db.execute("UPDATE tokens SET revoked_at=? WHERE id=?", (_now(), token_id))
            made = self._create(db, row[0], row[1], row[2])
            made["replaced"] = token_id
            return made

    def revoke_all(self, customer: str) -> dict:
        """Cancel every live token of a customer (the answer to a leak the customer cannot clean up itself)."""
        with self._db() as db:
            n = db.execute("UPDATE tokens SET revoked_at=? WHERE customer=? AND revoked_at IS NULL", (_now(), customer)).rowcount
        return {"revoked_tokens": n, "customer": customer}

    def revoke(self, token_id: int, customer: str | None = None) -> dict:
        """Revoke a token (a customer can revoke only its own). Unknown or someone else's: KeyError."""
        with self._db() as db:
            row = db.execute("SELECT customer FROM tokens WHERE id=?", (token_id,)).fetchone()
            if row is None or (customer is not None and row[0] != customer):
                raise KeyError("not found")
            db.execute("UPDATE tokens SET revoked_at=COALESCE(revoked_at, ?) WHERE id=?", (_now(), token_id))
        return {"revoked": token_id}
