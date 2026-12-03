"""Excel workbooks (.xlsx): reading the ones people actually have, and writing a clean one.

Reading. A workbook is a zip of XML files, so it is opened from a seekable file (a local file directly, anything else through a spooled
copy). Real workbooks carry a title above the table, several sheets, hidden sheets, empty rows, duplicate or empty header cells and dates
stored as numbers; this reader handles those without being told:

1. The sheet is the one named in the customer's rules (`sources.<name>.sheet`), otherwise the first visible sheet that has a header row and
   at least one row under it. A cover sheet with only a title is skipped. The choice is deterministic, so it does not flip when another
   sheet grows.
2. The header row is `sources.<name>.header_row` (1 is the first row), otherwise the first row among the top 30 that has at least 60% as many
   filled cells as the widest of them, holds only distinct text, and so is not a title or a data row.
3. Blank header cells between filled ones become `column_<n>`, duplicates get `_2`, `_3`. Cells to the right of the last header are ignored.
4. Dates and times become ISO text (`2026-11-01` or `2026-11-01 10:15:00`), as they are in a csv. Numbers stay numbers, text stays text.
   A cell shows what Excel saved: a percentage is 0.25, not "25%", and a formula is the value Excel last calculated (a workbook written by a
   script and never opened in Excel has none, and the cell is empty).

Writing. One sheet named after the schema, a bold header row, typed cells (numbers, booleans, dates), and a final `_extension` column. Text
that starts with `=` is stored as text, never as a formula: a customer's data must not become a formula in the file somebody opens.
Excel holds 1,048,575 data rows and 32,767 characters per cell. More rows is an error that names parquet and csv; a longer cell is cut and the
cut is recorded in that row's `_extension`. Dates and times are written in UTC without a time zone, because a cell has none.
"""
import json
import math
import shutil
import tempfile
import zipfile
from datetime import date, datetime, time, timedelta, timezone
from itertools import chain, islice
from typing import Iterator

MAX_UNPACKED = 1 << 30  # bytes a workbook may unpack to; a few KB of zip can hold gigabytes of XML
MAX_DATA_ROWS = 1_048_575
MAX_CELL_CHARS = 32_767
HEADER_SCAN = 30


def _openpyxl():
    try:
        import openpyxl
    except ImportError as e:
        raise ImportError("reading or writing .xlsx needs openpyxl: pip install 'data-transformer[excel]'") from e
    return openpyxl


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _cell(v):
    if isinstance(v, datetime):
        return v.isoformat(sep=" ") if (v.hour or v.minute or v.second or v.microsecond) else v.date().isoformat()
    if isinstance(v, (date, time)):
        return v.isoformat()
    if isinstance(v, timedelta):
        return str(v)
    return v


def find_header(rows: list) -> int | None:
    """Index of the header row among `rows` (the top of a sheet), or None when nothing looks like a table."""
    counts = [sum(not _blank(v) for v in r) for r in rows]
    widest = max(counts, default=0)
    if widest == 0:
        return None
    need = max(2, math.ceil(0.6 * widest)) if widest >= 2 else 1
    for i, r in enumerate(rows):
        cells = [v for v in r if not _blank(v)]
        if len(cells) >= need and all(isinstance(v, str) for v in cells) and len({v.strip().lower() for v in cells}) == len(cells):
            return i
    return next((i for i, c in enumerate(counts) if c >= need), None)


def headers_of(row) -> list[str | None]:
    """Header names for the cells of a header row: blanks inside the table named, duplicates numbered, trailing blanks dropped."""
    last = max((i for i, v in enumerate(row) if not _blank(v)), default=-1)
    names, seen = [], {}
    for i, v in enumerate(row[: last + 1]):
        name = str(v).strip() if not _blank(v) else f"column_{i + 1}"
        seen[name] = seen.get(name, 0) + 1
        names.append(name if seen[name] == 1 else f"{name}_{seen[name]}")
    return names


def _start(ws, header_row: int | None):
    """(headers, rows under the header) for a worksheet, or None when it has no table."""
    it = ws.iter_rows(values_only=True)
    head = list(islice(it, max(HEADER_SCAN, header_row or 0)))
    pos = header_row - 1 if header_row else find_header(head)
    if pos is None or pos >= len(head):
        return None
    headers = headers_of(list(head[pos]))
    if not headers:
        return None
    rest = chain(head[pos + 1:], it)
    first = next((r for r in rest if not all(_blank(v) for v in r)), None)
    if first is None:
        return None
    return headers, chain([first], rest)


def _check_zip(f) -> None:
    try:
        z = zipfile.ZipFile(f)
    except zipfile.BadZipFile as e:
        raise ValueError("not a valid .xlsx file (it is not a zip archive; old .xls files must be saved as .xlsx)") from e
    with z:
        names = z.namelist()
        if "xl/workbook.xml" not in names:
            raise ValueError("not an Excel workbook: xl/workbook.xml is missing")
        unpacked = sum(i.file_size for i in z.infolist())
        if unpacked > MAX_UNPACKED:
            raise ValueError(f"the workbook unpacks to {unpacked / 2**30:.1f} GB, more than the {MAX_UNPACKED / 2**30:.0f} GB allowed")
    f.seek(0)


class _Seekable:
    """A seekable binary file for a uri: the file itself when it is local, otherwise a copy in a spooled temporary file."""

    def __init__(self, storage, uri):
        self.storage, self.uri = storage, uri

    def __enter__(self):
        if "://" not in self.uri:
            self.f = self.storage.open_read(self.uri)
        else:
            self.f = tempfile.SpooledTemporaryFile(max_size=64 * 2**20)
            with self.storage.open_read(self.uri) as remote:
                shutil.copyfileobj(remote, self.f)
            self.f.seek(0)
        return self.f

    def __exit__(self, *exc):
        self.f.close()


def read_rows(storage, uri: str, options: dict | None = None) -> Iterator[dict]:
    """The rows of one workbook as dicts keyed by header. See the module text for how the sheet and the header row are found."""
    opts = options or {}
    openpyxl = _openpyxl()
    with _Seekable(storage, uri) as f:
        _check_zip(f)
        wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
        try:
            visible = [ws for ws in wb.worksheets if ws.sheet_state == "visible"]
            if opts.get("sheet"):
                wanted = [ws for ws in wb.worksheets if ws.title.lower() == str(opts["sheet"]).lower()]
                if not wanted:
                    raise ValueError(f"{uri}: no sheet {opts['sheet']!r}; the sheets are {[ws.title for ws in wb.worksheets]}")
                candidates = wanted
            else:
                candidates = visible
            chosen = None
            for ws in candidates:
                found = _start(ws, opts.get("header_row"))
                if found:
                    chosen = found
                    break
            if chosen is None:
                raise ValueError(f"{uri}: no sheet with a header row and data under it among {[ws.title for ws in candidates]}"
                                 + ("" if opts.get("sheet") else "; name the sheet and the header row in the customer rules (sources.<name>.sheet, header_row)"))
            headers, rows = chosen
            for r in rows:
                if all(_blank(v) for v in r):
                    continue
                yield {h: _cell(r[i]) if i < len(r) else None for i, h in enumerate(headers)}
        finally:
            wb.close()


def _excel_value(ftype: str, v):
    if v is None:
        return None
    if ftype == "datetime":
        d = datetime.fromisoformat(v)
        return (d.astimezone(timezone.utc) if d.tzinfo else d).replace(tzinfo=None)
    if ftype == "date":
        return date.fromisoformat(v)
    if ftype == "integer":
        return int(v)
    if ftype == "number":
        return float(v)
    if ftype == "boolean":
        return bool(v)
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)


def write_xlsx(stream, rows: Iterator[dict], columns, spec, codec, meta=None) -> None:
    openpyxl = _openpyxl()
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font

    wb = openpyxl.Workbook(write_only=True)
    if meta:
        wb.properties.title = str(meta.get("source", ""))[:255]  # where the file came from and which layout it is in, as the file's own properties
        wb.properties.subject = str(meta.get("layout", ""))[:255]
    ws = wb.create_sheet(spec.schema_id[:31])
    ws.freeze_panes = "A2"
    bold = Font(bold=True)
    header = []
    for name in [*columns, "_extension"]:
        c = WriteOnlyCell(ws, value=name)
        c.font = bold
        header.append(c)
    ws.append(header)
    types = {c: spec.fields[c]["type"] for c in columns}
    try:
        _append_rows(ws, rows, columns, types, WriteOnlyCell, ILLEGAL_CHARACTERS_RE)
    except BaseException:
        ws.close()  # let openpyxl finish its half-written sheet and release its temporary file
        wb.close()
        raise
    wb.save(stream)


def _append_rows(ws, rows, columns, types, WriteOnlyCell, ILLEGAL_CHARACTERS_RE) -> None:
    n = 0
    for r in rows:
        n += 1
        if n > MAX_DATA_ROWS:
            raise ValueError(f"an .xlsx sheet holds at most {MAX_DATA_ROWS:,} data rows; write this output as parquet or csv")
        ext = dict(r.get("_extension") or {})
        cells = []
        for c in columns:
            v = _excel_value(types[c], r[c])
            if isinstance(v, str):
                v = ILLEGAL_CHARACTERS_RE.sub("", v)
                if len(v) > MAX_CELL_CHARS:
                    ext[c] = {"action": "truncated", "provided_length": len(v)}
                    v = v[:MAX_CELL_CHARS]
                cell = WriteOnlyCell(ws, value=v)
                cell.data_type = "s"  # text stays text, even when it starts with "="
                cells.append(cell)
            else:
                cells.append(v)
        cells.append(ILLEGAL_CHARACTERS_RE.sub("", json.dumps(ext, ensure_ascii=False)[:MAX_CELL_CHARS]) if ext else None)
        ws.append(cells)
