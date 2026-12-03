"""Reading raw customer files as streams of flat rows, and profiling their columns."""
import csv
import io
import json
from dataclasses import dataclass, field
from typing import Iterator

from . import xlsx
from .plans import PlanLimit
from .storage import Storage, describe


@dataclass(frozen=True)
class Source:
    """A named input: a file, a glob, or a folder/prefix, local or in cloud storage, possibly compressed."""
    name: str
    path: object  # a path or URI
    storage: Storage = field(default_factory=Storage, compare=False)
    max_rows: int | None = field(default=None, compare=False)  # a plan's limit: reading more rows than this raises PlanLimit
    options: dict = field(default_factory=dict, compare=False)  # the customer's rules for this source; an .xlsx reads `sheet` and `header_row` from it

    @property
    def uri(self) -> str:
        return str(self.path)

    @property
    def format(self) -> str:
        return describe(self.uri)[1]


def layout_options(rule: dict | None) -> dict:
    """The part of a customer's rules for one source that tells the reader where the table is: `sheet` and `header_row` of an .xlsx."""
    return {k: v for k, v in (rule or {}).items() if k in ("sheet", "header_row")}


def flatten(obj: dict, prefix: str = "") -> dict:
    """Nested dicts become dotted keys; lists are kept as JSON text."""
    out = {}
    for k, v in obj.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        elif isinstance(v, list):
            out[key] = json.dumps(v)
        else:
            out[key] = v
    return out


def _read_parquet(f) -> Iterator[dict]:
    try:
        import pyarrow.parquet as pq
    except ImportError as e:
        raise ImportError("reading parquet needs pyarrow: pip install 'data-transformer[parquet]'") from e
    for batch in pq.ParquetFile(f).iter_batches():
        for row in batch.to_pylist():
            yield flatten(row)


def _read_one(storage: Storage, uri: str, options: dict | None = None) -> Iterator[dict]:
    compression, fmt = describe(uri)
    if fmt == "csv":
        with storage.open_read(uri) as f:
            head = f.read(4096).decode("utf-8-sig", errors="replace")
        dialect = csv.Sniffer().sniff(head, delimiters=",;\t|")
        with storage.open_read(uri) as f, io.TextIOWrapper(f, encoding="utf-8-sig", newline="") as text:
            yield from csv.DictReader(text, dialect=dialect)
    elif fmt == "jsonl":
        with storage.open_read(uri) as f, io.TextIOWrapper(f, encoding="utf-8") as text:
            for line in text:
                if line.strip():
                    yield flatten(json.loads(line))
    elif fmt == "json":
        with storage.open_read(uri) as f, io.TextIOWrapper(f, encoding="utf-8") as text:
            data = json.load(text)
        if not isinstance(data, list):
            raise ValueError(f"{uri}: top-level JSON must be an array of objects")
        for row in data:
            yield flatten(row)
    elif fmt == "xlsx":
        if compression:
            raise ValueError(f"{uri}: an .xlsx is a zip file already; do not wrap it in {compression}")
        yield from xlsx.read_rows(storage, uri, options)
    else:
        if compression:
            raise ValueError(f"{uri}: parquet compresses inside the file; do not wrap it in {compression}")
        with storage.open_read(uri) as f:
            yield from _read_parquet(f)


def read_rows(source: Source) -> Iterator[dict]:
    """Rows of every file the source stands for, one after another."""
    n = 0
    for uri in source.storage.expand(source.uri):
        for row in _read_one(source.storage, uri, source.options):
            n += 1
            if source.max_rows is not None and n > source.max_rows:
                raise PlanLimit("row_count", f"source {source.name!r} has more than the {source.max_rows} rows a run may read on this plan")
            yield row


def norm(value) -> str | None:
    """Normal form used for key matching: trimmed, lower-cased, empty -> None."""
    if value is None:
        return None
    s = str(value).strip().lower()
    return s or None


@dataclass
class ColumnProfile:
    samples: list = field(default_factory=list)
    fill_rate: float = 0.0
    unique_ratio: float = 0.0
    values: set = field(default_factory=set)  # normalised head values, for key matching only


@dataclass
class SourceProfile:
    name: str
    rows_profiled: int
    columns: dict[str, ColumnProfile]

    def for_prompt(self) -> dict:
        return {
            "source": self.name,
            "rows_profiled": self.rows_profiled,
            "columns": {
                c: {"samples": p.samples, "fill_rate": round(p.fill_rate, 3), "unique_ratio": round(p.unique_ratio, 3)}
                for c, p in self.columns.items()
            },
        }


def profile_source(source: Source, head: int = 5000, samples_per_column: int = 8) -> SourceProfile:
    """Profile the first `head` rows. Limit: a file sorted unusually in its head is profiled as such."""
    filled: dict[str, int] = {}
    seen: dict[str, set] = {}
    samples: dict[str, list] = {}
    n = 0
    for row in read_rows(source):
        n += 1
        for col, v in row.items():
            seen.setdefault(col, set())
            samples.setdefault(col, [])
            k = norm(v)
            if k is None:
                continue
            filled[col] = filled.get(col, 0) + 1
            seen[col].add(k)
            if len(samples[col]) < samples_per_column and v not in samples[col]:
                samples[col].append(v)
        if n >= head:
            break
    cols = {}
    for col in seen:
        f = filled.get(col, 0)
        cols[col] = ColumnProfile(
            samples=samples[col],
            fill_rate=f / n if n else 0.0,
            unique_ratio=len(seen[col]) / f if f else 0.0,
            values=seen[col],
        )
    return SourceProfile(source.name, n, cols)
