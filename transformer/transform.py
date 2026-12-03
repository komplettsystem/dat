"""The locked-in "script": a declarative mapping run by a fixed runner.

The model never writes code that gets executed. It writes a mapping (JSON) built from the
operations below, so a locked version is diffable, testable and runs without any model call.

A mapping looks like:
  {"vertical": "retail", "sources": ["catalog", "stock"],
   "merge": {"primary": "catalog", "key": {"catalog": "sku", "stock": "item_id"}, "how": "left"},
   "fields": {"price": [{"op": "col", "source": "catalog", "name": "price_eur"}, {"op": "number", "decimal": ","}]}}

Each field is a pipeline of ops that starts with `col` or `const`. Ops never raise on bad data:
a value that cannot be converted is passed on unchanged, so the validator sees it.
"""
import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator

from functools import lru_cache

from .schemas import TermScanner
from .sources import Source, norm, read_rows
from .validate import is_filled, is_valid

OPS_DOC = {
    "col": 'start from a raw column: {"op":"col","source":"<source>","name":"<column>"}',
    "const": 'start from a fixed value: {"op":"const","value":...}',
    "strip": "trim whitespace",
    "lower": "lower-case",
    "upper": "upper-case",
    "title": "title-case",
    "number": 'parse a number, tolerating currency marks; {"decimal":","} for 1.299,00 style, default "."',
    "regex": 'extract with {"pattern":"...","group":1}; no match gives null',
    "split": 'split text: {"sep":"|","index":0}',
    "replace": 'replace text: {"old":"...","new":"..."}',
    "map": 'translate values: {"values":{"in":"out"},"default":<optional, else keep original>}',
    "default": 'fill empty values: {"value":...}',
    "prefix": '{"value":"..."}',
    "suffix": '{"value":"..."}',
    "bool": "yes/no, true/false, 1/0, ja/nein to true/false",
    "epoch": 'convert time. Input unit {"unit":"s"|"ms"|"us"} (numbers) or an ISO string; output {"to":"iso"} (default, ISO 8601 UTC) or {"to":"unix_s"|"unix_ms"|"unix_us"} (integer)',
    "hash": 'SHA-256 of a normalised value, for fields a target requires hashed: {"normalize":"email|phone|name|city|state|zip|country|gender|date|trim"}, optional "country_code":"49" (phone), "dayfirst":true (date), "us":true (zip). A value that cannot be normalised becomes empty, never an unhashed copy; a value that already is a 64-character hex digest passes through',
    "text": 'start from free text built from several columns: {"op":"text","sources":[{"source":"..","name":".."},...]}',
    "find_vocab": 'find a value of a vocabulary written in free text: {"name":"<vocabulary>","mode":"unique"|"first"}; unique (default) gives nothing when the text names two different values',
    "find_terms": 'find your own terms in free text: {"terms":{"leather":"leather","leder":"leather"},"mode":"unique"|"first"}',
    "classify": 'for a field with a large vocabulary: [{"op":"col",...},{"op":"classify","vocabulary":"<name>"}] on the column that holds the customer\'s own category; the engine makes the lookup table itself once the mapping is signed off',
    "vocab": 'normalise a raw spelling to the canonical value of a vocabulary: {"name":"<vocabulary>"}; unknown spellings pass through unchanged',
    "money": 'number to price text such as "15.00 EUR": {"currency":"EUR"} or {"currency_from":{"source":"..","name":".."}}',
}

_NUM = re.compile(r"^(?:[A-Za-z]{3}\s?|[€$£¥]\s?)?(-?[\d.,\s]+?)\s?(?:[€$£¥]|[A-Za-z]{3})?$")
_TRUE = {"yes", "y", "true", "t", "1", "ja", "j", "oui"}
_FALSE = {"no", "n", "false", "f", "0", "nein", "non"}


class MappingError(ValueError):
    pass


def _empty(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


def _number(v, op):
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v
    m = _NUM.match(str(v).strip())
    if not m:
        return v
    s = m.group(1).replace(" ", "")
    dec = op.get("decimal", ".")
    s = s.replace("." if dec == "," else ",", "")
    if dec == ",":
        s = s.replace(",", ".")
    try:
        n = float(s)
    except ValueError:
        return v
    return int(n) if n.is_integer() else n


def _regex(v, op):
    if v is None:
        return None
    m = re.search(op["pattern"], str(v))
    return m.group(op.get("group", 1)) if m else None


def _split(v, op):
    if v is None:
        return None
    parts = str(v).split(op["sep"])
    i = op.get("index", 0)
    return parts[i].strip() if -len(parts) <= i < len(parts) else None


def _map(v, op):
    key = v if v in op["values"] else (str(v) if v is not None and str(v) in op["values"] else None)
    if key is not None:
        return op["values"][key]
    return op["default"] if "default" in op else v


def _bool(v, op):
    if isinstance(v, bool) or v is None:
        return v
    s = str(v).strip().lower()
    return True if s in _TRUE else False if s in _FALSE else v


_TO_UNIX = {"unix_s": 1, "unix_ms": 1000, "unix_us": 1_000_000}
_UNIT = {"s": 1, "ms": 1000, "us": 1_000_000}


def _epoch(v, op):
    """Unix time (unit s, ms or us) or an ISO 8601 string, to ISO 8601 UTC (default) or an integer unix time."""
    try:
        x = float(v) / _UNIT[op.get("unit", "s")]
    except (TypeError, ValueError):
        try:
            x = datetime.fromisoformat(v).timestamp() if op.get("to") in _TO_UNIX else None
        except (TypeError, ValueError):
            x = None
        if x is None:
            return v
    to = op.get("to", "iso")
    if to in _TO_UNIX:
        return int(x * _TO_UNIX[to])
    return datetime.fromtimestamp(x, timezone.utc).isoformat()


def _str_op(fn):
    return lambda v, op: fn(v) if isinstance(v, str) else v


OPS = {
    "strip": _str_op(str.strip),
    "lower": _str_op(str.lower),
    "upper": _str_op(str.upper),
    "title": _str_op(str.title),
    "number": _number,
    "regex": _regex,
    "split": _split,
    "replace": lambda v, op: v.replace(op["old"], op["new"]) if isinstance(v, str) else v,
    "map": _map,
    "default": lambda v, op: op["value"] if _empty(v) else v,
    "prefix": lambda v, op: op["value"] + str(v) if not _empty(v) else v,
    "suffix": lambda v, op: str(v) + op["value"] if not _empty(v) else v,
    "bool": _bool,
    "epoch": _epoch,
}

def _money(v, op, ctx, vocabs):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return v
    cur = op.get("currency")
    if cur is None:
        ref = op["currency_from"]
        cur = norm(ctx.get(ref["source"], {}).get(ref["name"]))
        cur = cur.upper() if cur else None
    return f"{v:.2f} {cur}" if cur else v


def _vocab(v, op, ctx, vocabs):
    canon = vocabs[op["name"]].normalize(v)
    return canon if canon is not None else v


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_GENDER = {"f": "f", "female": "f", "w": "f", "weiblich": "f", "frau": "f", "femme": "f", "donna": "f", "mujer": "f",
           "m": "m", "male": "m", "männlich": "m", "maennlich": "m", "herr": "m", "mann": "m", "homme": "m", "uomo": "m", "hombre": "m"}


def _letters(s: str, keep_space: bool) -> str:
    """Lower-case, punctuation removed (letters and digits of any alphabet stay), spaces kept or removed."""
    s = unicodedata.normalize("NFC", s.strip().lower())
    return "".join(c for c in s if c.isalnum() or (keep_space and c == " ")).strip()


def _normalise(v: str, op: dict):
    kind = op["normalize"]
    if kind == "email":
        v = v.strip().lower()
        return v if "@" in v else None
    if kind == "phone":
        digits = re.sub(r"\D", "", v)
        if digits.startswith("00"):
            return digits.lstrip("0") or None
        if digits.startswith("0") and op.get("country_code"):
            return op["country_code"] + digits.lstrip("0")
        return digits.lstrip("0") or None
    if kind == "name":
        return _letters(v, True) or None
    if kind in ("city", "state"):
        return _letters(v, False) or None
    if kind == "zip":
        z = re.sub(r"[\s-]", "", v.lower())
        return (z[:5] if op.get("us") and z.isdigit() else z) or None
    if kind == "country":
        c = v.strip().lower()
        return c if re.fullmatch(r"[a-z]{2}", c) else None
    if kind == "gender":
        return _GENDER.get(v.strip().lower())
    if kind == "date":
        t = v.strip()
        for fmt in ("%Y-%m-%d", "%Y%m%d", "%d.%m.%Y", "%d/%m/%Y" if op.get("dayfirst") else "%m/%d/%Y"):
            try:
                return datetime.strptime(t, fmt).strftime("%Y%m%d")
            except ValueError:
                continue
        return None
    if kind == "trim":
        return v.strip() or None
    raise MappingError(f"hash: unknown normalize {kind!r}")


HASH_NORMALIZERS = ("email", "phone", "name", "city", "state", "zip", "country", "gender", "date", "trim")


def _hash(v, op):
    """Never lets the original through: what cannot be normalised becomes empty."""
    if v is None or isinstance(v, bool):
        return None
    s = str(v)
    if _SHA256.match(s.strip().lower()):
        return s.strip().lower()
    n = _normalise(s, op) if s.strip() else None
    return hashlib.sha256(n.encode("utf-8")).hexdigest() if n else None


@lru_cache(maxsize=256)
def _scanner(items: tuple) -> TermScanner:
    return TermScanner(dict(items))


def _find_terms(v, op):
    return _scanner(tuple(sorted(op["terms"].items()))).find(v, op.get("mode", "unique"))


def _find_vocab(v, op, ctx, vocabs):
    return vocabs[op["name"]].find(v, op.get("mode", "unique"))


def _classify(v, op):
    raise MappingError("an unresolved classify op reached the runner")


OPS["find_terms"] = _find_terms
OPS["hash"] = _hash
OPS["classify"] = _classify
CONTEXT_OPS = {"money": _money, "vocab": _vocab, "find_vocab": _find_vocab}
REQUIRED_ARGS = {"hash": ["normalize"], "vocab": ["name"], "find_vocab": ["name"], "find_terms": ["terms"], "classify": ["vocabulary"], "text": ["sources"], "col": ["name"], "const": ["value"], "regex": ["pattern"], "split": ["sep"], "replace": ["old", "new"],
                 "map": ["values"], "default": ["value"], "prefix": ["value"], "suffix": ["value"]}


BIG_VOCAB = 2000  # a vocabulary with more spellings than this cannot be scanned in text; classify its source column instead
START_OPS = ("col", "const", "text")


def _check_pipeline(label: str, ops, sources: list, spec, allow_classify: bool = False):
    if not isinstance(ops, list) or not ops or ops[0].get("op") not in START_OPS:
        raise MappingError(f"{label}: pipeline must be a list starting with col, const or text")
    for op in ops:
        name = op.get("op")
        if name not in OPS and name not in CONTEXT_OPS and name not in START_OPS:
            raise MappingError(f"{label}: unknown op {name!r}")
        if name == "classify" and not allow_classify:
            raise MappingError(f"{label}: classify is only for enrichment")
        for arg in REQUIRED_ARGS.get(name, []):
            if arg not in op:
                raise MappingError(f"{label}: op {name!r} needs {arg!r}")
        refs = [op] if name == "col" else (op["sources"] if name == "text" else [])
        for ref in refs:
            ref.setdefault("source", sources[0] if len(sources) == 1 else None)
            if ref["source"] not in sources or "name" not in ref:
                raise MappingError(f"{label}: needs a source from {sources} and a column name")
        if name in ("vocab", "find_vocab") and spec is not None:
            if op["name"] not in spec.vocabularies:
                raise MappingError(f"{label}: vocabulary {op['name']!r} is not used by the schema ({sorted(spec.vocabularies)})")
            if name == "find_vocab" and len(spec.vocabularies[op["name"]].synonyms) > BIG_VOCAB:
                raise MappingError(f"{label}: vocabulary {op['name']!r} is too large to scan in text; use classify on a category column")
        if name == "classify" and spec is not None and op["vocabulary"] not in spec.vocabularies:
            raise MappingError(f"{label}: vocabulary {op['vocabulary']!r} is not used by the schema")
        if name == "hash" and op["normalize"] not in HASH_NORMALIZERS:
            raise MappingError(f"{label}: hash normalize must be one of {HASH_NORMALIZERS}")
        if name == "money" and "currency" not in op and "currency_from" not in op:
            raise MappingError(f"{label}: money needs currency or currency_from")
        if name == "regex":
            try:
                re.compile(op["pattern"])
            except re.error as e:
                raise MappingError(f"{label}: bad regex: {e}") from e
    if any(op["op"] in START_OPS for op in ops[1:]):
        raise MappingError(f"{label}: col, const and text may only start a pipeline")


def validate_mapping(mapping: dict, spec=None, allow_classify: bool = False) -> dict:
    """Check a mapping before it runs. Returns it with a missing `source` filled in when there is only one."""
    for key in ("vertical", "sources", "fields"):
        if key not in mapping:
            raise MappingError(f"mapping lacks {key!r}")
    sources = mapping["sources"]
    if len(sources) > 1 and not mapping.get("merge"):
        raise MappingError("several sources need a merge")
    for fname, ops in mapping["fields"].items():
        if spec is not None and fname not in spec.fields:
            raise MappingError(f"field {fname!r} is not in the target spec")
        _check_pipeline(f"field {fname!r}", ops, sources, spec)
    for fname, e in mapping.get("enrich", {}).items():
        if spec is not None and fname not in spec.fields:
            raise MappingError(f"enrich: field {fname!r} is not in the target spec")
        if e.get("mode") not in ("off", "fill_empty", "suggest_only", "reconcile"):
            raise MappingError(f"enrich {fname!r}: bad mode {e.get('mode')!r}")
        _check_pipeline(f"enrich {fname!r}", e.get("pipeline"), sources, spec, allow_classify)
    return mapping


@dataclass
class RunStats:
    rows_in: int = 0
    rows_out: int = 0
    unmatched: int = 0
    duplicate_keys: int = 0
    confirmed: int = 0  # enrichment found what the customer had provided
    invalid_suggestions: int = 0  # enrichment found a value the schema does not accept; dropped


def _eval(ops: list, ctx: dict, vocabs: dict):
    first = ops[0]
    if first["op"] == "col":
        v = ctx.get(first["source"], {}).get(first["name"])
    elif first["op"] == "text":
        parts = [str(ctx.get(r["source"], {}).get(r["name"])).strip() for r in first["sources"]
                 if is_filled(ctx.get(r["source"], {}).get(r["name"]))]
        v = "\n".join(parts) if parts else None
    else:
        v = first["value"]
    for op in ops[1:]:
        name = op["op"]
        v = CONTEXT_OPS[name](v, op, ctx, vocabs) if name in CONTEXT_OPS else OPS[name](v, op)
    return v


def _same(a, b, vocab) -> bool:
    """Do a provided and a suggested value say the same thing? Compared after vocabulary normalisation."""
    if vocab is not None:
        a, b = vocab.normalize(a) or a, vocab.normalize(b) or b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return float(a) == float(b)
    return " ".join(str(a).lower().split()) == " ".join(str(b).lower().split())


def _enrich(out: dict, ctx: dict, mapping: dict, spec, vocabs: dict, stats) -> None:
    """Add values found in free text or by classification. A provided value is never overwritten unless a
    reconcile decision made once from a sample says the suggestion wins; either way the other value is kept
    in the row's `_extension`."""
    ext = {}
    for field, e in mapping.get("enrich", {}).items():
        mode = e["mode"]
        if mode == "off":
            continue
        s = _eval(e["pipeline"], ctx, vocabs)
        if not is_filled(s):
            continue
        fspec = spec.fields[field] if spec is not None else None
        if fspec is not None and not is_valid(fspec, s, vocabs):
            stats.invalid_suggestions += 1
            continue
        vocab = vocabs.get((fspec or {}).get("vocabulary") or (fspec or {}).get("lookup"))
        p = out.get(field)
        if is_filled(p):
            if _same(p, s, vocab):
                stats.confirmed += 1
            elif mode == "reconcile" and e.get("winner") == "suggested":
                out[field] = s
                ext[field] = {"action": "replaced", "provided": p, "suggested": s}
            else:
                ext[field] = {"action": "kept_provided", "provided": p, "suggested": s}
        elif mode == "suggest_only":
            ext[field] = {"action": "suggested", "suggested": s}
        else:
            out[field] = s
            ext[field] = {"action": "filled", "suggested": s}
    if ext:
        out["_extension"] = ext


def run(mapping: dict, sources: dict[str, Source], stats: RunStats | None = None, spec=None) -> Iterator[tuple[dict, dict]]:
    """Yield (raw context, output row) for every output row. `spec` supplies vocabularies and field types."""
    vocabs = spec.vocabularies if spec is not None else {}
    stats = stats if stats is not None else RunStats()
    merge = mapping.get("merge")
    lookup: dict = {}
    if merge:
        primary = merge["primary"]
        (other,) = [s for s in mapping["sources"] if s != primary]
        for row in read_rows(sources[other]):
            k = norm(row.get(merge["key"][other]))
            if k is None:
                continue
            if k in lookup:
                stats.duplicate_keys += 1
            else:
                lookup[k] = row
    else:
        primary = mapping["sources"][0]
    for row in read_rows(sources[primary]):
        stats.rows_in += 1
        ctx = {primary: row}
        if merge:
            match = lookup.get(norm(row.get(merge["key"][primary])))
            if match is None:
                stats.unmatched += 1
                if merge.get("how", "left") == "inner":
                    continue
                match = {}
            ctx[other] = match
        stats.rows_out += 1
        out = {f: _eval(ops, ctx, vocabs) for f, ops in mapping["fields"].items()}
        if mapping.get("enrich"):
            _enrich(out, ctx, mapping, spec, vocabs, stats)
        yield ctx, out
