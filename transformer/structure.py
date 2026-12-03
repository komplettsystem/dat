"""Does a new file still fit the mapping that was made for an earlier one? Names of columns only, never values: `store/` keeps no customer rows.

A mapping reads certain columns. When every one of them is still in the new file, the saved mapping runs as it is (it is checked like any reused mapping)
and the columns it does not read are reported afterwards. When one is gone, nothing is run and the customer is asked: a column that looks like
its new name is shown as a suggestion, never assumed (a price and a list price both pass a price check)."""
import difflib
import re
from dataclasses import dataclass, field

SUGGEST_MIN = 0.6  # how alike two column names must be for the second to be offered as the first one's new name
LIST_MAX = 8  # columns named in one sentence; the rest is counted


def _walk(node, sources: set, found: set) -> None:
    if isinstance(node, dict):
        if isinstance(node.get("name"), str) and node.get("source") in sources:
            found.add((node["source"], node["name"]))
        for v in node.values():
            _walk(v, sources, found)
    elif isinstance(node, list):
        for v in node:
            _walk(v, sources, found)


def reads(ops, sources) -> set:
    """The (source, column) pairs a pipeline reads: `col`, the columns of `text`, a currency taken from a column."""
    found: set = set()
    _walk(ops, set(sources), found)
    return found


def used_columns(mapping: dict) -> dict:
    """(source, column) -> the target fields that read it, for the fields, the enrichment rules ("enrich: color") and the merge key ("merge key")."""
    sources = mapping.get("sources", [])
    used: dict = {}
    for field_name, ops in mapping.get("fields", {}).items():
        for pair in reads(ops, sources):
            used.setdefault(pair, []).append(field_name)
    for field_name, e in mapping.get("enrich", {}).items():
        for pair in reads(e.get("pipeline", []), sources):
            used.setdefault(pair, []).append(f"enrich: {field_name}")
    merge = mapping.get("merge")
    if merge:
        for source, column in merge.get("key", {}).items():
            used.setdefault((source, column), []).append("merge key")
    return used


def snapshot(profiles: dict) -> dict:
    """What is kept when a mapping is locked, so a later file can be compared: the column names and how many rows were looked at."""
    return {name: {"columns": sorted(p.columns), "rows": p.rows_profiled} for name, p in profiles.items()}


@dataclass
class Change:
    missing: dict = field(default_factory=dict)  # (source, column) -> target fields that read it
    unread: dict = field(default_factory=dict)  # source -> columns of the new file nothing reads
    new: bool = False  # `unread` holds only columns that are new since the mapping was made (the old column list was kept); otherwise every column nothing reads
    suggestions: dict = field(default_factory=dict)  # (source, column) -> columns that may be its new name

    def as_dict(self) -> dict:
        return {"missing": [{"source": s, "column": c, "fields": f, "maybe": self.suggestions.get((s, c), [])} for (s, c), f in sorted(self.missing.items())],
                "unread": self.unread, "new_since_mapping": self.new}


def _tokens(name: str) -> set:
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if t}


def _alike(a: str, b: str) -> float:
    if _tokens(a) and (_tokens(a) <= _tokens(b) or _tokens(b) <= _tokens(a)):
        return 0.85  # preis and preis_eur
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def compare(mapping: dict, meta: dict, profiles: dict) -> Change:
    used = used_columns(mapping)
    present = {name: set(p.columns) for name, p in profiles.items()}
    change = Change()
    change.missing = {pair: fields for pair, fields in used.items() if pair[1] not in present.get(pair[0], set())}
    old = (meta.get("structure") or {})
    change.new = bool(old)
    for source, columns in present.items():
        read = {c for (s, c) in used if s == source}
        earlier = set((old.get(source) or {}).get("columns", [])) if old else set()
        unread = sorted(columns - read - earlier)
        if unread:
            change.unread[source] = unread
    for pair in change.missing:
        pool = [c for c in change.unread.get(pair[0], [])]
        scored = sorted(((_alike(pair[1], c), c) for c in pool), reverse=True)
        maybe = [c for score, c in scored if score >= SUGGEST_MIN][:2]
        if maybe:
            change.suggestions[pair] = maybe
    return change


def _names(columns: list) -> str:
    shown = ", ".join(f'"{c}"' for c in columns[:LIST_MAX])
    return shown + (f" and {len(columns) - LIST_MAX} more" if len(columns) > LIST_MAX else "")


def unread_sentence(change: Change) -> list:
    out = []
    for source, columns in change.unread.items():
        if change.new:
            out.append(f"{len(columns)} new column{'s' if len(columns) != 1 else ''} in this file that nothing uses yet: {_names(columns)}. Match again if they should be used.")
        else:
            out.append(f"{len(columns)} column{'s' if len(columns) != 1 else ''} of this file are not read by the saved mapping: {_names(columns)}.")
    return out


def ask_sentences(change: Change) -> list:
    out = ["The columns of this file differ from the ones the saved mapping was made for, so nothing was run."]
    for (source, column), fields in sorted(change.missing.items()):
        maybe = change.suggestions.get((source, column), [])
        out.append(f'Column "{column}" is not in this file; the mapping uses it for {", ".join(fields)}.'
                   + (f' {" or ".join(chr(34) + m + chr(34) for m in maybe)} may be the same column under a new name.' if maybe else ""))
    suggested = {m for maybe in change.suggestions.values() for m in maybe}  # a column offered as a new name is not also listed as new
    unread = {s: [c for c in cols if c not in suggested] for s, cols in change.unread.items()}
    out += unread_sentence(Change(unread={s: cols for s, cols in unread.items() if cols}, new=change.new))
    out.append('To fit the mapping to this file, run the job again with "Match again" (a button on the page, `rematch` over the API and MCP). '
               "The model starts from the saved mapping and redoes only what it must; that uses a little of your model budget for the month (a mapping costs a cent or two).")
    return out
