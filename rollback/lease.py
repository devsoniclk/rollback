"""
Multi-Agent Workspace Lease & Concurrency Coordinator for agent swarms.

Provides file-level shared (read) and exclusive (write) leases with TTLs, heartbeat renewal,
and conflict detection to prevent overlapping agent edits in multi-agent environments.
"""

import contextlib
import json
import math
import os
import posixpath
import secrets
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Union


class LeaseConflictError(Exception):
    """Raised when an agent attempts to acquire a lease on already locked paths."""

    def __init__(self, message: str, conflicting_leases: List[Dict[str, Any]]):
        super().__init__(message)
        self.conflicting_leases = conflicting_leases


class LeaseStoreError(Exception):
    """Raised when the lease store cannot be read, so no lease decision can be made safely."""


def _paths_overlap(a: str, b: str) -> bool:
    """True when two normalized workspace paths are the same or one contains the other.

    The empty path stands for the whole workspace and overlaps everything.
    """
    if a == b or a == "" or b == "":
        return True
    return a.startswith(b + "/") or b.startswith(a + "/")


class WorkspaceLease:
    """Represents an active path lease held by an AI agent."""

    def __init__(
        self,
        lease_id: str,
        agent_id: str,
        paths: List[str],
        mode: str,
        created_at: float,
        expires_at: float,
        token: str,
    ):
        self.lease_id = lease_id
        self.agent_id = agent_id
        self.paths = sorted(list(set(paths)))
        self.mode = mode.lower()  # "exclusive" or "shared"
        self.created_at = created_at
        self.expires_at = expires_at
        self.token = token

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.expires_at - time.time())

    def to_dict(self, include_token: bool = False) -> Dict[str, Any]:
        data = {
            "lease_id": self.lease_id,
            "agent_id": self.agent_id,
            "paths": self.paths,
            "mode": self.mode,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "remaining_seconds": round(self.remaining_seconds, 1),
            "is_expired": self.is_expired,
        }
        if include_token:
            data["token"] = self.token
        return data

    def __repr__(self) -> str:
        return (
            f"<WorkspaceLease {self.lease_id} agent='{self.agent_id}' "
            f"mode={self.mode} paths={len(self.paths)} ttl={round(self.remaining_seconds)}s>"
        )


class WorkspaceLeaseManager:
    """Manages multi-agent file access leases backed by .rollback/leases.json."""

    def __init__(self, session: Any):
        self.session = session
        self.leases_file: Path = self.session.rollback_dir / "leases.json"
        self.lock_file: Path = self.session.rollback_dir / "leases.lock"

    @contextlib.contextmanager
    def _locked(self):
        """Hold an exclusive OS-level lock on the lease store for one read-modify-write.

        Without it two agents can both read the store, both see no conflict and both
        write a lease for the same path.
        """
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_file, "a+b") as fh:
            if os.name == "nt":  # pragma: no cover - exercised on Windows only
                import msvcrt

                fh.seek(0)
                while True:
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError:
                        continue
                try:
                    yield
                finally:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _normalize_path(self, p: Union[str, Path]) -> str:
        path = Path(p)
        if path.is_absolute():
            try:
                path = path.resolve().relative_to(Path(self.session.workspace_dir).resolve())
            except ValueError:
                raise ValueError(f"Lease path is outside the workspace: {p}")
        norm = posixpath.normpath(str(path).replace("\\", "/")).strip("/")
        if norm == ".":
            norm = ""
        if norm == ".." or norm.startswith("../"):
            raise ValueError(f"Lease path is outside the workspace: {p}")
        return norm

    def _load_leases(self) -> List[WorkspaceLease]:
        if not self.leases_file.exists():
            return []
        try:
            with open(self.leases_file, "r", encoding="utf-8") as f:
                raw_list = json.load(f)
            if not isinstance(raw_list, list):
                raise ValueError("lease store is not a list")
            return [
                WorkspaceLease(
                    lease_id=str(item["lease_id"]),
                    agent_id=str(item["agent_id"]),
                    paths=[str(x) for x in item["paths"]],
                    mode=str(item.get("mode", "exclusive")),
                    created_at=float(item["created_at"]),
                    expires_at=float(item["expires_at"]),
                    token=str(item["token"]),
                )
                for item in raw_list
            ]
        except Exception as e:
            # Treating an unreadable store as empty would hand out leases that
            # conflict with ones other agents still hold.
            raise LeaseStoreError(f"Cannot read lease store {self.leases_file}: {e}") from e

    def _save_leases(self, leases: List[WorkspaceLease]) -> None:
        self.leases_file.parent.mkdir(parents=True, exist_ok=True)
        raw_list = [
            {
                "lease_id": lease.lease_id,
                "agent_id": lease.agent_id,
                "paths": lease.paths,
                "mode": lease.mode,
                "created_at": lease.created_at,
                "expires_at": lease.expires_at,
                "token": lease.token,
            }
            for lease in leases
        ]
        fd, tmp_name = tempfile.mkstemp(dir=str(self.leases_file.parent), prefix=".leases-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(raw_list, f, indent=2)
            os.replace(tmp_name, self.leases_file)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    def clean_expired(self) -> int:
        """Purge all expired leases from the database. Returns count of purged leases."""
        with self._locked():
            return self._clean_expired_unlocked()

    def _clean_expired_unlocked(self) -> int:
        leases = self._load_leases()
        active = [lease for lease in leases if not lease.is_expired]
        purged = len(leases) - len(active)
        if purged > 0:
            self._save_leases(active)
        return purged

    def acquire(
        self,
        agent_id: str,
        paths: List[Union[str, Path]],
        mode: str = "exclusive",
        ttl_seconds: float = 300.0,
    ) -> WorkspaceLease:
        """
        Acquire a path-level lease for an agent.
        Mode can be 'exclusive' (write lock) or 'shared' (read lock).
        Raises LeaseConflictError if a conflicting non-expired lease exists.
        A lease on a directory covers every path inside it.
        """
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("agent_id must be a non-empty string")
        if not paths:
            raise ValueError("At least one path is required")
        mode_norm = mode.lower()
        if mode_norm not in ("exclusive", "shared"):
            raise ValueError("Mode must be 'exclusive' or 'shared'")
        ttl_seconds = self._check_seconds(ttl_seconds, "ttl_seconds")
        target_paths = set(self._normalize_path(p) for p in paths)

        with self._locked():
            return self._acquire_unlocked(agent_id, target_paths, mode_norm, ttl_seconds)

    @staticmethod
    def _check_seconds(value: Any, name: str) -> float:
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a number")
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a number")
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"{name} must be a finite number of seconds, zero or more")
        return seconds

    def _acquire_unlocked(self, agent_id: str, target_paths: set, mode_norm: str, ttl_seconds: float) -> WorkspaceLease:
        leases = self._load_leases()
        active_leases = [lease for lease in leases if not lease.is_expired]

        conflicts = []
        for lease in active_leases:
            overlap = {p for p in target_paths if any(_paths_overlap(p, q) for q in lease.paths)}
            if overlap:
                # Exclusive conflicts with everything from other agents; shared conflicts with exclusive
                if lease.agent_id != agent_id:
                    if mode_norm == "exclusive" or lease.mode == "exclusive":
                        conflicts.append(
                            {
                                "lease_id": lease.lease_id,
                                "agent_id": lease.agent_id,
                                "overlapping_paths": sorted(list(overlap)),
                                "mode": lease.mode,
                                "expires_at": lease.expires_at,
                            }
                        )

        if conflicts:
            conflict_msg = (
                f"Path lease conflict for agent '{agent_id}': requested {len(target_paths)} paths, "
                f"conflicts with {len(conflicts)} active lease(s)."
            )
            raise LeaseConflictError(conflict_msg, conflicts)

        now = time.time()
        new_lease = WorkspaceLease(
            lease_id=f"lease_{uuid.uuid4().hex[:10]}",
            agent_id=agent_id,
            paths=sorted(list(target_paths)),
            mode=mode_norm,
            created_at=now,
            expires_at=now + ttl_seconds,
            token=secrets.token_hex(16),
        )

        active_leases.append(new_lease)
        self._save_leases(active_leases)
        return new_lease

    def renew(self, token: str, additional_seconds: float = 300.0) -> WorkspaceLease:
        """Heartbeat renewal: extend remaining TTL of an active lease."""
        additional_seconds = self._check_seconds(additional_seconds, "additional_seconds")
        with self._locked():
            leases = self._load_leases()
            for lease in leases:
                if secrets.compare_digest(lease.token, str(token)):
                    if lease.is_expired:
                        raise ValueError(f"Cannot renew expired lease '{lease.lease_id}'")
                    lease.expires_at = time.time() + additional_seconds
                    self._save_leases(leases)
                    return lease
        raise KeyError("Lease with the given token not found")

    def release(self, token: str) -> bool:
        """Release a lease using its secret token."""
        with self._locked():
            leases = self._load_leases()
            kept = [lease for lease in leases if not secrets.compare_digest(lease.token, str(token))]
            if len(kept) != len(leases):
                self._save_leases(kept)
                return True
            return False

    def revoke(self, lease_id: str) -> bool:
        """Administrative force-revocation by lease_id."""
        with self._locked():
            leases = self._load_leases()
            kept = [lease for lease in leases if lease.lease_id != lease_id]
            if len(kept) != len(leases):
                self._save_leases(kept)
                return True
            return False

    def list_active(self) -> List[WorkspaceLease]:
        """List all active non-expired leases."""
        with self._locked():
            self._clean_expired_unlocked()
            return [lease for lease in self._load_leases() if not lease.is_expired]
