"""Writing the output: parquet (default), jsonl, csv or xlsx, to any place the storage layer reaches, optionally compressed.

To add a format: write a function `write_<fmt>(stream, rows, columns, spec, codec, meta=None)` and register it in WRITERS. `meta` says where the file came from
(`source`) and which layout it is in (`layout`); a format that has a place for it (parquet, xlsx) carries it, csv and jsonl have none and the report file says it.
Every writer receives rows that were conformed first: a value the schema does not accept is not written, the
field is left empty and the rejected value goes into the row's `_extension`. For csv, text that a spreadsheet would run as a formula is
treated the same way (action `dropped_formula`).
"""
import csv
import io
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator

from .schemas import Spec
from .storage import SUFFIX_BY_COMPRESSION, Storage
from .xlsx import write_xlsx
from .validate import is_filled, is_valid

BATCH = 10_000
PARQUET_CODECS = ("snappy", "gzip", "zstd", "none")
FILE_COMPRESSIONS = ("gzip", "bz2", "xz", "zstd")


@dataclass
class WriteStats:
    rows: int = 0
    rejected: Counter = field(default_factory=Counter)  # field -> values the schema did not accept
    dropped_formula: Counter = field(default_factory=Counter)  # field -> text a spreadsheet would run as a formula (csv output only)


_PLAIN_NUMBER = re.compile(r"^[+-]?\(?\d[\d\s.,()/\-]*$")  # -5, +49 (0) 170 1234567, -12.5, 2026-11-01


def formula_like(v) -> bool:
    """Text that a spreadsheet opening a csv would run as a formula. Anything starting with = (or a tab or carriage return, which some programs
    skip before reading one) counts. Text starting with + or - counts when it holds ( | or !, which every function call and DDE command needs,
    unless it is just a number or a phone number. Text starting with @ counts when it is written like a function call, @SUM(...); a handle
    such as @alex is kept. A few harmless texts such as "- see note (p. 2)" are caught too: they are dropped and reported, not lost."""
    if not isinstance(v, str):
        return False
    t = v.lstrip(" ")
    if not t:
        return False
    if t[0] in "=\t\r":
        return True
    if t[0] in "+-":
        return any(c in t for c in "(|!") and not _PLAIN_NUMBER.match(t)
    return bool(re.match(r"^@\w+\(", t))


def conform(row: dict, spec: Spec, columns: list[str], stats: WriteStats, guard_formulas: bool = False) -> dict:
    out, ext = {}, dict(row.get("_extension") or {})
    for c in columns:
        v = row.get(c)
        if not is_filled(v):
            out[c] = None
        elif guard_formulas and formula_like(v):
            stats.dropped_formula[c] += 1
            ext[c] = {"action": "dropped_formula", "provided": v}  # kept in the extension, which starts with { and so never runs
            out[c] = None
        elif not is_valid(spec.fields[c], v, spec.vocabularies):
            stats.rejected[c] += 1
            ext[c] = {"action": "rejected", "provided": v if isinstance(v, (str, int, float, bool)) else str(v)}
            out[c] = None
        else:
            out[c] = v
    out["_extension"] = ext or None
    return out


def _text(v):
    return None if v is None else json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)


def write_jsonl(stream, rows: Iterator[dict], columns, spec, codec, meta=None) -> None:
    for r in rows:
        if r["_extension"] is None:
            del r["_extension"]
        stream.write((json.dumps(r, ensure_ascii=False) + "\n").encode("utf-8"))


def write_csv(stream, rows: Iterator[dict], columns, spec, codec, meta=None) -> None:
    text = io.TextIOWrapper(stream, encoding="utf-8", newline="", write_through=True)
    w = csv.DictWriter(text, fieldnames=[*columns, "_extension"])
    w.writeheader()
    for r in rows:
        w.writerow({k: (_text(v) if k == "_extension" or isinstance(v, (dict, list)) else v) for k, v in r.items()})
    text.detach()


def _arrow_type(pa, ftype: str):
    return {"number": pa.float64(), "integer": pa.int64(), "boolean": pa.bool_(), "datetime": pa.timestamp("us", tz="UTC"),
            "date": pa.date32()}.get(ftype, pa.string())


def _arrow_value(ftype: str, v):
    if v is None:
        return None
    if ftype == "datetime":
        d = datetime.fromisoformat(v)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # a time without a zone is taken as UTC
    if ftype == "date":
        return date.fromisoformat(v)
    if ftype == "integer":
        return int(v)
    if ftype == "number":
        return float(v)
    return _text(v) if ftype in ("json", "string", "enum", "url", "money") and not isinstance(v, str) else v


def write_parquet(stream, rows: Iterator[dict], columns, spec, codec, meta=None) -> None:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as e:
        raise ImportError("writing parquet needs pyarrow: pip install 'data-transformer[parquet]'") from e
    schema = pa.schema([*[(c, _arrow_type(pa, spec.fields[c]["type"])) for c in columns], ("_extension", pa.string())], metadata={k: str(v) for k, v in (meta or {}).items()})
    types = {c: spec.fields[c]["type"] for c in columns}
    with pq.ParquetWriter(stream, schema, compression=codec) as writer:
        batch: list[dict] = []
        for r in rows:
            batch.append({**{c: _arrow_value(types[c], r[c]) for c in columns}, "_extension": _text(r["_extension"])})
            if len(batch) >= BATCH:
                writer.write_table(pa.Table.from_pylist(batch, schema=schema))
                batch = []
        if batch:
            writer.write_table(pa.Table.from_pylist(batch, schema=schema))


WRITERS: dict[str, Callable] = {"parquet": write_parquet, "jsonl": write_jsonl, "csv": write_csv, "xlsx": write_xlsx}


def stem_of(uri) -> str | None:
    """The name a result takes from the file it is made from: `acme_catalog.csv.gz` gives `acme_catalog`, `catalog.v2.csv` gives `catalog_v2`. Nothing when the
    input is not one file (a pattern, a folder, a prefix) or has no usable name."""
    uri = str(uri)
    if any(c in uri for c in "*?[") or uri.endswith("/") or ("://" not in uri and Path(uri).is_dir()):
        return None
    name = uri.rsplit("/", 1)[-1]
    for suffix in SUFFIX_BY_COMPRESSION.values():
        if name.lower().endswith(suffix):
            name = name[:-len(suffix)]
            break
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name.rsplit(".", 1)[0]).strip("_-")[:80] or None


def output_uri(base: str, customer: str, stem: str, fmt: str, compression: str) -> str:
    """e.g. s3://bucket/out/acme/catalog.jsonl.gz (the stem is the name of the input file, see `stem_of`); parquet compresses inside the file and adds no suffix."""
    suffix = SUFFIX_BY_COMPRESSION[compression] if fmt != "parquet" and compression in SUFFIX_BY_COMPRESSION else ""
    return f"{str(base).rstrip('/')}/{customer}/{stem}.{fmt}{suffix}"


def resolve_compression(fmt: str, compression: str) -> str:
    """Turn the config value into what applies: "auto" is snappy inside parquet and nothing for text formats."""
    if fmt == "xlsx":
        if compression in ("auto", "none"):
            return "none"
        raise ValueError(f"xlsx is a zip file already; its compression must be auto or none, not {compression!r}")
    if compression == "auto":
        return "snappy" if fmt == "parquet" else "none"
    if fmt == "parquet" and compression not in PARQUET_CODECS:
        raise ValueError(f"parquet compression must be one of {PARQUET_CODECS}, not {compression!r}")
    if fmt != "parquet" and compression not in ("none", *FILE_COMPRESSIONS):
        raise ValueError(f"{fmt} compression must be none or one of {FILE_COMPRESSIONS}, not {compression!r}")
    return compression


def category_ids(vocab) -> dict:
    """full path -> numeric id for a taxonomy vocabulary whose ids are among its spellings (Google's product categories)."""
    if not hasattr(vocab, "_ids"):
        vocab._ids = {canon: raw for raw, canon in vocab.synonyms.items() if raw.isdigit()}
    return vocab._ids


def write_output(storage: Storage, uri: str, rows: Iterable[dict], spec: Spec, columns: list[str], fmt: str, compression: str, meta: dict | None = None, rewrite: dict | None = None) -> WriteStats:
    if fmt not in WRITERS:
        raise ValueError(f"unknown output format {fmt!r}; known: {sorted(WRITERS)}")
    stats = WriteStats()

    def conformed() -> Iterator[dict]:
        for r in rows:
            stats.rows += 1
            out = conform(r, spec, columns, stats, guard_formulas=(fmt == "csv"))
            for name, table in (rewrite or {}).items():  # after the check, so what was checked is the readable value
                if out.get(name) in table:
                    out[name] = table[out[name]]
            yield out

    if fmt != "parquet" and compression != "none":
        file_compression, codec = compression, None
    else:
        file_compression, codec = None, (None if compression == "none" else compression)
    local = "://" not in uri
    target = uri + ".part" if local else uri  # a local file appears complete or not at all; object stores do that on close
    if local:
        Path(uri).parent.mkdir(parents=True, exist_ok=True)
    with storage.open_write(target, file_compression) as stream:
        WRITERS[fmt](stream, conformed(), columns, spec, codec, meta)
    if local:
        Path(target).replace(uri)
    return stats
