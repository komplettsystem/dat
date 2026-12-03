"""Random samples from streams too big to hold, with a check that the sample is not skewed.

A reservoir sample is random in expectation, but one draw can still be skewed (a rare category
missing). We compare category shares in the sample to the shares in the full stream, and judge the
gap against the gap a random sample of this size would show. Too skewed: draw again with a new seed;
still skewed after `max_resamples` draws: stratify on the most skewed field so rare categories appear.
"""
import math
import random
from dataclasses import dataclass, field
from typing import Callable, Iterable

MAX_CATEGORIES = 30  # a field with more distinct values than this is not treated as categorical


@dataclass
class Sample:
    rows: list  # (raw context, output row) pairs
    population: int
    method: str  # "reservoir" or "stratified"
    resamples: int
    bias: dict = field(default_factory=dict)  # field -> {"distance": .., "allowed": ..}
    skewed_fields: list = field(default_factory=list)


def _count(stream: Iterable, tracked: dict):
    n = 0
    for _, out in stream:
        n += 1
        for f, v in out.items():
            if f.startswith("_"):
                continue
            c = tracked.setdefault(f, {})
            if c is None:
                continue
            c[_key(v)] = c.get(_key(v), 0) + 1
            if len(c) > MAX_CATEGORIES:
                tracked[f] = None
    return n


def _key(v):
    return v if isinstance(v, (str, int, float, bool)) or v is None else str(v)


def expected_distance(shares: list[float], k: int) -> float:
    """Mean total-variation distance of a random sample of size k from shares p (normal approximation)."""
    return 0.5 * sum(math.sqrt(2 * p * (1 - p) / (math.pi * k)) for p in shares)


def _check(sample_rows, pop_counts, population, k, factor, floor):
    bias = {}
    for f, counts in pop_counts.items():
        if not counts or len(counts) < 2:
            continue
        sc: dict = {}
        for _, out in sample_rows:
            sc[_key(out.get(f))] = sc.get(_key(out.get(f)), 0) + 1
        n = len(sample_rows)
        shares = {v: c / population for v, c in counts.items()}
        dist = 0.5 * sum(abs(shares[v] - sc.get(v, 0) / n) for v in shares)
        allowed = max(floor, factor * expected_distance(list(shares.values()), n))
        bias[f] = {"distance": round(dist, 4), "allowed": round(allowed, 4)}
    return bias, [f for f, b in bias.items() if b["distance"] > b["allowed"]]


def _reservoir(stream, k, rng):
    res, n = [], 0
    for item in stream:
        n += 1
        if len(res) < k:
            res.append(item)
        else:
            j = rng.randrange(n)
            if j < k:
                res[j] = item
    return res


def draw_sample(stream_factory: Callable[[], Iterable], k: int, seed: int, bias_factor: float,
                bias_min: float, max_resamples: int, min_per_stratum: int = 3) -> Sample:
    tracked: dict = {}
    population = _count(stream_factory(), tracked)
    pop_counts = {f: c for f, c in tracked.items() if c}
    bias, skewed, rows = {}, [], []
    for attempt in range(max_resamples + 1):
        rows = _reservoir(stream_factory(), k, random.Random(seed + attempt))
        bias, skewed = _check(rows, pop_counts, population, k, bias_factor, bias_min)
        if not skewed:
            return Sample(rows, population, "reservoir", attempt, bias, [])
    worst = max(skewed, key=lambda f: bias[f]["distance"] - bias[f]["allowed"])
    quota = {v: min(c, max(min_per_stratum, round(k * c / population))) for v, c in pop_counts[worst].items()}
    rng = random.Random(seed)
    buckets = {v: [] for v in quota}
    seen = {v: 0 for v in quota}
    for item in stream_factory():
        v = _key(item[1].get(worst))
        if v not in quota:
            continue
        seen[v] += 1
        if len(buckets[v]) < quota[v]:
            buckets[v].append(item)
        else:
            j = rng.randrange(seen[v])
            if j < quota[v]:
                buckets[v][j] = item
    rows = [r for b in buckets.values() for r in b]
    return Sample(rows, population, "stratified", max_resamples, bias, skewed)
