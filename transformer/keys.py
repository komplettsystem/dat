"""Pick the column pair two sources are merged on. Scored from the data; the model only breaks ties."""
from dataclasses import dataclass

from .sources import SourceProfile


class NoMergeKey(ValueError):
    pass


@dataclass(frozen=True)
class KeyCandidate:
    primary_col: str
    secondary_col: str
    score: float
    overlap: float
    uniqueness: float


def candidates(primary: SourceProfile, secondary: SourceProfile, top: int = 3) -> list[KeyCandidate]:
    """Score = share of the smaller value set found in the other, times how unique the lookup side is.

    Limit: values come from the head of each file, so two large unsorted files can look disjoint.
    """
    out = []
    for a, pa in primary.columns.items():
        for b, pb in secondary.columns.items():
            if not pa.values or not pb.values:
                continue
            overlap = len(pa.values & pb.values) / min(len(pa.values), len(pb.values))
            out.append(KeyCandidate(a, b, overlap * pb.unique_ratio, overlap, pb.unique_ratio))
    out.sort(key=lambda c: -c.score)
    return out[:top]


def is_clear(cands: list[KeyCandidate], min_score: float = 0.9, min_gap: float = 0.2) -> bool:
    if not cands or cands[0].score < min_score:
        return False
    return len(cands) == 1 or cands[0].score - cands[1].score >= min_gap
