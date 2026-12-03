"""Shortlist taxonomy entries for a customer's own category label, so the model chooses among a few
candidates instead of reading thousands of paths. Plain word overlap, no model."""
import re


def _tokens(s: str) -> set:
    return {t[:-1] if len(t) > 3 and t.endswith("s") else t for t in re.findall(r"[a-z0-9]+", s.lower())}


def _index(vocab) -> list:
    if not hasattr(vocab, "_paths"):
        rows = []
        for path in vocab.canonical:
            parts = [p.strip() for p in path.split(">")]
            rows.append((path, _tokens(parts[-1]), _tokens(" ".join(parts[:-1])), len(parts)))
        vocab._paths = rows
    return vocab._paths


def candidates(terms: list[str], vocab, k: int = 8) -> list[str]:
    """Entries whose last part is explained by the terms (fully covered leaf names first), then those sharing parent words."""
    q = _tokens(" ".join(terms))
    scored = []
    for path, leaf, ancestors, depth in _index(vocab):
        if q & leaf or q & ancestors:
            hit = 2 * len(q & leaf) / max(len(leaf), 1) + 0.5 * len(q & ancestors) - 0.05 * depth
            scored.append((-hit, path))
    scored.sort()
    return [p for _, p in scored[:k]]
