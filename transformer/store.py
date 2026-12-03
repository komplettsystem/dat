"""Versioned, locked mappings on disk: store/<customer>/<schema>/<fingerprint>/v<N>.json plus a `locked` pointer."""
import hashlib
import json
from pathlib import Path

from .sources import SourceProfile


def fingerprint(scope: str, profiles: list[SourceProfile]) -> str:
    """Same scope + same source names + same column names = same structure."""
    parts = [scope] + [f"{p.name}:{','.join(sorted(p.columns))}" for p in sorted(profiles, key=lambda p: p.name)]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


class Store:
    def __init__(self, root: str | Path, details_root: str | Path | None = None):
        """`details_root`: where a review report's failing example values go, when they must not sit next to the committed files
        (they expire; see retention). Without it the values stay in the review report itself."""
        self.root = Path(root)
        self.details_root = Path(details_root) if details_root else None

    def _dir(self, scope: str, fp: str) -> Path:
        d = self.root / scope / fp
        d.mkdir(parents=True, exist_ok=True)
        return d

    def versions(self, scope: str, fp: str) -> list[int]:
        d = self._dir(scope, fp)
        return sorted(int(p.stem[1:]) for p in d.glob("v*.json"))

    def save(self, scope: str, fp: str, mapping: dict, meta: dict) -> int:
        n = max(self.versions(scope, fp), default=0) + 1
        path = self._dir(scope, fp) / f"v{n}.json"
        path.write_text(json.dumps({"meta": meta, "mapping": mapping}, indent=1, ensure_ascii=False))
        return n

    def lock(self, scope: str, fp: str, version: int) -> None:
        (self._dir(scope, fp) / "locked").write_text(str(version))
        (self._dir(scope, fp) / "checked.json").unlink(missing_ok=True)  # a mapping that is locked starts with a clean slate: what was seen about the one before is not about this one

    def checked(self, scope: str, fp: str) -> dict | None:
        """What the last recheck of the locked mapping found and could not improve: {version, profile, failing, attempts}. The profile holds value shares of the customer's data, so it stays here."""
        path = self._dir(scope, fp) / "checked.json"
        return json.loads(path.read_text()) if path.exists() else None

    def note_check(self, scope: str, fp: str, version: int, profile: dict, failing: list, attempts: int) -> None:
        (self._dir(scope, fp) / "checked.json").write_text(json.dumps({"version": version, "profile": profile, "failing": failing, "attempts": attempts}, indent=1, ensure_ascii=False))

    def accept(self, scope: str) -> list[int]:
        """The person says the values seen at the last recheck are right: they become the profile the locked mapping is compared with, for every structure of the scope that
        has one waiting. Nothing is asked of a model. A recheck that found a failing field is not accepted this way: the mapping has to change."""
        base = self.root / scope
        done = []
        for path in sorted(base.glob("*/checked.json")) if base.exists() else []:
            seen = json.loads(path.read_text())
            if seen["failing"]:
                raise ValueError("the saved mapping fails its checks on that file (" + ", ".join(seen["failing"]) + "), not only values that moved: change those fields or match again")
            vpath = path.parent / f"v{seen['version']}.json"
            saved = json.loads(vpath.read_text())
            saved["meta"]["baseline"] = seen["profile"]
            vpath.write_text(json.dumps(saved, indent=1, ensure_ascii=False))
            path.unlink()
            done.append(seen["version"])
        return done

    def locked(self, scope: str, fp: str) -> tuple[int, dict, dict] | None:
        pointer = self._dir(scope, fp) / "locked"
        if not pointer.exists():
            return None
        n = int(pointer.read_text())
        saved = json.loads((self._dir(scope, fp) / f"v{n}.json").read_text())
        return n, saved["mapping"], saved["meta"]

    def load(self, scope: str, fp: str, version: int) -> tuple[dict, dict]:
        """(mapping, meta) of one saved version, locked or not."""
        saved = json.loads((self._dir(scope, fp) / f"v{version}.json").read_text())
        return saved["mapping"], saved["meta"]

    def write_review(self, scope: str, fp: str, text: str, full: str | None = None) -> Path:
        """`text` is the report without customer values. `full` has them: it goes to the details folder when there is one, otherwise
        it replaces `text` in the report."""
        n = len(list(self._dir(scope, fp).glob("review-*.md"))) + 1
        path = self._dir(scope, fp) / f"review-{n}.md"
        if full is not None and self.details_root is None:
            text = full
        elif full is not None:
            details = self.details_root / scope / fp / f"review-{n}.md"
            details.parent.mkdir(parents=True, exist_ok=True)
            details.write_text(full)
        path.write_text(text)
        return path

    def review_details(self, review: Path) -> str | None:
        """The failing example values that belong to a review report, if they are still kept."""
        if self.details_root is None:
            return None
        path = self.details_root / Path(review).resolve().relative_to(self.root.resolve())
        return path.read_text() if path.exists() else None

    def earlier_locked(self, scope: str, exclude_fp: str) -> list:
        """(fingerprint, version, mapping, meta) of the locked mappings of a scope made for other structures, the most recently locked first."""
        base = self.root / scope
        if not base.exists():
            return []
        out = []
        for pointer in sorted(base.glob("*/locked"), key=lambda p: p.stat().st_mtime, reverse=True):
            if pointer.parent.name == exclude_fp:
                continue
            n = int(pointer.read_text())
            saved = json.loads((pointer.parent / f"v{n}.json").read_text())
            out.append((pointer.parent.name, n, saved["mapping"], saved["meta"]))
        return out

    def latest_locked(self, scope: str) -> tuple[str, int] | None:
        """(fingerprint, version) of the most recently locked structure for a scope, or None."""
        base = self.root / scope
        if not base.exists():
            return None
        pointers = sorted(base.glob("*/locked"), key=lambda p: p.stat().st_mtime)
        return (pointers[-1].parent.name, int(pointers[-1].read_text())) if pointers else None

    def latest_review(self, scope: str) -> Path | None:
        base = self.root / scope
        reviews = sorted(base.glob("*/review-*.md"), key=lambda p: p.stat().st_mtime) if base.exists() else []
        return reviews[-1] if reviews else None
