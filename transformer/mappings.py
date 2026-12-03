"""A locked mapping in plain words, and what changed between two versions.

A mapping is data: for each target field a short pipeline of fixed operations (see transform.OPS_DOC). This module turns it into sentences a person
or an assistant can read ("price: from column price_eur of catalog; read as a number, comma as decimal mark") and compares two versions line by
line. It only reads the mapping; it never runs it and never sees rows. Values inside a mapping (a translation table, a fixed value) are shown as they
are, because they are the customer's own spellings, so this text goes only to the customer whose mapping it is and to the operator.
"""
import json

MAX_PAIRS = 6  # how many entries of a translation table are written out


def _q(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _step(op: dict) -> str:
    kind = op.get("op")
    if kind == "col":
        return f'the column "{op.get("name")}" of {op.get("source")}'
    if kind == "const":
        return f"the fixed value {_q(op.get('value'))}"
    if kind == "text":
        cols = ", ".join(f'"{c.get("name")}" of {c.get("source")}' for c in op.get("sources", []))
        return f"free text put together from {cols}"
    if kind == "strip":
        return "spaces around it removed"
    if kind in ("lower", "upper", "title"):
        return {"lower": "lower case", "upper": "upper case", "title": "title case"}[kind]
    if kind == "number":
        return "read as a number" + (", comma as the decimal mark" if op.get("decimal") == "," else "")
    if kind == "regex":
        return f"the part that matches {_q(op.get('pattern'))}" + (f" (group {op['group']})" if op.get("group") else "")
    if kind == "split":
        return f"split at {_q(op.get('sep'))}, part number {op.get('index', 0) + 1}"
    if kind == "replace":
        return f"{_q(op.get('old'))} replaced by {_q(op.get('new'))}"
    if kind == "map":
        pairs = list((op.get("values") or {}).items())
        shown = ", ".join(f"{_q(k)} to {_q(v)}" for k, v in pairs[:MAX_PAIRS])
        more = f" and {len(pairs) - MAX_PAIRS} more" if len(pairs) > MAX_PAIRS else ""
        return f"translated ({shown}{more})" if pairs else "translated (empty table)"
    if kind == "default":
        return f"empty values replaced by {_q(op.get('value'))}"
    if kind == "prefix":
        return f"{_q(op.get('value'))} put in front"
    if kind == "suffix":
        return f"{_q(op.get('value'))} added at the end"
    if kind == "bool":
        return "read as yes or no"
    if kind == "epoch":
        return f"time converted to {op.get('to', 'iso')}"
    if kind == "hash":
        return f"hashed (SHA-256) after cleaning it as {op.get('normalize')}"
    if kind == "find_vocab":
        return f'a value of the list "{op.get("name")}" looked for in the text'
    if kind == "find_terms":
        return f"one of {len(op.get('terms') or {})} terms looked for in the text"
    if kind == "classify":
        return f'sorted into the categories of "{op.get("vocabulary")}"'
    if kind == "vocab":
        return f'spelling made to match the list "{op.get("name")}"'
    if kind == "money":
        return f"written as a price in {op.get('currency') or 'the currency of a column'}"
    return str(kind)


def field_line(ops: list) -> str:
    """One field's pipeline as a sentence: where it starts, then what is done to it."""
    if not ops:
        return "nothing"
    return "; ".join([f"from {_step(ops[0])}"] + [_step(o) for o in ops[1:]])


def lines(mapping: dict) -> dict[str, str]:
    """{'sources': ..., 'join': ..., 'field <name>': ...}: one sentence per part, in a stable order, so two versions can be compared."""
    out = {"sources": ", ".join(mapping.get("sources", [])) or "none"}
    merge = mapping.get("merge")
    if merge:
        keys = ", ".join(f'"{c}" of {s}' for s, c in (merge.get("key") or {}).items())
        out["join"] = f"matched on {keys}; {merge.get('primary')} sets the rows"
    for name, ops in (mapping.get("fields") or {}).items():
        out[f"field {name}"] = field_line(ops)
    return out


def explain(mapping: dict, meta: dict | None = None, target_fields: list[str] | None = None) -> str:
    """The mapping as readable text. `target_fields` (the schema's field names) lets it also list the fields nothing fills."""
    meta = meta or {}
    parts = lines(mapping)
    text = [f"Files used: {parts.pop('sources')}."]
    if "join" in parts:
        text.append(f"The files are {parts.pop('join')}.")
    text.append("Each target field is filled like this:")
    for key, sentence in parts.items():
        text.append(f"  {key[6:]}: {sentence}")
    if target_fields is not None:
        empty = [f for f in target_fields if f not in (mapping.get("fields") or {})]
        if empty:
            text.append("No source feeds these fields, so they stay empty: " + ", ".join(empty) + ".")
    if meta.get("score") is not None:
        text.append(f"Checked quality score when it was signed off: {meta['score']:.2f}.")
    return "\n".join(text)


def diff(old: dict, new: dict) -> list[str]:
    """What differs between two mappings, one line per part; an empty list means the mappings read the same."""
    a, b = lines(old), lines(new)
    out = []
    for key in [*a, *[k for k in b if k not in a]]:
        label = key[6:] if key.startswith("field ") else key
        if key not in b:
            out.append(f"removed {label}: it was {a[key]}")
        elif key not in a:
            out.append(f"added {label}: {b[key]}")
        elif a[key] != b[key]:
            out.append(f"changed {label}: was {a[key]}; now {b[key]}")
    return out
