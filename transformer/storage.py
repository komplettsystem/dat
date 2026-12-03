"""Where files live: local paths, s3://, gs://, az:// and anything else fsspec reaches, plus decompression.

Credentials are never read from config files. Each cloud's own chain applies: AWS_* variables or profiles,
GOOGLE_APPLICATION_CREDENTIALS, AZURE_STORAGE_* variables. Non-secret options (an S3-compatible endpoint, a region)
come from `[storage_options.<protocol>]` in config.toml.
"""
import glob as _glob
import json
from pathlib import Path

import fsspec
from fsspec.core import url_to_fs

COMPRESSION_BY_SUFFIX = {".gz": "gzip", ".bz2": "bz2", ".xz": "xz", ".zst": "zstd", ".zip": "zip"}
SUFFIX_BY_COMPRESSION = {"gzip": ".gz", "bz2": ".bz2", "xz": ".xz", "zstd": ".zst"}
FORMAT_BY_SUFFIX = {".csv": "csv", ".tsv": "csv", ".jsonl": "jsonl", ".ndjson": "jsonl", ".json": "json", ".parquet": "parquet", ".xlsx": "xlsx"}
EXTRA_BY_PROTOCOL = {"s3": "s3", "s3a": "s3", "gs": "gcs", "gcs": "gcs", "az": "azure", "abfs": "azure", "abfss": "azure", "adl": "azure"}


def describe(uri: str) -> tuple[str | None, str]:
    """(compression, format) from the file name: `export.csv.gz` is gzip + csv."""
    name = str(uri).lower().split("?")[0]
    compression = None
    for suffix, comp in COMPRESSION_BY_SUFFIX.items():
        if name.endswith(suffix):
            compression, name = comp, name[: -len(suffix)]
            break
    fmt = FORMAT_BY_SUFFIX.get(Path(name).suffix)
    if fmt is None and Path(name).suffix in (".xls", ".xlsm", ".ods"):
        raise ValueError(f"{uri}: old Excel (.xls), macro (.xlsm) and OpenDocument (.ods) files are not read; save the sheet as .xlsx")
    if fmt is None:
        raise ValueError(f"cannot tell the format of {uri!r}: expected one of {sorted(FORMAT_BY_SUFFIX)}, optionally followed by {sorted(COMPRESSION_BY_SUFFIX)}")
    return compression, fmt


def protocol_of(uri: str) -> str:
    return str(uri).split("://", 1)[0] if "://" in str(uri) else "file"


class Storage:
    def __init__(self, options: dict | None = None):
        self.options = options or {}  # protocol -> keyword options for its filesystem

    def _opts(self, uri: str) -> dict:
        return self.options.get(protocol_of(uri), {})

    def filesystem(self, uri: str):
        try:
            return url_to_fs(str(uri), **self._opts(uri))
        except ImportError as e:
            extra = EXTRA_BY_PROTOCOL.get(protocol_of(uri))
            hint = f" Install the extra: pip install 'data-transformer[{extra}]'." if extra else ""
            raise ImportError(f"cannot reach {protocol_of(uri)}:// storage: {e}.{hint}") from e

    def expand(self, uri: str) -> list[str]:
        """The files a source stands for: one file, a glob pattern, or every file under a folder or prefix."""
        uri = str(uri)
        fs, path = self.filesystem(uri)
        if any(ch in path for ch in "*?["):
            found = sorted(fs.glob(path))
        elif fs.isdir(path):
            found = sorted(p for p in fs.find(path) if not Path(p).name.startswith(("_", ".")))
        else:
            found = [path]
        if not found:
            raise FileNotFoundError(f"nothing found at {uri}")
        return [fs.unstrip_protocol(p) if protocol_of(uri) != "file" else p for p in found]

    def exists(self, uri: str) -> bool:
        fs, path = self.filesystem(str(uri))
        return fs.exists(path)

    def signature(self, uri: str) -> tuple[int, str | None]:
        """(bytes as stored, a string that changes when the content does) over every file the source stands for. The string is
        None when the storage reports nothing but a size, which is not enough to tell two files apart."""
        total, parts = 0, []
        for one in self.expand(uri):
            fs, path = self.filesystem(one)
            info = fs.info(path)
            total += int(info.get("size") or 0)
            version = [str(info[k]) for k in ("ETag", "etag", "md5Hash", "generation", "mtime", "LastModified", "last_modified", "updated") if info.get(k) is not None]
            parts.append((one, info.get("size"), version))
        has_version = all(p[2] for p in parts)
        return total, (json.dumps(parts, default=str) if has_version else None)

    def open_read(self, uri: str, compression: str | None = None):
        """A binary stream of the decompressed content; the compression is taken from the name unless given."""
        compression = compression or describe(uri)[0]
        return fsspec.open(str(uri), "rb", compression=compression, **self._opts(uri)).open()

    def open_write(self, uri: str, compression: str | None = None):
        return fsspec.open(str(uri), "wb", compression=compression, **self._opts(uri)).open()
