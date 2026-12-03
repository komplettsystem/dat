"""Consumer flags: a person or program that uses the output says "this field looks wrong".

Flags live in a small SQLite database (python's own sqlite3, no extra install) because consumers file them through an
API or an agent, which does not suit git. `export` writes them as jsonl, `import_file` reads that format back, so
reviewed flags and example entries can still be shared in a repository.
"""
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

KINDS = ("wrong_value", "missing_value", "wrong_format", "degraded", "other")
STATUSES = ("open", "resolved", "dismissed")


@dataclass
class Flag:
    id: int
    created_at: str
    customer: str
    schema_id: str
    field: str
    kind: str
    note: str
    row_key_field: str | None
    row_key_value: str | None
    example: dict | None
    reporter: str
    status: str
    closed_note: str | None
    checked_version: int | None  # the mapping version a model last reviewed with this flag in view
    job: str | None = None  # the job whose output it is about; none (flags from before jobs were recorded, or an explicit run) means every job of the customer on that layout

    def as_dict(self) -> dict:
        return asdict(self)


_COLUMNS = ("id, created_at, customer, schema_id, field, kind, note, row_key_field, row_key_value, example, reporter, "
            "status, closed_note, checked_version, job")


def _flag(row) -> Flag:
    d = list(row)
    d[9] = json.loads(d[9]) if d[9] else None
    return Flag(*d)


class FlagStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS flags (
                id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, customer TEXT NOT NULL, schema_id TEXT NOT NULL,
                field TEXT NOT NULL, kind TEXT NOT NULL, note TEXT NOT NULL, row_key_field TEXT, row_key_value TEXT, example TEXT,
                reporter TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', closed_note TEXT, checked_version INTEGER, job TEXT)""")
            if "job" not in [c[1] for c in db.execute("PRAGMA table_info(flags)")]:
                db.execute("ALTER TABLE flags ADD COLUMN job TEXT")  # a database made before flags belonged to a job: its flags stay valid for every job on the layout

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path)
        try:
            with db:  # commits, or rolls back on an error
                yield db
        finally:
            db.close()

    def add(self, customer: str, schema_id: str, field: str, note: str, kind: str = "wrong_value", row_key: tuple | None = None,
            example: dict | None = None, reporter: str = "unknown", valid_fields: set | None = None, job: str | None = None) -> Flag:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        if valid_fields is not None and field not in valid_fields:
            raise ValueError(f"{field!r} is not a field of {schema_id}")
        if not note.strip():
            raise ValueError("a flag needs a note saying what is wrong")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._db() as db:
            cur = db.execute("INSERT INTO flags (created_at, customer, schema_id, field, kind, note, row_key_field, row_key_value, example, reporter, job) "
                             "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                             (now, customer, schema_id, field, kind, note, row_key[0] if row_key else None,
                              str(row_key[1]) if row_key else None, json.dumps(example) if example else None, reporter, job))
            return self._get(cur.lastrowid, db)

    def get(self, flag_id: int) -> Flag:
        with self._db() as db:
            return self._get(flag_id, db)

    @staticmethod
    def _get(flag_id: int, db) -> Flag:
        row = db.execute(f"SELECT {_COLUMNS} FROM flags WHERE id = ?", (flag_id,)).fetchone()
        if row is None:
            raise KeyError(f"no flag {flag_id}")
        return _flag(row)

    def open_for(self, customer: str, schema_id: str, job: str | None) -> list[Flag]:
        """The open flags a run of this job has to look at: the ones filed for the job, and the ones filed for no job in particular. A run without a job sees only the latter."""
        with self._db() as db:
            rows = db.execute(f"SELECT {_COLUMNS} FROM flags WHERE customer = ? AND schema_id = ? AND status = 'open' AND (job IS NULL OR job = ?) ORDER BY id",
                              (customer, schema_id, job)).fetchall()
        return [_flag(r) for r in rows]

    def list(self, customer: str | None = None, schema_id: str | None = None, status: str | None = None, job: str | None = None) -> list[Flag]:
        where, args = [], []
        for col, v in (("customer", customer), ("schema_id", schema_id), ("status", status), ("job", job)):
            if v is not None:
                where.append(f"{col} = ?")
                args.append(v)
        sql = f"SELECT {_COLUMNS} FROM flags" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id"
        with self._db() as db:
            return [_flag(r) for r in db.execute(sql, args)]

    def close(self, flag_id: int, status: str, note: str = "") -> Flag:
        if status not in ("resolved", "dismissed"):
            raise ValueError("a flag is closed as resolved or dismissed")
        with self._db() as db:
            self._get(flag_id, db)
            db.execute("UPDATE flags SET status = ?, closed_note = ? WHERE id = ?", (status, note, flag_id))
            return self._get(flag_id, db)

    def mark_checked(self, flag_ids: list[int], version: int) -> None:
        with self._db() as db:
            db.executemany("UPDATE flags SET checked_version = ? WHERE id = ?", [(version, i) for i in flag_ids])

    def expire_examples(self, customer: str, cutoff: datetime) -> int:
        """Erase the example row and the row key of this customer's flags raised before `cutoff`. The flag itself, its field and its note stay."""
        with self._db() as db:
            return db.execute("UPDATE flags SET example = NULL, row_key_value = NULL WHERE customer = ? AND created_at < ? AND (example IS NOT NULL OR row_key_value IS NOT NULL)",
                              (customer, cutoff.isoformat(timespec="seconds"))).rowcount

    def export(self, path: str | Path, **filters) -> int:
        rows = self.list(**filters)
        Path(path).write_text("".join(json.dumps(f.as_dict(), ensure_ascii=False) + "\n" for f in rows), encoding="utf-8")
        return len(rows)

    def import_file(self, path: str | Path, valid_fields: dict | None = None) -> int:
        """Add the flags of a jsonl file (the format `export` writes, or the example file). Ids are assigned anew."""
        n = 0
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            d = json.loads(line)
            key = (d["row_key_field"], d["row_key_value"]) if d.get("row_key_field") else None
            fields = (valid_fields or {}).get(d["schema_id"])
            flag = self.add(d["customer"], d["schema_id"], d["field"], d["note"], d.get("kind", "wrong_value"), key, d.get("example"),
                            d.get("reporter", "import"), fields, d.get("job"))
            if d.get("status") in ("resolved", "dismissed"):
                self.close(flag.id, d["status"], d.get("closed_note") or "")
            n += 1
        return n
