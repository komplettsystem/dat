"""Target schemas, controlled vocabularies and per-customer rules, all read from `config/`.

Nothing about a schema or a list of allowed values lives in code: a person edits a JSON file, commits it
to git, and the next run uses it. See config/FORMAT.md for the file formats.
"""
import hashlib
import json
import re
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path

FIELD_TYPES = {"string", "number", "integer", "boolean", "enum", "url", "datetime", "date", "money", "json"}
VOCAB_KINDS = {"closed", "reference", "pattern"}
SCHEMA_KINDS = {"catalog", "events", "leads"}
FIELD_KEYS = {"type", "required", "required_when", "description", "vocabulary", "values", "max_length", "pattern", "repeated", "note", "open", "lookup", "personal"}
PROMPT_INLINE_LIMIT = 40  # larger vocabularies are summarised in prompts, not listed


class ConfigError(ValueError):
    pass


NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$")


def safe_name(name: str, what: str = "name") -> str:
    """Names become file names. Refuse anything that could point somewhere else (../, slashes)."""
    if not isinstance(name, str) or not NAME.match(name) or ".." in name:
        raise ConfigError(f"bad {what} {name!r}: letters, digits, _ . - only")
    return name


def _key(s: str) -> str:
    return " ".join(str(s).strip().lower().split())


class TermScanner:
    """Finds known terms in free text: whole words only, case-insensitive, longest term first."""

    def __init__(self, terms: dict):
        self.terms = {_key(k): v for k, v in terms.items() if len(_key(k)) >= 2 and not _key(k).isdigit()}
        keys = sorted(self.terms, key=len, reverse=True)
        self.rx = re.compile(r"(?<!\w)(" + "|".join(re.escape(k) for k in keys) + r")(?!\w)", re.IGNORECASE) if keys else None

    def find(self, text, mode: str = "unique"):
        """`unique`: the value if exactly one distinct value occurs, else None. `first`: the earliest one."""
        if self.rx is None or not isinstance(text, str):
            return None
        hits = [(m.start(), self.terms[_key(m.group(1))]) for m in self.rx.finditer(text)]
        if not hits:
            return None
        if mode == "first":
            return min(hits)[1]
        values = {v for _, v in hits}
        return values.pop() if len(values) == 1 else None


@dataclass
class Vocabulary:
    name: str
    kind: str
    description: str = ""
    canonical: list = field(default_factory=list)
    synonyms: dict = field(default_factory=dict)  # normalised raw spelling -> canonical value
    pattern: str | None = None

    def normalize(self, value):
        """The canonical value for a raw spelling, or None when the vocabulary does not know it."""
        if isinstance(value, bool) or value is None:
            return None
        return self.synonyms.get(_key(value))

    def find(self, text, mode: str = "unique"):
        if not hasattr(self, "_scanner"):
            self._scanner = TermScanner(self.synonyms)
        return self._scanner.find(text, mode)

    def contains(self, value) -> bool:
        if self.kind == "pattern":
            return isinstance(value, str) and re.search(self.pattern, value) is not None
        return isinstance(value, str) and value in self._canonical_set

    @property
    def _canonical_set(self) -> set:
        if not hasattr(self, "_set"):
            self._set = set(self.canonical)
        return self._set

    def for_prompt(self) -> dict:
        if self.kind == "pattern":
            return {"kind": "pattern", "pattern": self.pattern}
        if len(self.canonical) <= PROMPT_INLINE_LIMIT:
            by = {}
            for raw, canon in self.synonyms.items():
                if raw != _key(canon):
                    by.setdefault(canon, []).append(raw)
            return {"kind": self.kind, "values": {c: by.get(c, []) for c in self.canonical}}
        return {"kind": self.kind, "entries": len(self.canonical), "examples": self.canonical[:8],
                "note": "too large to list; use the `vocab` op to normalise, do not invent values"}


@dataclass
class Rules:
    """What a person has written down about one customer: see config/FORMAT.md."""
    customer: str = "default"
    hints: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)
    pins: dict = field(default_factory=dict)
    synonyms: dict = field(default_factory=dict)
    merge: dict | None = None
    notes: str = ""
    enrichment: dict = field(default_factory=dict)  # field -> off | fill_empty | suggest_only | reconcile
    mask_columns: list = field(default_factory=list)  # column names holding personal values the built-in rules do not recognise, hidden from the model
    output_format: str = ""  # this customer's default result format (csv, xlsx, jsonl, parquet); a run can ask for another. Not part of the mapping
    category_as: str = ""  # this customer's way of writing a Google product category: path or id; empty means the service's. Not part of the mapping
    plan: str = ""  # a name from config/plans.json; not part of the mapping, so changing it never forces a recheck

    def for_prompt(self) -> dict:
        return {"hints": self.hints, "sources": self.sources, "pinned_fields": sorted(self.pins), "notes": self.notes}

    def structural_hash_input(self) -> dict:
        """Everything that changes the mapping itself. Synonyms are left out: they act at run time."""
        return {"hints": self.hints, "sources": self.sources, "pins": self.pins, "merge": self.merge, "notes": self.notes,
                "enrichment": self.enrichment}


@dataclass
class Spec:
    schema_id: str
    vertical: str
    kind: str
    family: str
    description: str
    fields: dict
    vocabularies: dict[str, Vocabulary]
    rules: Rules
    config_hash: str = ""
    base_hash: str = ""  # the settings without the customer's own pins: when only these change, what the model proposed for the text search still stands

    def for_prompt(self) -> dict:
        used = {f[k] for f in self.fields.values() for k in ("vocabulary", "lookup") if k in f}
        return {"schema": self.schema_id, "vertical": self.vertical, "description": self.description, "fields": self.fields,
                "vocabularies": {n: self.vocabularies[n].for_prompt() for n in sorted(used)}}


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path}: not valid JSON: {e}") from e


def parse_vocabulary(data: dict, where: str = "vocabulary") -> Vocabulary:
    name = data.get("name")
    if not name:
        raise ConfigError(f"{where}: missing name")
    kind = data.get("kind")
    if kind not in VOCAB_KINDS:
        raise ConfigError(f"{where}: kind must be one of {sorted(VOCAB_KINDS)}")
    v = Vocabulary(name, kind, data.get("description", ""))
    if kind == "pattern":
        try:
            re.compile(data["pattern"])
        except (KeyError, re.error) as e:
            raise ConfigError(f"{where}: pattern vocabulary needs a valid `pattern`: {e}") from e
        v.pattern = data["pattern"]
        return v
    values = data.get("values")
    if not values:
        raise ConfigError(f"{where}: no values")
    if isinstance(values, list):
        values = {x: [] for x in values}
    for canon, syns in values.items():
        v.canonical.append(canon)
        for raw in [canon, *syns]:
            k = _key(raw)
            if k in v.synonyms and v.synonyms[k] != canon:
                raise ConfigError(f"{where}: {raw!r} is a spelling of both {v.synonyms[k]!r} and {canon!r}")
            v.synonyms[k] = canon
    return v


def parse_schema_fields(schema_id: str, fields: dict) -> list[str]:
    errors = []
    for name, f in fields.items():
        at = f"{schema_id}.{name}"
        if f.get("type") not in FIELD_TYPES:
            errors.append(f"{at}: type must be one of {sorted(FIELD_TYPES)}")
        for k in f:
            if k not in FIELD_KEYS:
                errors.append(f"{at}: unknown key {k!r}")
        if f.get("type") == "enum" and not (f.get("values") or f.get("vocabulary")):
            errors.append(f"{at}: enum needs `values` or `vocabulary`")
        if "pattern" in f:
            try:
                re.compile(f["pattern"])
            except re.error as e:
                errors.append(f"{at}: bad pattern: {e}")
        if "required" in f and not isinstance(f["required"], bool):
            errors.append(f"{at}: required must be true or false")
    return errors


def load_rules(config_dir: Path, customer: str | None) -> Rules:
    if customer is None:
        return Rules()
    path = Path(config_dir) / "customers" / f"{safe_name(customer, 'customer')}.json"
    data = _read(path)
    known = {"customer", "description", "hints", "sources", "pins", "synonyms", "merge", "notes", "enrichment", "plan", "mask_columns", "output_format", "category_as"}
    modes = {"off", "fill_empty", "suggest_only", "reconcile"}
    bad_modes = {f: m for f, m in data.get("enrichment", {}).items() if m not in modes}
    if bad_modes:
        raise ConfigError(f"{path}: enrichment modes must be one of {sorted(modes)}, got {bad_modes}")
    extra = set(data) - known
    if extra:
        raise ConfigError(f"{path}: unknown keys {sorted(extra)}")
    for src, rule in data.get("sources", {}).items():
        if isinstance(rule, dict) and "sheet" in rule and not isinstance(rule["sheet"], str):
            raise ConfigError(f"{path}: sources.{src}.sheet must be a sheet name")
        if isinstance(rule, dict) and "header_row" in rule and not (isinstance(rule["header_row"], int) and not isinstance(rule["header_row"], bool) and rule["header_row"] >= 1):
            raise ConfigError(f"{path}: sources.{src}.header_row must be a row number, 1 or more")
    from .config import OUTPUT_FORMATS
    if data.get("output_format", "") not in ("", *OUTPUT_FORMATS):
        raise ConfigError(f"{path}: output_format must be one of {list(OUTPUT_FORMATS)}")
    if data.get("category_as", "") not in ("", "path", "id"):
        raise ConfigError(f"{path}: category_as must be path or id")
    if not isinstance(data.get("mask_columns", []), list) or not all(isinstance(c, str) for c in data.get("mask_columns", [])):
        raise ConfigError(f"{path}: mask_columns must be a list of column names")
    return Rules(customer=data.get("customer", customer), hints=data.get("hints", {}), sources=data.get("sources", {}),
                 pins=data.get("pins", {}), synonyms=data.get("synonyms", {}), merge=data.get("merge"), notes=data.get("notes", ""),
                 enrichment=data.get("enrichment", {}), plan=data.get("plan", ""), mask_columns=data.get("mask_columns", []), output_format=data.get("output_format", ""), category_as=data.get("category_as", ""))


def schema_path(config_dir: str | Path, schema_id: str, customer: str | None = None, own_dir: str | Path | None = None) -> Path | None:
    """The file of a schema: the customer's own (own_dir/<customer>/<id>.json) when it has one, else the shipped one in config/schemas. None when there is none."""
    name = f"{safe_name(schema_id, 'schema')}.json"
    for path in ([Path(own_dir) / safe_name(customer, "customer") / name] if own_dir and customer else []) + [Path(config_dir) / "schemas" / name]:
        if path.exists():
            return path
    return None


def build_spec(config_dir: str | Path, schema_id: str, customer: str | None = None, own_dir: str | Path | None = None, job_pins: dict | None = None) -> Spec:
    config_dir = Path(config_dir)
    path = schema_path(config_dir, schema_id, customer, own_dir)
    if path is None:
        raise ConfigError(f"no schema {schema_id!r}")  # no file path: a customer sees this answer
    data = _read(path)
    errors = parse_schema_fields(schema_id, data.get("fields", {}))
    if errors:
        raise ConfigError("; ".join(errors))
    rules = load_rules(config_dir, customer)
    if job_pins:  # what a customer chose for one job: it joins the rules (and so the settings hash) and wins over the customer's own pins
        rules = dataclasses.replace(rules, pins={**rules.pins, **job_pins})
    vocabs = {}
    for fname, f in data["fields"].items():
      for key in ("vocabulary", "lookup"):
        vn = f.get(key)
        if vn and vn not in vocabs:
            vpath = config_dir / "vocabularies" / f"{vn}.json"
            if not vpath.exists():
                raise ConfigError(f"{schema_id}.{fname}: vocabulary {vn!r} does not exist ({vpath})")
            vocabs[vn] = parse_vocabulary(_read(vpath), str(vpath))
    for vn, extra in rules.synonyms.items():
        if vn not in vocabs:
            raise ConfigError(f"customer {rules.customer!r}: synonyms for {vn!r}, which {schema_id} does not use")
        for canon, raws in extra.items():
            if canon not in vocabs[vn].canonical:
                raise ConfigError(f"customer {rules.customer!r}: {canon!r} is not a value of {vn!r}")
            for raw in raws:
                vocabs[vn].synonyms[_key(raw)] = canon
    for fname in [*rules.pins, *rules.enrichment]:
        if fname not in data["fields"]:
            raise ConfigError(f"customer {rules.customer!r}: field {fname!r} is not in {schema_id}")
    digest = hashlib.sha256(json.dumps({"fields": data["fields"], "rules": rules.structural_hash_input()}, sort_keys=True).encode()).hexdigest()[:16]
    base = hashlib.sha256(json.dumps({"fields": data["fields"], "rules": {k: v for k, v in rules.structural_hash_input().items() if k != "pins"}},
                                     sort_keys=True).encode()).hexdigest()[:16]
    return Spec(schema_id, data.get("vertical", ""), data.get("kind", "catalog"), data.get("family", "own"),
                data.get("description", ""), data["fields"], vocabs, rules, digest, base)


def check_config(config_dir: str | Path) -> list[str]:
    """Every problem found in a config directory, as readable lines. Empty means it is consistent."""
    config_dir = Path(config_dir)
    errors = []
    vocab_names = set()
    for path in sorted((config_dir / "vocabularies").glob("*.json")):
        try:
            v = parse_vocabulary(_read(path), str(path))
            if v.name != path.stem:
                errors.append(f"{path}: name {v.name!r} must equal the file name")
            vocab_names.add(v.name)
        except ConfigError as e:
            errors.append(str(e))
    for path in sorted((config_dir / "schemas").glob("*.json")):
        try:
            data = _read(path)
        except ConfigError as e:
            errors.append(str(e))
            continue
        if data.get("schema") != path.stem:
            errors.append(f"{path}: `schema` must equal the file name {path.stem!r}")
        if data.get("kind") not in SCHEMA_KINDS:
            errors.append(f"{path}: kind must be one of {sorted(SCHEMA_KINDS)}")
        if not data.get("vertical"):
            errors.append(f"{path}: missing vertical")
        if data.get("family") != "own" and not data.get("sources"):
            errors.append(f"{path}: a schema taken from Google or Meta must list its `sources` (url, retrieved)")
        if not data.get("fields"):
            errors.append(f"{path}: no fields")
        errors += parse_schema_fields(path.stem, data.get("fields", {}))
        for fname, f in data.get("fields", {}).items():
            for key in ("vocabulary", "lookup"):
                if f.get(key) and f[key] not in vocab_names:
                    errors.append(f"{path.stem}.{fname}: vocabulary {f[key]!r} has no file")
    from .plans import load_plans
    plans = None
    try:
        plans = load_plans(config_dir)
    except ConfigError as e:
        errors.append(str(e))
    for path in sorted((config_dir / "customers").glob("*.json")):
        try:
            rules = load_rules(config_dir, path.stem)
            if rules.plan and plans is not None and rules.plan not in plans.plans:
                errors.append(f"{path}: plan {rules.plan!r} is not in plans.json ({sorted(plans.plans)})")
            elif rules.plan and plans is None and not (config_dir / "plans.json").exists():
                errors.append(f"{path}: names plan {rules.plan!r} but there is no plans.json")
        except ConfigError as e:
            errors.append(str(e))
    from .jobs import load_job
    schema_ids = {p.stem for p in (config_dir / "schemas").glob("*.json")}
    customers = {p.stem for p in (config_dir / "customers").glob("*.json")}
    for path in sorted((config_dir / "jobs").glob("*.json")):
        try:
            job = load_job(config_dir, path.stem)
        except ConfigError as e:
            errors.append(str(e))
            continue
        if job.schema not in schema_ids:
            errors.append(f"{path}: schema {job.schema!r} has no file")
        if job.customer not in customers:
            errors.append(f"{path}: customer {job.customer!r} has no file in config/customers")
        elif job.schema in schema_ids:
            try:
                build_spec(config_dir, job.schema, job.customer)  # the customer's pins, synonyms and enrichment must fit the schema its job uses
            except ConfigError as e:
                errors.append(f"job {job.job}: {e}")
    return errors


OWN_SCHEMA_KEYS = {"schema", "kind", "description", "fields"}
OWN_MAX_FIELDS, OWN_MAX_VALUES, OWN_MAX_TEXT = 200, 200, 500
FIELD_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")


def check_own_schema(config_dir: str | Path, doc) -> dict:
    """A schema a customer brings, checked and normalised (family own, vertical custom), or a ConfigError that says what to fix.

    Customer files are limited more tightly than the operator's: no regular expressions (one that backtracks badly would hang a run, and Python
    has no time limit for them), bounded sizes, and vocabularies only by the names of the shipped lists."""
    config_dir = Path(config_dir)
    if not isinstance(doc, dict):
        raise ConfigError("a schema is a JSON object with schema, kind, description and fields")
    extra = set(doc) - OWN_SCHEMA_KEYS
    if extra:
        raise ConfigError(f"unknown keys {sorted(extra)}: a schema of your own has schema, kind, description and fields")
    sid = safe_name(doc.get("schema"), "schema")
    if len(sid) > 60:
        raise ConfigError("the schema name may have at most 60 characters")
    if (config_dir / "schemas" / f"{sid}.json").exists():
        raise ConfigError(f"{sid!r} is the name of a shipped schema; choose another name")
    if doc.get("kind") not in SCHEMA_KINDS:
        raise ConfigError(f"kind must be one of {sorted(SCHEMA_KINDS)}")
    description = doc.get("description", "")
    if not isinstance(description, str) or len(description) > OWN_MAX_TEXT:
        raise ConfigError(f"description must be text of at most {OWN_MAX_TEXT} characters")
    fields = doc.get("fields")
    if not isinstance(fields, dict) or not 1 <= len(fields) <= OWN_MAX_FIELDS:
        raise ConfigError(f"fields must name between 1 and {OWN_MAX_FIELDS} fields")
    vocabularies = {p.stem for p in (config_dir / "vocabularies").glob("*.json")}
    errors = []
    for name, f in fields.items():
        at = f"{sid}.{name}"
        if not FIELD_NAME.match(str(name)):
            errors.append(f"{at}: a field name starts with a letter and uses letters, digits and _ . - only (at most 64 characters)")
        if not isinstance(f, dict):
            errors.append(f"{at}: must be an object with at least a type")
            continue
        errors += parse_schema_fields(sid, {name: f})
        if "pattern" in f:
            errors.append(f"{at}: patterns (regular expressions) are not available in your own schema; use an enum with `values`, or max_length")
        for key in ("description", "note", "required_when"):
            if key in f and (not isinstance(f[key], str) or len(f[key]) > OWN_MAX_TEXT):
                errors.append(f"{at}: {key} must be text of at most {OWN_MAX_TEXT} characters")
        for key in ("repeated", "open", "personal"):
            if key in f and not isinstance(f[key], bool):
                errors.append(f"{at}: {key} must be true or false")
        if "max_length" in f and (isinstance(f["max_length"], bool) or not isinstance(f["max_length"], int) or not 1 <= f["max_length"] <= 10000):
            errors.append(f"{at}: max_length must be a whole number from 1 to 10000")
        if "values" in f:
            v = f["values"]
            if not isinstance(v, list) or not 1 <= len(v) <= OWN_MAX_VALUES or not all(isinstance(x, str) and 1 <= len(x) <= 100 for x in v):
                errors.append(f"{at}: values must be a list of 1 to {OWN_MAX_VALUES} texts of at most 100 characters")
        for key in ("vocabulary", "lookup"):
            if key in f and f[key] not in vocabularies:
                errors.append(f"{at}: {key} {f[key]!r} is not one of the shipped lists")
    if errors:
        raise ConfigError("; ".join(errors[:8]) + (f"; and {len(errors) - 8} more" if len(errors) > 8 else ""))
    return {"schema": sid, "vertical": "custom", "kind": doc["kind"], "family": "own", "description": description, "fields": fields}
