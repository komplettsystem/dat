"""Judge transformed rows: structure first (deterministic), meaning second (model, optional)."""
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from .config import Config

_URL = re.compile(r"^https?://\S+$")
_MONEY = re.compile(r"^\d+(\.\d+)? [A-Z]{3}$")


def is_filled(v) -> bool:
    return v is not None and not (isinstance(v, str) and v.strip() == "")


def _json_ok(v) -> bool:
    if isinstance(v, (dict, list)):
        return True
    try:
        return isinstance(json.loads(v), (dict, list))
    except (TypeError, ValueError):
        return False


def is_valid(fspec: dict, v, vocabs: dict | None = None) -> bool:
    t = fspec["type"]
    vocab = (vocabs or {}).get(fspec.get("vocabulary"))
    if "vocabulary" in fspec and vocab is None:
        raise ValueError(f"vocabulary {fspec['vocabulary']!r} was not loaded")
    if t == "number":
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
    elif t == "integer":
        ok = (isinstance(v, int) and not isinstance(v, bool)) or (isinstance(v, float) and v.is_integer())
    elif t == "boolean":
        ok = isinstance(v, bool)
    elif t == "enum":
        ok = (vocab.contains(v) or (fspec.get("open", False) and isinstance(v, str))) if vocab else v in fspec["values"]
    elif t == "money":
        ok = isinstance(v, str) and bool(_MONEY.match(v))
    elif t == "date":
        try:
            date.fromisoformat(v)
            ok = isinstance(v, str)
        except (TypeError, ValueError):
            ok = False
    elif t == "json":
        ok = _json_ok(v)
    elif t == "url":
        ok = isinstance(v, str) and bool(_URL.match(v))
    elif t == "datetime":
        try:
            datetime.fromisoformat(v)
            ok = isinstance(v, str)
        except (TypeError, ValueError):
            ok = False
    elif t == "string":
        ok = isinstance(v, str)
    else:
        raise ValueError(f"unknown field type {t!r}")
    if ok and t != "enum" and vocab is not None:
        ok = vocab.contains(v) or (fspec.get("open", False) and isinstance(v, str))
    if ok and "max_length" in fspec:
        ok = isinstance(v, str) and len(v) <= fspec["max_length"]
    if ok and "pattern" in fspec:
        ok = isinstance(v, str) and re.search(fspec["pattern"], v) is not None
    return ok


@dataclass
class FieldReport:
    name: str
    required: bool
    mapped: bool
    fill_rate: float = 0.0
    valid_rate: float = 0.0
    structural_score: float = 0.0
    semantic_score: float | None = None
    semantic_reason: str = ""
    score: float = 0.0
    bad_examples: list = field(default_factory=list)


@dataclass
class Report:
    fields: dict[str, FieldReport]
    rows: int
    score: float
    good: bool
    problems: list[str]
    merge: dict | None = None  # rows, unmatched, duplicate_keys of the join, when there is one

    def for_prompt(self) -> dict:
        return {
            "score": round(self.score, 3),
            "problems": self.problems,
            "fields": {
                n: {"required": f.required, "mapped": f.mapped, "fill_rate": round(f.fill_rate, 3),
                    "valid_rate": round(f.valid_rate, 3), "score": round(f.score, 3),
                    "semantic_reason": f.semantic_reason, "bad_examples": f.bad_examples}
                for n, f in self.fields.items() if f.mapped or f.required  # a big schema has hundreds of unmapped optional fields: nothing to repair there
            },
        }


def redact_problem(problem: str) -> str:
    """A problem line without the model's reason, which may quote customer values: it stays in memory and in the expiring details."""
    return re.sub(r"(, semantic [0-9.]+):.*$", r"\1", problem)


def structural_reports(sample_rows: list, spec, mapping: dict) -> dict[str, FieldReport]:
    reports = {}
    for name, fspec in spec.fields.items():
        req = bool(fspec.get("required"))
        enriched = mapping.get("enrich", {}).get(name, {}).get("mode", "off") != "off"
        if name not in mapping["fields"] and not enriched:
            reports[name] = FieldReport(name, req, False)
            continue
        vals = [out.get(name) for _, out in sample_rows]
        filled = [v for v in vals if is_filled(v)]
        bad = [v for v in filled if not is_valid(fspec, v, spec.vocabularies)]
        fill = len(filled) / len(vals) if vals else 0.0
        valid = (len(filled) - len(bad)) / len(filled) if filled else 0.0
        reports[name] = FieldReport(
            name, req, True, fill, valid,
            structural_score=valid * (fill if req else 1.0),
            bad_examples=list(dict.fromkeys(map(str, bad)))[:5],
        )
        reports[name].score = reports[name].structural_score
    return reports


def distinct_values(sample_rows: list, name: str, limit: int = 15) -> list:
    seen = []
    for _, out in sample_rows:
        v = out.get(name)
        if is_filled(v) and v not in seen:
            seen.append(v)
            if len(seen) >= limit:
                break
    return seen


def validate(sample_rows: list, spec, mapping: dict, cfg: Config, brain=None, merge_stats=None) -> Report:
    """Without `brain` only structure is checked and no model call is made."""
    fields = structural_reports(sample_rows, spec, mapping)
    if brain is not None:
        to_review = {n: distinct_values(sample_rows, n) for n, f in fields.items() if f.mapped}
        to_review = {n: v for n, v in to_review.items() if v}
        verdicts = brain.review_fields(spec, to_review)
        for n, (score, reason) in verdicts.items():
            fields[n].semantic_score = score
            fields[n].semantic_reason = reason
            fields[n].score = min(fields[n].structural_score, score)
    problems = []
    for n, f in fields.items():
        if not f.mapped:
            if f.required:
                problems.append(f"required field {n!r} is not mapped")
            continue
        limit = cfg_threshold(cfg, f)
        if f.score < limit:
            why = f"fill rate {f.fill_rate:.2f}, valid rate {f.valid_rate:.2f}"
            if f.semantic_score is not None and f.semantic_score < limit:
                why += f", semantic {f.semantic_score:.2f}: {f.semantic_reason}"
            problems.append(f"field {n!r} scores {f.score:.2f} < {limit}: {why}")
    merge = None
    if merge_stats is not None and mapping.get("merge") and merge_stats.rows_in:
        merge = {"rows": merge_stats.rows_in, "unmatched": merge_stats.unmatched, "duplicate_keys": merge_stats.duplicate_keys}
        share = 1 - merge_stats.unmatched / merge_stats.rows_in
        if share < cfg.merge_min_match:
            m = mapping["merge"]
            problems.append(f"only {share:.0%} of the rows of {m['primary']!r} found a partner row in the other source "
                            f"(merge key {m['key']}); this may be the wrong key, or the feeds do not cover the same products")
    scored = [f.score for f in fields.values() if f.required or f.mapped]
    score = sum(scored) / len(scored) if scored else 0.0
    good = not problems and score >= cfg.overall_threshold
    if not good and not problems:
        problems.append(f"mean field score {score:.2f} < {cfg.overall_threshold}")
    return Report(fields, len(sample_rows), score, good, problems, merge)


def cfg_threshold(cfg: Config, f: FieldReport) -> float:
    return cfg.field_threshold if f.required else cfg.optional_threshold
