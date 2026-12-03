"""Hiding personal values from the model. Applied in one place, to every payload just before it is sent.

The model decides which column feeds which field. It needs to see what a value looks like (an email, a phone number, a name), not what
it is. Each personal value is replaced by its shape: letters become x (X for capitals), digits become 9, everything else stays:
`Jane.Doe@acme.com` -> `Xxxx.Xxx@xxxx.xxx`, `+49 170 1234567` -> `+99 999 9999999`. Lengths, separators and capitals survive, so the model
can still tell the format, and a pattern it proposes still fits the real data. The values the runner transforms are never touched.

What is masked: strings under a column or field whose name says it is personal (email, phone, first name, address, iban, ...), under a
field the schema marks `personal`, or under a column the customer lists in `mask_columns`; and anywhere in a string, whatever the
column is called, an email address, an IBAN (checksum verified) or an international phone number starting with +. Not masked:
names in free text, and a personal value in a column with an innocent name that is not an email, IBAN or international number.
"""
import re
from typing import Callable

PERSONAL_WORDS = {"email", "mail", "phone", "telephone", "tel", "mobile", "handy", "surname", "forename", "vorname", "nachname", "street",
                  "address", "iban", "ssn", "dob", "birthday", "birthdate", "ip", "card", "plz"}
PERSONAL_PAIRS = {("first", "name"), ("last", "name"), ("full", "name"), ("given", "name"), ("family", "name"), ("e", "mail"), ("birth", "date"),
                  ("date", "of", "birth"), ("zip", "code"), ("postal", "code"), ("credit", "card"),
                  # identifiers of a person, a device or a visit: the model needs their shape, not their value
                  ("user", "id"), ("client", "id"), ("customer", "id"), ("device", "id"), ("visitor", "id"), ("external", "id"), ("session", "id"),
                  ("member", "id"), ("instance", "id"), ("anon", "id"), ("lead", "id"), ("account", "id")}
# in a feed that is about people (a lead layout) a column called just "name" holds a person; elsewhere it is a product or an event, which is not personal.
# The engine passes this marker in `extra_keys` for such a target; a guess from the kind of the target, not a look at the values.
PEOPLE_FEED = "\0people-feed"
# in a case such as {"field": "first_name", "provided": ..., "suggested": ..., "text": ...} these keys carry the values of the field named next to them
FIELD_VALUE_KEYS = {"provided", "suggested", "text", "value", "values", "example", "examples"}
# payload parts that describe the target, the rules or the mapping, not the customer's rows
SKIP_KEYS = {"target_spec", "customer_rules", "vocabularies", "target_fields", "current_mapping", "vocabulary", "previous_error"}
KEEP_NUMBERS = {"fill_rate", "unique_ratio", "rows_profiled", "score", "overlap", "uniqueness", "index"}  # statistics stay readable

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")
_PHONE = re.compile(r"(?<!\w)\+\d[\d \t().\-/]{6,}\d")


def shape(text: str) -> str:
    return "".join("X" if c.isupper() else "x" if c.isalpha() else "9" if c.isdigit() else c for c in str(text))


def _words(key: str) -> list[str]:
    return re.findall(r"[a-z]+|\d+", re.sub(r"([a-z])([A-Z])", r"\1 \2", str(key)).lower())


def personal_key(key: str, extra: frozenset | set = frozenset()) -> bool:
    if str(key) in extra:
        return True
    w = _words(key)
    if w == ["name"] and PEOPLE_FEED in extra:
        return True
    return any(x in PERSONAL_WORDS for x in w) or any(tuple(w[i:i + len(p)]) == p for p in PERSONAL_PAIRS for i in range(len(w)))


def _iban_ok(text: str) -> bool:
    s = text.replace(" ", "")
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1


def mask_text(text: str) -> str:
    """Personal values inside a string, whatever the column is called."""
    text = _EMAIL.sub(lambda m: shape(m.group()), text)
    text = _IBAN.sub(lambda m: shape(m.group()) if _iban_ok(m.group()) else m.group(), text)
    return _PHONE.sub(lambda m: shape(m.group()) if 9 <= sum(c.isdigit() for c in m.group()) <= 15 else m.group(), text)


def _walk(obj, personal: bool, extra) -> object:
    if isinstance(obj, dict):
        out = {}
        about_personal = isinstance(obj.get("field"), str) and personal_key(obj["field"], extra)  # the values here belong to a personal field
        for k, v in obj.items():
            if about_personal and k in FIELD_VALUE_KEYS:
                out[k] = _walk(v, True, extra)
                continue
            if k in SKIP_KEYS or (k == "description" and "values" in obj):  # a schema field's own description, next to its sampled values
                out[k] = v
            elif k in KEEP_NUMBERS and isinstance(v, (int, float)) and not isinstance(v, bool):  # a statistic; a column that happens to be called score is still masked
                out[k] = v
            else:
                out[k] = _walk(v, personal or personal_key(k, extra), extra)
        return out
    if isinstance(obj, list):
        return [_walk(v, personal, extra) for v in obj]
    if isinstance(obj, str):
        return shape(obj) if personal else mask_text(obj)
    if isinstance(obj, int) and not isinstance(obj, bool) and personal:
        return shape(str(obj))
    return obj


def masker(extra_keys: set | frozenset = frozenset()) -> Callable[[dict], dict]:
    """A function that returns a masked copy of a payload. `extra_keys`: column and field names to treat as personal on top of the built-in words; `PEOPLE_FEED` among them also masks a column called just name."""
    extra = frozenset(extra_keys)
    return lambda payload: _walk(payload, False, extra)
