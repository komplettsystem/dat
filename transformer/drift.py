"""A reused mapping gets no model review, so its output is compared with a profile taken when it was locked.
Catches values that stay valid but move: prices a thousand times smaller, a category that vanished, a column that empties."""
import statistics
from collections import Counter

from .sampling import expected_distance
from .validate import is_filled

MAX_CATEGORIES = 30
FILL_DROP = 0.10
MEDIAN_FACTOR = 3.0
SHARE_FLOOR = 0.15
LOSS_TOLERANCE = 0.2  # a new version may fill a field in this much fewer rows than the saved one before it counts as a loss (two samples of one file differ a little)
MAX_CHECKS = 3  # how often a saved mapping is rechecked by the model for values that moved, without a better mapping coming out, before it stops asking


def _number(v, ftype):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if ftype == "money" and isinstance(v, str):
        try:
            return float(v.split()[0])
        except (ValueError, IndexError):
            return None
    return None


def profile(sample_rows: list, spec) -> dict:
    out = {}
    if not sample_rows:
        return out
    for name, f in spec.fields.items():
        vals = [row.get(name) for _, row in sample_rows]
        filled = [v for v in vals if is_filled(v)]
        entry = {"fill": len(filled) / len(vals)}
        if f["type"] in ("number", "integer", "money"):
            nums = [n for n in (_number(v, f["type"]) for v in filled) if n is not None]
            if nums:
                entry["median"] = statistics.median(nums)
        counts = Counter(str(v) for v in filled)
        if 1 < len(counts) <= MAX_CATEGORIES:
            entry["shares"] = {k: c / len(filled) for k, c in counts.items()}
        if entry["fill"] > 0:
            out[name] = entry
    return out


def lost(old: dict | None, new: dict, allowed=()) -> list[str]:
    """What a new version would stop filling that the saved one fills on the same file. `allowed` are the fields the recheck was about: they may change."""
    problems = []
    for name, o in (old or {}).items():
        n = new.get(name, {"fill": 0.0})
        if name not in allowed and o["fill"] - n["fill"] > LOSS_TOLERANCE:
            problems.append(f"{name} is filled in {o['fill']:.0%} of rows by the saved version and would be in {n['fill']:.0%}")
    return problems


def compare(baseline: dict | None, current: dict, n: int) -> list[str]:
    """Problems found between the profile at lock time and this run's profile. Empty: nothing moved."""
    if not baseline:
        return []
    problems = []
    for name, b in baseline.items():
        c = current.get(name, {"fill": 0.0})
        if b["fill"] - c["fill"] > FILL_DROP:
            problems.append(f"{name}: filled in {c['fill']:.0%} of rows, was {b['fill']:.0%}")
        if "median" in b and "median" in c and b["median"] > 0 and c["median"] > 0:
            ratio = c["median"] / b["median"]
            if not 1 / MEDIAN_FACTOR <= ratio <= MEDIAN_FACTOR:
                problems.append(f"{name}: median value is {c['median']:g}, was {b['median']:g}")
        if "shares" in b and "shares" in c and n:
            keys = set(b["shares"]) | set(c["shares"])
            dist = 0.5 * sum(abs(b["shares"].get(k, 0) - c["shares"].get(k, 0)) for k in keys)
            allowed = max(SHARE_FLOOR, 3 * expected_distance(list(b["shares"].values()), n))
            if dist > allowed:
                problems.append(f"{name}: value shares moved by {dist:.2f} (allowed {allowed:.2f})")
    return problems
