from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from .security import SecurityPolicy, SecurityViolationError


class _ContentChangedError(Exception):
    """A file changed between hashing it and copying it into the journal."""


@dataclass
class FileState:
    path: str
    exists: bool
    sha256: Optional[str] = None
    size: int = 0
    mode: Optional[int] = None
    backup_path: Optional[str] = None


@dataclass
class Checkpoint:
    id: str
    label: str
    timestamp: float
    files: Dict[str, FileState] = field(default_factory=dict)
    parent_id: Optional[str] = None
    branch: str = "main"
    # True when the checkpoint only recorded some files (``target_files``). Files it
    # never looked at must be left alone on revert, not treated as newly created.
    partial: bool = False


@dataclass
class RevertPlan:
    """Preview of filesystem mutations that will occur upon revert."""
    target_checkpoint_id: str
    target_label: str
    files_to_restore: List[str] = field(default_factory=list)
    files_to_delete: List[str] = field(default_factory=list)
    files_to_resurrect: List[str] = field(default_factory=list)
    total_bytes_affected: int = 0

    @property
    def total_changes(self) -> int:
        return len(self.files_to_restore) + len(self.files_to_delete) + len(self.files_to_resurrect)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target_checkpoint_id": self.target_checkpoint_id,
            "target_label": self.target_label,
            "files_to_restore": self.files_to_restore,
            "files_to_delete": self.files_to_delete,
            "files_to_resurrect": self.files_to_resurrect,
            "total_bytes_affected": self.total_bytes_affected,
            "total_changes": self.total_changes,
        }


class RollbackSession:
    """
    Manages a transactional workspace session for an autonomous AI agent.
    Provides sub-5ms atomic checkpoints, security boundaries, diff previews, tags,
    branching timelines, dry-run revert planning, and portable bundle archiving.
    """

    DEFAULT_IGNORES = {
        ".git",
        ".rollback",
        "__pycache__",
        ".pytest_cache",
        ".venv",
        "venv",
        "node_modules",
        ".DS_Store",
    }

    def __init__(
        self,
        root_dir: str = ".",
        journal_dir: Optional[str] = None,
        ignore_patterns: Optional[Set[str]] = None,
        security_policy: Optional[SecurityPolicy] = None,
    ):
        self.root = Path(root_dir).resolve()
        self.root_dir = self.root
        self.journal_dir = Path(journal_dir) if journal_dir else self.root / ".rollback"
        self.blobs_dir = self.journal_dir / "blobs"
        self.checkpoints_dir = self.journal_dir / "checkpoints"
        self.ignores = set(self.DEFAULT_IGNORES) if ignore_patterns is None else set(ignore_patterns)
        self.security_policy = security_policy

        self.journal_dir.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoints_dir.mkdir(parents=True, exist_ok=True)

        self.history: List[str] = []
        self.tags: Dict[str, str] = {}
        self.branches: Dict[str, str] = {}
        self.current_branch: str = "main"

        self._load_history()
        self._load_tags()
        self._load_branches()

    @property
    def workspace_dir(self) -> Path:
        """Alias for root directory."""
        return self.root

    @property
    def rollback_dir(self) -> Path:
        """Alias for journal directory."""
        return self.journal_dir

    def _should_ignore(self, rel_path: Path) -> bool:
        parts = rel_path.parts
        for part in parts:
            if part in self.ignores:
                return True
        return False

    def _hash_file(self, filepath: Path) -> Tuple[str, int, int]:
        hasher = hashlib.sha256()
        size = 0
        with open(filepath, "rb") as f:
            while chunk := f.read(65536):
                hasher.update(chunk)
                size += len(chunk)
        mode = filepath.stat().st_mode
        return hasher.hexdigest(), size, mode

    def _store_blob(self, src: Path, digest: str) -> str:
        """Stores ``src`` under ``digest`` and returns the blob path.

        The copy goes to a temporary file that is renamed into place only after
        its own hash matches ``digest``, so an interrupted copy never leaves a
        truncated blob behind and a file edited mid-checkpoint is never stored
        under the hash of its earlier content.
        """
        dest = self.blobs_dir / digest[:2] / digest
        if dest.is_file():
            return str(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".tmp_")
        tmp = Path(tmp_name)
        try:
            hasher = hashlib.sha256()
            with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
                while chunk := f.read(65536):
                    hasher.update(chunk)
                    out.write(chunk)
            if hasher.hexdigest() != digest:
                raise _ContentChangedError(src)
            try:
                shutil.copystat(src, tmp)
            except OSError:
                pass
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return str(dest)

    def _snapshot_file(self, filepath: Path) -> Tuple[str, int, int, str]:
        """Hashes a file and stores its blob, retrying if it changes meanwhile."""
        for _ in range(5):
            digest, size, mode = self._hash_file(filepath)
            try:
                return digest, size, mode, self._store_blob(filepath, digest)
            except _ContentChangedError:
                continue
        raise RuntimeError(f"'{filepath}' kept changing while it was being checkpointed")

    _SHA256_RE = re.compile(r"[0-9a-f]{64}")

    def _blob_path_for(self, state: FileState) -> Optional[Path]:
        """Locates the journal blob for a recorded file state by its content digest.

        The blob is always looked up inside this session's own ``blobs_dir``. The
        ``backup_path`` stored in checkpoint JSON is an absolute path from the machine
        that created it, so it is not trusted: it breaks after ``import_bundle`` and a
        forged value could make revert copy an arbitrary file into the workspace.
        """
        digest = state.sha256 or ""
        if not self._SHA256_RE.fullmatch(digest):
            return None
        blob = self.blobs_dir / digest[:2] / digest
        return blob if blob.is_file() else None

    def _safe_workspace_path(self, rel_path: str) -> Path:
        """Maps a journal-relative path to an absolute path that stays inside the root.

        Rejects absolute paths, ``..`` components, and paths whose parent directory
        resolves outside the root (for example a directory replaced by a symlink).
        The final component itself may be a symlink: restores replace it via rename
        and removals unlink the link, so neither follows it.
        """
        posix = PurePosixPath(rel_path)
        native = Path(rel_path)
        if (
            not rel_path
            or posix.is_absolute()
            or native.is_absolute()
            or ".." in posix.parts
            or ".." in native.parts
        ):
            raise SecurityViolationError(f"Refusing unsafe journal path '{rel_path}'")
        target = self.root / native
        try:
            target.parent.resolve().relative_to(self.root)
        except ValueError:
            raise SecurityViolationError(
                f"Refusing to write '{rel_path}': its parent resolves outside workspace root '{self.root}'"
            )
        return target

    def _resolves_inside_root(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.root)
        except (ValueError, OSError, RuntimeError):
            return False
        return True

    def _record_file(self, filepath: Path, store_blobs: bool) -> Tuple[str, int, int, Optional[str]]:
        if store_blobs:
            return self._snapshot_file(filepath)
        digest, size, mode = self._hash_file(filepath)
        return digest, size, mode, None

    def scan_workspace(
        self,
        target_files: Optional[List[str]] = None,
        store_blobs: bool = True,
    ) -> Dict[str, FileState]:
        """Scans workspace or target files and records current state.

        With ``store_blobs=False`` files are only hashed, so comparisons such
        as plans, drift scans and diffs leave the journal untouched.
        """
        states: Dict[str, FileState] = {}

        if target_files:
            for tf in target_files:
                if self.security_policy:
                    self.security_policy.validate_target_path(self.root / tf)

                p = (self.root / tf).resolve()
                try:
                    rel = p.relative_to(self.root).as_posix()
                except ValueError:
                    continue
                if self._should_ignore(Path(rel)):
                    continue
                if p.exists() and p.is_file():
                    digest, size, mode, backup = self._record_file(p, store_blobs)
                    states[rel] = FileState(path=rel, exists=True, sha256=digest, size=size, mode=mode, backup_path=backup)
                else:
                    states[rel] = FileState(path=rel, exists=False)
            return states

        for root, dirs, files in os.walk(self.root):
            dirs[:] = [d for d in dirs if d not in self.ignores]
            for file in files:
                p = Path(root) / file
                if p.is_symlink() and not self._resolves_inside_root(p):
                    # Never copy a file from outside the workspace into the journal
                    # (and from there into exported bundles) through a symlink.
                    continue
                try:
                    rel = p.relative_to(self.root).as_posix()
                except ValueError:
                    continue
                if self._should_ignore(Path(rel)):
                    continue
                try:
                    digest, size, mode, backup = self._record_file(p, store_blobs)
                    states[rel] = FileState(path=rel, exists=True, sha256=digest, size=size, mode=mode, backup_path=backup)
                except (PermissionError, FileNotFoundError):
                    continue

        return states

    def checkpoint(self, label: str = "snapshot", target_files: Optional[List[str]] = None) -> Checkpoint:
        """Creates an immutable checkpoint of the workspace state."""
        cid = f"cp_{int(time.time() * 1000)}_{len(self.history):04d}"
        branch_head = self.branches.get(self.current_branch)
        parent = branch_head if branch_head else (self.history[-1] if self.history else None)
        files = self.scan_workspace(target_files)

        cp = Checkpoint(
            id=cid,
            label=label,
            timestamp=time.time(),
            files=files,
            parent_id=parent,
            branch=self.current_branch,
            partial=bool(target_files),
        )

        cp_file = self.checkpoints_dir / f"{cid}.json"
        _write_json_atomic(cp_file, asdict(cp), indent=2)

        self.history.append(cid)
        self.branches[self.current_branch] = cid
        self._save_history()
        self._save_branches()

        return cp

    _HEAD_ANCESTOR_RE = re.compile(r"HEAD~(\d*)", re.IGNORECASE)

    def resolve_checkpoint_id(self, target: str) -> str:
        """Resolves a checkpoint identifier from an exact ID, tag, branch, HEAD or HEAD~N."""
        if target.upper() == "HEAD":
            if not self.history:
                raise ValueError("No checkpoints exist in history.")
            # HEAD is the tip of the branch that is checked out, not whichever
            # checkpoint was created last on any branch.
            branch_head = self.branches.get(self.current_branch)
            if branch_head in self.history:
                return branch_head
            return self.history[-1]

        if target in self.tags:
            return self.tags[target]

        if target in self.branches:
            return self.branches[target]

        ancestor = self._HEAD_ANCESTOR_RE.fullmatch(target)
        if ancestor:
            steps = int(ancestor.group(1) or 1)
            cid = self.resolve_checkpoint_id("HEAD")
            for _ in range(steps):
                cp = self.get_checkpoint(cid) if cid in self.history else None
                if cp is None or cp.parent_id not in self.history:
                    raise ValueError(
                        f"'{target}' goes back further than the checkpoint history."
                    )
                cid = cp.parent_id
            return cid

        if target in self.history:
            return target

        matches = [cid for cid in self.history if target and cid.startswith(target)]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise ValueError(
                f"Checkpoint prefix '{target}' is ambiguous: it matches "
                f"{len(matches)} checkpoints. Use a longer prefix or the full ID."
            )

        raise ValueError(f"Checkpoint or tag/branch '{target}' not found in history.")

    def get_checkpoint(self, checkpoint_id: str) -> Optional[Checkpoint]:
        cid = self.resolve_checkpoint_id(checkpoint_id)
        cp_file = self.checkpoints_dir / f"{cid}.json"
        if not cp_file.exists():
            return None
        with open(cp_file, "r") as f:
            data = json.load(f)
        files = {k: FileState(**v) for k, v in data.get("files", {}).items()}
        return Checkpoint(
            id=data["id"],
            label=data["label"],
            timestamp=data["timestamp"],
            files=files,
            parent_id=data.get("parent_id"),
            branch=data.get("branch", "main"),
            partial=bool(data.get("partial", False)),
        )

    @staticmethod
    def _permissions_differ(current: FileState, recorded: FileState) -> bool:
        """True when a file's permission bits changed since it was recorded."""
        if current.mode is None or recorded.mode is None:
            return False
        return (current.mode & 0o7777) != (recorded.mode & 0o7777)

    def plan_revert(self, checkpoint_id: str = "HEAD") -> RevertPlan:
        """Generates a dry-run plan of operations required to revert without modifying disk."""
        cid = self.resolve_checkpoint_id(checkpoint_id)
        cp = self.get_checkpoint(cid)
        if not cp:
            raise ValueError(f"Checkpoint '{cid}' does not exist.")

        current_states = self.scan_workspace(store_blobs=False)
        files_to_restore = []
        files_to_delete = []
        files_to_resurrect = []
        total_bytes = 0

        # Check files in checkpoint
        for rel_path, state in cp.files.items():
            curr = current_states.get(rel_path)
            if not state.exists:
                if curr and curr.exists:
                    files_to_delete.append(rel_path)
            elif not curr or not curr.exists:
                files_to_resurrect.append(rel_path)
                total_bytes += state.size
            elif curr.sha256 != state.sha256 or self._permissions_differ(curr, state):
                files_to_restore.append(rel_path)
                total_bytes += state.size

        # Check newly created files not in checkpoint. A partial checkpoint never
        # looked at the other files, so they are not "new" and must be kept.
        if not cp.partial:
            for rel_path, curr in current_states.items():
                if rel_path not in cp.files and curr.exists:
                    if rel_path not in files_to_delete:
                        files_to_delete.append(rel_path)

        return RevertPlan(
            target_checkpoint_id=cid,
            target_label=cp.label,
            files_to_restore=sorted(files_to_restore),
            files_to_delete=sorted(files_to_delete),
            files_to_resurrect=sorted(files_to_resurrect),
            total_bytes_affected=total_bytes,
        )

    def revert(self, checkpoint_id: str = "HEAD", dry_run: bool = False) -> Union[Dict[str, str], RevertPlan]:
        """
        Reverts the workspace to match the target checkpoint.
        If dry_run=True, returns RevertPlan without mutating disk.
        """
        if dry_run:
            return self.plan_revert(checkpoint_id)

        cid = self.resolve_checkpoint_id(checkpoint_id)
        cp = self.get_checkpoint(cid)
        if not cp:
            raise ValueError(f"Checkpoint '{cid}' does not exist.")

        current_states = self.scan_workspace(store_blobs=False)
        actions: Dict[str, str] = {}

        # Phase 1: validate every path and locate every blob before touching disk, so a
        # corrupted or forged journal aborts the revert instead of leaving the workspace
        # half reverted (with newly created files already deleted).
        removals: List[Tuple[str, Path]] = []
        restores: List[Tuple[str, Path, Path, Optional[int]]] = []

        for rel_path in current_states:
            if rel_path not in cp.files and not cp.partial:
                target_file = self._safe_workspace_path(rel_path)
                if self.security_policy:
                    self.security_policy.validate_target_path(target_file)
                removals.append((rel_path, target_file))

        blocking_dirs: List[Tuple[str, Path]] = []
        for rel_path, state in cp.files.items():
            target_file = self._safe_workspace_path(rel_path)
            curr = current_states.get(rel_path)

            # The policy guards files this revert would change. A protected file
            # that is already in its recorded state (an untouched .env) must not
            # block reverting everything else.
            if not state.exists:
                if curr and curr.exists:
                    if self.security_policy:
                        self.security_policy.validate_target_path(target_file)
                    removals.append((rel_path, target_file))
                continue

            if (
                curr
                and curr.exists
                and curr.sha256 == state.sha256
                and not self._permissions_differ(curr, state)
            ):
                continue

            if self.security_policy:
                self.security_policy.validate_target_path(target_file)
            blob = self._blob_path_for(state)
            if blob is None:
                raise RuntimeError(f"Corrupted journal: backup blob missing for {rel_path}")
            if target_file.is_dir() and not target_file.is_symlink():
                blocking_dirs.append((rel_path, target_file))
            restores.append((rel_path, target_file, blob, state.mode))

        # A directory created where a checkpointed file used to be can be cleared
        # only if everything inside it is a new file this revert removes anyway.
        removal_targets = {target for _, target in removals}
        for rel_path, directory in blocking_dirs:
            if not self._only_contains(directory, removal_targets):
                raise RuntimeError(
                    f"Cannot restore '{rel_path}': a directory now occupies that path"
                )

        # Phase 2: apply. Each file is swapped in with an atomic rename.
        for rel_path, target_file in removals:
            if target_file.exists() and target_file.is_file():
                target_file.unlink()
                actions[rel_path] = "removed"

        for _, directory in blocking_dirs:
            for dirpath, _, _ in os.walk(directory, topdown=False):
                os.rmdir(dirpath)

        for rel_path, target_file, blob, mode in restores:
            target_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_swap = target_file.with_suffix(".tmp_rb_swap")
            try:
                shutil.copy2(blob, tmp_swap)
                if mode:
                    tmp_swap.chmod(mode)
                tmp_swap.replace(target_file)
            except BaseException:
                tmp_swap.unlink(missing_ok=True)
                raise
            actions[rel_path] = "restored"

        return actions

    @staticmethod
    def _only_contains(directory: Path, files: Set[Path]) -> bool:
        """True if every entry under ``directory`` is a file in ``files`` or a plain subdirectory."""
        for dirpath, dirnames, filenames in os.walk(directory):
            base = Path(dirpath)
            if any((base / d).is_symlink() for d in dirnames):
                return False
            if any(base / f not in files for f in filenames):
                return False
        return True

    def rollback_step(self, steps: int = 1) -> Dict[str, str]:
        """Rolls back the workspace state by N steps in history."""
        if not self.history or len(self.history) <= steps:
            raise IndexError("Cannot rollback beyond initial checkpoint.")
        target_idx = len(self.history) - 1 - steps
        target_cid = self.history[target_idx]
        actions = self.revert(target_cid)
        self.history = self.history[: target_idx + 1]
        self._save_history()
        # Move the branch tip back too, otherwise the next checkpoint would be
        # parented to a checkpoint that was just dropped from history.
        self.branches[self.current_branch] = target_cid
        self._save_branches()
        return actions

    def tag(self, checkpoint_id: str, tag_name: str) -> None:
        """Assigns a human-readable tag alias to a checkpoint."""
        cid = self.resolve_checkpoint_id(checkpoint_id)
        self.tags[tag_name] = cid
        self._save_tags()

    def get_tag(self, tag_name: str) -> Optional[str]:
        return self.tags.get(tag_name)

    def list_tags(self) -> Dict[str, str]:
        return dict(self.tags)

    def create_branch(self, branch_name: str, from_checkpoint: Optional[str] = None) -> str:
        """Creates a new timeline branch pointing to the specified or current HEAD checkpoint."""
        cid = self.resolve_checkpoint_id(from_checkpoint if from_checkpoint else "HEAD")
        self.branches[branch_name] = cid
        self._save_branches()
        return cid

    def checkout(self, branch_or_tag: str) -> Dict[str, str]:
        """Switches workspace to the target branch or tag and restores files."""
        cid = self.resolve_checkpoint_id(branch_or_tag)
        actions = self.revert(cid)
        if branch_or_tag in self.branches:
            self.current_branch = branch_or_tag
            self._save_branches()
        return actions

    def list_branches(self) -> Dict[str, Any]:
        """Returns branch dictionary with current active branch marked."""
        return {
            "current": self.current_branch,
            "branches": dict(self.branches),
        }

    def find_common_ancestor(self, cp1_id: str, cp2_id: str) -> Optional[str]:
        """Traces DAG parent links to find the lowest common ancestor of two checkpoints."""
        cid1 = self.resolve_checkpoint_id(cp1_id)
        cid2 = self.resolve_checkpoint_id(cp2_id)

        ancestors1: Set[str] = set()
        curr: Optional[str] = cid1
        while curr:
            ancestors1.add(curr)
            cp = self.get_checkpoint(curr)
            curr = cp.parent_id if cp else None

        curr = cid2
        while curr:
            if curr in ancestors1:
                return curr
            cp = self.get_checkpoint(curr)
            curr = cp.parent_id if cp else None

        return self.history[0] if self.history else None

    def merge_branch(
        self,
        source_branch: str,
        target_branch: Optional[str] = None,
        abort_on_conflict: bool = False,
    ) -> Any:
        """Merges changes from source_branch into target_branch (defaults to current branch)."""
        from .merge import MergeEngine
        return MergeEngine(self).merge(source_branch, target_branch, abort_on_conflict=abort_on_conflict)

    def export_bundle(self, output_archive: str | Path, include_blobs: bool = True) -> Path:
        """
        Packages the rollback session, checkpoints, metadata, and blobs into a portable
        compressed archive (.rbk.tar.gz) for cross-environment agent migration.
        """
        out_p = Path(output_archive).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)

        manifest = {
            "version": "0.3.0",
            "exported_at": time.time(),
            "root_name": self.root.name,
            "checkpoints_count": len(self.history),
            "history": self.history,
            "tags": self.tags,
            "branches": self.branches,
            "current_branch": self.current_branch,
        }
        manifest_file = self.journal_dir / "bundle_manifest.json"
        with open(manifest_file, "w") as f:
            json.dump(manifest, f, indent=2)

        with tarfile.open(out_p, "w:gz") as tar:
            tar.add(self.journal_dir, arcname=".rollback")

        if manifest_file.exists():
            manifest_file.unlink()

        return out_p

    @classmethod
    def import_bundle(
        cls,
        archive_path: str | Path,
        target_root: str | Path = ".",
        security_policy: Optional[SecurityPolicy] = None,
    ) -> "RollbackSession":
        """
        Restores a rollback session from an exported .rbk.tar.gz archive into target_root.
        """
        arch_p = Path(archive_path).resolve()
        if not arch_p.exists():
            raise FileNotFoundError(f"Bundle archive '{archive_path}' not found.")

        dest_root = Path(target_root).resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
        dest_journal = dest_root / ".rollback"

        with tarfile.open(arch_p, "r:gz") as tar:
            members = tar.getmembers()
            # Check every entry before extracting anything. A bundle only ever holds
            # the .rollback journal as plain files and directories; anything else
            # (workspace files, links, devices) could overwrite files in target_root.
            for member in members:
                parts = [p for p in PurePosixPath(member.name).parts if p != "."]
                if not parts or parts[0] != ".rollback":
                    raise SecurityViolationError(
                        f"Bundle entry '{member.name}' is outside the .rollback journal"
                    )
                if not (member.isfile() or member.isdir()):
                    raise SecurityViolationError(
                        f"Bundle entry '{member.name}' is not a regular file or directory"
                    )
                target_path = (dest_root / member.name).resolve()
                try:
                    target_path.relative_to(dest_journal)
                except ValueError:
                    raise SecurityViolationError(f"Malicious tar entry detected outside root: {member.name}")
            for member in members:
                if hasattr(tarfile, "data_filter"):
                    tar.extract(member, path=dest_root, filter="data")
                else:
                    tar.extract(member, path=dest_root)

        return cls(root_dir=str(dest_root), journal_dir=str(dest_journal), security_policy=security_policy)

    def clean(self, keep_last: int = 10, purge_all: bool = False) -> Dict[str, int]:
        """Prunes old checkpoints and deletes orphaned blobs."""
        if purge_all:
            retained_ids = set()
            removed_ids = set(self.history)
        else:
            keep_count = max(0, keep_last)
            retained_ids = set(self.history[-keep_count:] if keep_count > 0 else [])
            removed_ids = set(self.history[:-keep_count] if keep_count > 0 else self.history)

        checkpoints_removed = 0
        for cid in removed_ids:
            cp_file = self.checkpoints_dir / f"{cid}.json"
            if cp_file.exists():
                cp_file.unlink()
                checkpoints_removed += 1

        self.history = [cid for cid in self.history if cid in retained_ids]
        self._save_history()

        self.tags = {k: v for k, v in self.tags.items() if v in retained_ids}
        self._save_tags()

        self.branches = {k: v for k, v in self.branches.items() if v in retained_ids}
        self._save_branches()

        active_digests: Set[str] = set()
        for cid in retained_ids:
            cp = self.get_checkpoint(cid)
            if cp:
                for f_state in cp.files.values():
                    if f_state.sha256:
                        active_digests.add(f_state.sha256)

        blobs_removed = 0
        bytes_reclaimed = 0

        for root, _, files in os.walk(self.blobs_dir):
            for file in files:
                blob_path = Path(root) / file
                digest = file
                if digest not in active_digests:
                    try:
                        sz = blob_path.stat().st_size
                        blob_path.unlink()
                        blobs_removed += 1
                        bytes_reclaimed += sz
                    except (OSError, FileNotFoundError):
                        pass

        for root, dirs, _ in os.walk(self.blobs_dir, topdown=False):
            for d in dirs:
                dir_path = Path(root) / d
                try:
                    dir_path.rmdir()
                except OSError:
                    pass

        return {
            "checkpoints_removed": checkpoints_removed,
            "blobs_removed": blobs_removed,
            "bytes_reclaimed": bytes_reclaimed,
        }

    def _save_history(self) -> None:
        hist_path = self.journal_dir / "history.json"
        _write_json_atomic(hist_path, self.history)

    def to_html(
        self,
        output_path: Optional[Union[str, Path]] = None,
        title: str = "Rollback Session Dossier",
    ) -> str:
        """Renders an interactive dark-mode HTML visual dossier for this session."""
        from .html_report import render_html_report
        return render_html_report(self, output_path=output_path, title=title)

    def revert_file(
        self,
        checkpoint_id: str,
        path: Union[str, Path],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Selectively reverts a single file to its state at a target checkpoint."""
        return self.revert_files(checkpoint_id, [path], dry_run=dry_run)

    def revert_files(
        self,
        checkpoint_id: str,
        paths: List[Union[str, Path]],
        dry_run: bool = False,
        backup_checkpoint: bool = True,
    ) -> Dict[str, Any]:
        """Selectively reverts multiple files to their states at a target checkpoint."""
        from .selective import SelectiveRevertEngine
        engine = SelectiveRevertEngine(self)
        return engine.revert_files(
            checkpoint_id=checkpoint_id,
            file_paths=paths,
            dry_run=dry_run,
            backup_checkpoint=backup_checkpoint,
        )

    def cherry_pick(
        self,
        source_checkpoint_id: str,
        paths: List[Union[str, Path]],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Imports specific file versions from an alternate checkpoint/branch into current workspace."""
        from .selective import SelectiveRevertEngine
        engine = SelectiveRevertEngine(self)
        return engine.cherry_pick_files(
            source_checkpoint_id=source_checkpoint_id,
            file_paths=paths,
            dry_run=dry_run,
        )

    def check_integrity(
        self,
        paths: Optional[List[Union[str, Path]]] = None,
        strict: bool = False,
    ) -> Any:
        """Audits workspace files for syntax and structural integrity."""
        from .integrity import IntegrityGate
        return IntegrityGate.check_workspace(
            root_dir=self.root,
            paths=paths,
            ignores=self.ignores,
            strict=strict,
        )

    def scan_drift(self, paths: Optional[List[str]] = None) -> Any:
        """Scans uncommitted workspace drift against the HEAD checkpoint."""
        from .sentinel import WorkspaceSentinel
        sentinel = WorkspaceSentinel(self)
        return sentinel.scan_drift(paths=paths)

    def auto_checkpoint(
        self,
        trigger_label: str = "sentinel_auto",
        min_changes: int = 1,
        tag: Optional[str] = None,
    ) -> Optional[Checkpoint]:
        """Creates an automated checkpoint if observed workspace drift exceeds min_changes."""
        from .sentinel import WorkspaceSentinel
        sentinel = WorkspaceSentinel(self)
        return sentinel.auto_checkpoint(trigger_label=trigger_label, min_changes=min_changes, tag=tag)

    def replay(
        self,
        target_identifier: str,
        step_by_step: bool = False,
        dry_run: bool = False,
        on_step: Optional[Any] = None,
    ) -> Any:
        """Deterministically replays workspace state to target checkpoint or tag."""
        from .replay import ReplayEngine
        engine = ReplayEngine(self)
        return engine.replay(
            target_identifier=target_identifier,
            step_by_step=step_by_step,
            dry_run=dry_run,
            on_step=on_step,
        )

    def heal(
        self,
        command: Union[str, List[str]],
        cwd: Optional[Union[str, Path]] = None,
        auto_revert: bool = True,
        timeout_seconds: float = 120.0,
        env: Optional[Dict[str, str]] = None,
        checkpoint_message: Optional[str] = None,
        baseline_checkpoint_id: Optional[str] = None,
    ) -> Any:
        """Executes a command under auto-heal watchdog; reverts workspace if command fails."""
        from .healer import AutoHealer
        healer = AutoHealer(self)
        return healer.run_guarded(
            command=command,
            cwd=cwd,
            auto_revert=auto_revert,
            timeout_seconds=timeout_seconds,
            env=env,
            checkpoint_message=checkpoint_message,
            baseline_checkpoint_id=baseline_checkpoint_id,
        )

    def speculative_sandbox(self) -> Any:
        """Opens an in-memory copy-on-write overlay sandbox atop this session."""
        from .sandbox import SpeculativeSandbox
        return SpeculativeSandbox(self)

    @property
    def lease_manager(self) -> Any:
        """Returns the multi-agent workspace lease coordinator."""
        from .lease import WorkspaceLeaseManager
        return WorkspaceLeaseManager(self)

    def acquire_lease(
        self,
        agent_id: str,
        paths: List[Union[str, Path]],
        mode: str = "exclusive",
        ttl_seconds: float = 300.0,
    ) -> Any:
        """Acquires a multi-agent file lease."""
        return self.lease_manager.acquire(
            agent_id=agent_id, paths=paths, mode=mode, ttl_seconds=ttl_seconds
        )

    def release_lease(self, token: str) -> bool:
        """Releases a multi-agent file lease."""
        return self.lease_manager.release(token)

    def create_checkpoint(
        self,
        label: str = "snapshot",
        tag: Optional[str] = None,
        target_files: Optional[List[str]] = None,
    ) -> Checkpoint:
        """Alias for checkpoint creation with optional immediate tagging."""
        cp = self.checkpoint(label=label, target_files=target_files)
        if tag:
            self.tag(cp.id, tag)
        return cp

    def list_checkpoints(self) -> List[Checkpoint]:
        """Returns all checkpoints in session history in chronological order."""
        res: List[Checkpoint] = []
        for cid in self.history:
            cp = self.get_checkpoint(cid)
            if cp is not None:
                res.append(cp)
        return res

    def get_current_branch(self) -> str:
        """Returns active branch name."""
        return self.current_branch

    @property
    def invariant_gate(self) -> Any:
        """Returns the invariant assertion gate for this workspace."""
        from .invariants import InvariantGate
        return InvariantGate(self.root)

    def assert_invariants(self, strict: bool = False) -> Any:
        """Evaluates declared invariant rules across the workspace."""
        return self.invariant_gate.evaluate(strict=strict)

    @property
    def shadow_manager(self) -> Any:
        """Returns the ephemeral shadow clone and hypothesis explorer."""
        from .shadow import ShadowCloneManager
        return ShadowCloneManager(self)

    @property
    def timeline(self) -> Any:
        """Returns the timeline DAG and visual tree visualizer."""
        from .timeline import TimelineGraph
        return TimelineGraph(self)

    @property
    def cas_store(self) -> Any:
        """Returns the Content-Addressed Storage (CAS) deduplication store."""
        from .cas import CASStore
        return CASStore(self.journal_dir / "cas")

    def _load_history(self) -> None:
        hist_path = self.journal_dir / "history.json"
        if hist_path.exists():
            with open(hist_path, "r") as f:
                self.history = json.load(f)

    def _save_tags(self) -> None:
        tags_path = self.journal_dir / "tags.json"
        _write_json_atomic(tags_path, self.tags)

    def _load_tags(self) -> None:
        tags_path = self.journal_dir / "tags.json"
        if tags_path.exists():
            with open(tags_path, "r") as f:
                self.tags = json.load(f)

    def _save_branches(self) -> None:
        branch_path = self.journal_dir / "branches.json"
        payload = {
            "current": self.current_branch,
            "branches": self.branches,
        }
        _write_json_atomic(branch_path, payload)

    def _load_branches(self) -> None:
        branch_path = self.journal_dir / "branches.json"
        if branch_path.exists():
            try:
                with open(branch_path, "r") as f:
                    data = json.load(f)
                    self.current_branch = data.get("current", "main")
                    self.branches = data.get("branches", {})
            except Exception:
                pass


def _write_json_atomic(path: Path, data: Any, indent: Optional[int] = None) -> None:
    """Writes JSON to a temporary file and renames it over ``path``.

    Journal files are rewritten on every checkpoint; writing them in place means a
    crash or Ctrl+C mid write leaves truncated JSON that the next session cannot
    load. A rename either keeps the old file or installs the complete new one.
    """
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, indent=indent)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def create_session(root_dir: str = ".", security_policy: Optional[SecurityPolicy] = None) -> RollbackSession:
    return RollbackSession(root_dir, security_policy=security_policy)
