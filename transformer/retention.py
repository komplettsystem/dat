"""Deleting what the service holds only for a short time. The one rule that matters: it deletes only inside the cache folder it is given.

A job's `output` can be a customer's own bucket, and the output of an administrator's run is a folder someone chose; neither is ever
walked here. Symbolic links are neither followed nor removed.
"""
import os
from datetime import datetime, timezone
from pathlib import Path


def delete_older(root: Path, cutoff: datetime, suffix: str | None = None) -> int:
    """Delete regular files under `root` last changed before `cutoff` (only those ending in `suffix`, if given), then empty folders. Returns the file count."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        return 0
    deleted = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_symlink() or (suffix and not name.endswith(suffix)):
                continue
            try:
                if datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc) < cutoff:
                    p.unlink()
                    deleted += 1
            except FileNotFoundError:  # removed by a run at the same moment
                continue
        for d in dirnames:
            p = Path(dirpath) / d
            if not p.is_symlink():
                try:
                    p.rmdir()  # only succeeds when empty
                except OSError:
                    pass
    return deleted


def folder_bytes(root: Path, skip: Path | None = None) -> int:
    root = Path(root)
    if not root.is_dir():
        return 0
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file() and not p.is_symlink() and p != skip)
