"""A draft target schema from an example file: the columns a customer wants back, with a type guessed from the example rows.

A non-technical customer rarely has a schema file, but nearly always has a file that looks like what they want. This reads such a file
(csv, tsv, json, jsonl, xlsx, parquet, compressed like any other source) and proposes a schema in the format `check_own_schema` accepts.
Plain code, no model: the same example always gives the same draft, and nothing here is sent anywhere.

What an example cannot say is left for the customer to confirm: which fields are required (none are, so a missing value never fails a
run), whether a column with few different values is a fixed list (never guessed, because a few rows would turn a guess into a rule that
rejects valid values later), and what a field means (descriptions start empty).
"""
import csv
import io
import json
import re
from datetime import date, datetime
from itertools import islice

from .masking import personal_key
from .schemas import OWN_MAX_FIELDS, SCHEMA_KINDS, ConfigError, safe_name
from .sources import _read_one
from .storage import Storage, describe

SAMPLE_ROWS = 200  # rows read from an example; a longer file is not read further
SHOWN = 3  # sample values shown per column

_INT = re.compile(r"^[+-]?(0|[1-9]\d{0,17})$")  # no leading zeros: 00123 is an identifier, not a number
_IDENTIFIER = re.compile(r"^[+-]?(0\d+|\d{19,})$")  # 00123 (a code with leading zeros) and very long digit strings are identifiers, not amounts
_NUMBER = re.compile(r"^[+-]?(\d+([.,]\d+)?|\d{1,3}([.,]\d{3})+([.,]\d+)?)$")
_MONEY = re.compile(r"^[+-]?\d+([.,]\d+)?\s?[A-Z]{3}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")
_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)
_BOOL = {"true", "false"}


def field_name(column, taken: set) -> str:
    """The column's name as a schema field name: a name that is already valid is kept as it is; spaces and other characters become _."""
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(column).strip()).strip("_.-")
    if not name or not name[0].isalpha():
        name = "f_" + name if name else "column"
    name = name[:64].rstrip("_.-") or "column"
    base, i = name, 2
    while name.lower() in taken:
        suffix = f"_{i}"
        name, i = base[:64 - len(suffix)] + suffix, i + 1
    taken.add(name.lower())
    return name


def _kind_of(value) -> str:
    """The type one value looks like."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "integer" if value.is_integer() else "number"
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, date):
        return "date"
    if isinstance(value, (list, dict)):
        return "json"
    s = str(value).strip()
    if s.lower() in _BOOL:
        return "boolean"
    if _IDENTIFIER.match(s):
        return "string"
    if _INT.match(s):
        return "integer"
    if _NUMBER.match(s):
        return "number"
    if _MONEY.match(s):
        return "money"
    if _DATETIME.match(s):
        return "datetime"
    if _DATE.match(s):
        return "date"
    if _URL.match(s):
        return "url"
    if s[:1] in "[{":
        try:
            if isinstance(json.loads(s), (list, dict)):
                return "json"
        except ValueError:
            pass
    return "string"


def guess_type(values: list) -> str:
    """One type for a column: the type every filled value looks like. Integers and decimals together are numbers; anything else mixed is text."""
    kinds = {_kind_of(v) for v in values if v is not None and str(v).strip() != ""}
    if not kinds:
        return "string"
    if kinds == {"integer", "number"}:
        return "number"
    if len(kinds) == 1:
        return kinds.pop()
    return "string"


def _csv(storage: Storage, uri: str, limit: int) -> tuple[list, list[dict]]:
    """Header and first rows of a delimited file. The header is there even when no row follows it, and a file with a single column (where the
    delimiter cannot be guessed) is read with a comma, which the reader the runs use does not do."""
    with storage.open_read(uri) as f:
        head = f.read(4096).decode("utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(head, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    with storage.open_read(uri) as f, io.TextIOWrapper(f, encoding="utf-8-sig", newline="") as text:
        reader = csv.DictReader(text, dialect=dialect)
        rows = list(islice(reader, limit))
        columns = [c for c in (reader.fieldnames or []) if c is not None and str(c).strip()]
    return columns, rows


def read_example(storage: Storage, uri: str, options: dict | None = None, limit: int = SAMPLE_ROWS) -> tuple[list, list[dict]]:
    """(the columns in file order, the first `limit` rows). A delimited file with only a header gives the columns and no rows."""
    if describe(uri)[1] == "csv":
        return _csv(storage, uri, limit)
    columns, rows = [], []
    for row in islice(_read_one(storage, uri, options), limit):
        rows.append(row)
        for c in row:
            if c not in columns:
                columns.append(c)
    return columns, rows


def draft_schema(columns: list, rows: list[dict], name: str, kind: str = "catalog", description: str = "") -> dict:
    """The draft: {"schema": the proposed schema document, "columns": what the page shows for each field, "rows_read": n}.
    The schema document passes `check_own_schema`; it is only a draft until the customer saves it."""
    if kind not in SCHEMA_KINDS:
        raise ConfigError(f"kind must be one of {sorted(SCHEMA_KINDS)}")
    if not columns:
        raise ConfigError("the example has no columns: the first row of a csv or Excel file must be the column names, and a json file needs at least one record")
    if len(columns) > OWN_MAX_FIELDS:
        raise ConfigError(f"the example has {len(columns)} columns; a schema may have at most {OWN_MAX_FIELDS}")
    taken: set = set()
    fields, shown = {}, []
    for column in columns:
        values = [r.get(column) for r in rows]
        filled = [v for v in values if v is not None and str(v).strip() != ""]
        field = {"type": guess_type(values)}
        if personal_key(str(column)):
            field["personal"] = True
        key = field_name(column, taken)
        fields[key] = field
        shown.append({"field": key, "from": str(column), "type": field["type"], "personal": bool(field.get("personal")),
                      "samples": [str(v)[:60] for v in filled[:SHOWN]]})
    doc = {"schema": safe_name(name, "schema"), "kind": kind, "description": str(description)[:500], "fields": fields}
    return {"schema": doc, "columns": shown, "rows_read": len(rows)}
