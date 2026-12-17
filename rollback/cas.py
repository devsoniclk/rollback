"""
rollback.cas: Content-Addressed Storage & Deduplication Engine for AI coding agents.

Stores file objects keyed by SHA-256 hash with zlib compression. Eliminates redundant storage
across hundreds of micro-checkpoints and enables instant zero-copy restore and pruning.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_TMP_PREFIX = ".tmp-"


class CASCorruptionError(ValueError):
    """Raised when a stored object does not decompress to the content its hash names."""


def _validate_hash(content_hash: str) -> str:
    if not isinstance(content_hash, str) or not _HASH_RE.match(content_hash):
        raise ValueError(f"Invalid CAS object hash: {content_hash!r} (expected 64 lowercase hex characters)")
    return content_hash


@dataclass
class DeduplicationReport:
    total_objects: int
    raw_bytes: int
    stored_bytes: int
    saved_bytes: int
    deduplication_ratio: float
    savings_percent: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_objects": self.total_objects,
            "raw_bytes": self.raw_bytes,
            "stored_bytes": self.stored_bytes,
            "saved_bytes": self.saved_bytes,
            "deduplication_ratio": round(self.deduplication_ratio, 2),
            "savings_percent": round(self.savings_percent, 2),
        }


class CASStore:
    """
    Content-Addressed Storage (CAS) with zlib compression and SHA-256 content indexing.
    Files are stored under `.rollback/cas/objects/<hash[:2]>/<hash[2:]>`.
    """

    def __init__(self, cas_dir: Path | str):
        self.cas_dir = Path(cas_dir).resolve()
        self.objects_dir = self.cas_dir / "objects"
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.meta_file = self.cas_dir / "index.json"

    def _object_path(self, content_hash: str) -> Path:
        _validate_hash(content_hash)
        return self.objects_dir / content_hash[:2] / content_hash[2:]

    def put_bytes(self, data: bytes) -> str:
        """Store bytes into CAS, returning SHA-256 hex digest."""
        content_hash = hashlib.sha256(data).hexdigest()
        dest_path = self._object_path(content_hash)
        if dest_path.exists():
            return content_hash

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        compressed = zlib.compress(data, level=6)
        # Atomic write through a temp file unique to this writer, so two
        # writers storing the same object never share a temp path.
        fd, tmp_name = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=dest_path.parent)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(compressed)
            os.replace(tmp_name, dest_path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return content_hash

    def get_bytes(self, content_hash: str) -> bytes:
        """Retrieve and decompress bytes for a given SHA-256 hash."""
        obj_path = self._object_path(content_hash)
        if not obj_path.exists():
            raise KeyError(f"CAS object not found: {content_hash}")
        compressed = obj_path.read_bytes()
        try:
            data = zlib.decompress(compressed)
        except zlib.error as exc:
            raise CASCorruptionError(f"CAS object {content_hash} is not valid zlib data: {exc}") from exc
        if hashlib.sha256(data).hexdigest() != content_hash:
            raise CASCorruptionError(f"CAS object {content_hash} does not match its hash")
        return data

    def put_file(self, file_path: Path | str) -> str:
        """Store entire file content into CAS."""
        data = Path(file_path).read_bytes()
        return self.put_bytes(data)

    def get_file(self, content_hash: str, dest_path: Path | str) -> bool:
        """Restore file from CAS to destination path."""
        data = self.get_bytes(content_hash)
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return True

    def exists(self, content_hash: str) -> bool:
        return self._object_path(content_hash).exists()

    def _iter_objects(self):
        """Yield (hash, path) for every stored object, skipping temp files and stray names."""
        for root, _, files in os.walk(self.objects_dir):
            prefix = Path(root).name
            if Path(root).parent != self.objects_dir or len(prefix) != 2:
                continue
            for f in files:
                full_hash = prefix + f
                if _HASH_RE.match(full_hash):
                    yield full_hash, Path(root) / f

    @staticmethod
    def _decompressed_size(path: Path) -> int:
        decomp = zlib.decompressobj()
        size = 0
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1 << 16)
                if not chunk:
                    break
                size += len(decomp.decompress(chunk))
        size += len(decomp.flush())
        return size

    def get_stats(self, sample_raw_estimate: Optional[int] = None) -> DeduplicationReport:
        """Computes object count, stored size and the real uncompressed size of the store.

        ``raw_bytes`` is measured by decompressing every object unless
        ``sample_raw_estimate`` is given. Objects that cannot be decompressed
        count toward ``stored_bytes`` but not ``raw_bytes``.
        """
        total_objects = 0
        stored_bytes = 0
        measured_raw = 0

        for _, obj_path in self._iter_objects():
            total_objects += 1
            stored_bytes += obj_path.stat().st_size
            if sample_raw_estimate is None:
                try:
                    measured_raw += self._decompressed_size(obj_path)
                except zlib.error:
                    pass

        raw_bytes = sample_raw_estimate if sample_raw_estimate is not None else measured_raw
        saved_bytes = max(0, raw_bytes - stored_bytes)
        ratio = (raw_bytes / stored_bytes) if stored_bytes > 0 else 1.0
        savings_pct = ((saved_bytes / raw_bytes) * 100.0) if raw_bytes > 0 else 0.0

        return DeduplicationReport(
            total_objects=total_objects,
            raw_bytes=raw_bytes,
            stored_bytes=stored_bytes,
            saved_bytes=saved_bytes,
            deduplication_ratio=ratio,
            savings_percent=savings_pct,
        )

    def prune_unreferenced(self, referenced_hashes: Set[str]) -> int:
        """Remove objects from CAS that are not in referenced_hashes."""
        pruned_count = 0
        for full_hash, obj_path in list(self._iter_objects()):
            if full_hash not in referenced_hashes:
                obj_path.unlink(missing_ok=True)
                pruned_count += 1
        return pruned_count

    def verify(self) -> List[str]:
        """Return the hashes of stored objects that are unreadable or do not match their hash."""
        bad: List[str] = []
        for full_hash, _ in self._iter_objects():
            try:
                self.get_bytes(full_hash)
            except CASCorruptionError:
                bad.append(full_hash)
        return sorted(bad)
