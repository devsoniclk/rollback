from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Set, Tuple, TYPE_CHECKING

from .diff import compute_diff
from .security import SecurityViolationError

if TYPE_CHECKING:
    from .core import RollbackSession


@dataclass
class PatchApplyResult:
    """Summary of patch application."""
    status: str  # 'applied', 'dry_run_success', 'failed'
    files_affected: List[str] = field(default_factory=list)
    failed_hunks: List[Dict[str, Any]] = field(default_factory=list)
    pre_checkpoint: Optional[str] = None
    post_checkpoint: Optional[str] = None
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "files_affected": self.files_affected,
            "failed_hunks": self.failed_hunks,
            "pre_checkpoint": self.pre_checkpoint,
            "post_checkpoint": self.post_checkpoint,
            "message": self.message,
        }


def export_patch(
    session: RollbackSession,
    from_checkpoint: str,
    to_checkpoint: Optional[str] = None,
    output_file: Optional[str | Path] = None,
) -> str:
    """
    Generates a standard unified diff patch representation between two checkpoints
    or against the live workspace.
    """
    diff_summary = compute_diff(session, from_checkpoint, to_checkpoint)
    header = [
        "# Rollback Unified Patch",
        f"# From: {diff_summary.from_id}",
        f"# To: {diff_summary.to_id}",
        f"# Timestamp: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}",
        f"# Files changed: {diff_summary.total_files_changed}",
        "",
    ]

    from_cp = session.get_checkpoint(diff_summary.from_id)
    live = diff_summary.to_id == "LIVE_WORKSPACE"
    to_cp = None if live else session.get_checkpoint(diff_summary.to_id)

    body: List[str] = []
    for f in diff_summary.files:
        if f.patch:
            body.append(f"diff --git a/{f.path} b/{f.path}\n")
            # git apply needs these lines to tell a created or deleted file from
            # one renamed to or from a file called 'dev/null'.
            if f.change_type == "added":
                mode = _git_mode(to_cp.files.get(f.path).mode if to_cp else _live_mode(session, f.path))
                body.append(f"new file mode {mode}\n")
            elif f.change_type == "deleted":
                mode = _git_mode(from_cp.files.get(f.path).mode if from_cp else None)
                body.append(f"deleted file mode {mode}\n")
            body.append(f.patch)
            if not f.patch.endswith("\n"):
                body.append("\n")

    full_patch = "\n".join(header) + "".join(body)

    if output_file:
        out_p = Path(output_file).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(full_patch.encode("utf-8"))

    return full_patch


def _live_mode(session: RollbackSession, rel_path: str) -> Optional[int]:
    try:
        return (session.root / rel_path).stat().st_mode
    except OSError:
        return None


def _git_mode(mode: Optional[int]) -> str:
    """The file mode git records for a regular file: executable or not."""
    return "100755" if mode is not None and mode & 0o111 else "100644"


_HUNK_HEADER_RE = re.compile(r"^@@\s*-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s*@@")


def _header_path(line: str) -> str:
    """The path on a '---' or '+++' line, without any trailing timestamp."""
    return line[4:].rstrip("\r\n").split("\t")[0].strip()


def _split_lines(text: str) -> List[str]:
    """Lines of text ending at "\n" only, each keeping its line break.

    str.splitlines also breaks at form feeds, "\x1c" to "\x1e", U+0085 and
    U+2028, which are ordinary characters inside a line of a diff.
    """
    lines = text.split("\n")
    out = [line + "\n" for line in lines[:-1]]
    if lines[-1]:
        out.append(lines[-1])
    return out


def _drop_line_break(line: str) -> str:
    return line[:-1] if line.endswith("\n") else line


def _apply_hunks_to_lines(lines: List[str], hunks: List[List[str]]) -> Tuple[List[str], bool, str]:
    """
    Applies unified diff hunks sequentially to an array of lines.
    Returns (new_lines, success, error_message).
    """
    res = list(lines)
    # Hunk line numbers refer to the original file. Every hunk applied before
    # this one has shifted the lines below it by the lines it added or removed.
    offset = 0
    for hunk in hunks:
        hunk_header = hunk[0]
        m = _HUNK_HEADER_RE.match(hunk_header)
        if not m:
            continue
        old_start = int(m.group(1))
        # Hunk line index is 1-based, adjust to 0-based. A hunk with no old
        # lines ("-5,0") inserts after line 5 rather than at it.
        old_count = int(m.group(2)) if m.group(2) is not None else 1
        expected_idx = old_start if old_count == 0 else old_start - 1
        idx = max(0, expected_idx + offset)

        # Separate lines by operation
        expected_old: List[str] = []
        new_chunk: List[str] = []
        last_side = ""
        for line in hunk[1:]:
            if line.startswith(" "):
                expected_old.append(line[1:])
                new_chunk.append(line[1:])
                last_side = " "
            elif line.startswith("-"):
                expected_old.append(line[1:])
                last_side = "-"
            elif line.startswith("+"):
                new_chunk.append(line[1:])
                last_side = "+"
            elif line.startswith("\\"):
                # "\ No newline at end of file": the line before it has no
                # line break in the file it belongs to.
                if last_side in (" ", "-") and expected_old:
                    expected_old[-1] = _drop_line_break(expected_old[-1])
                if last_side in (" ", "+") and new_chunk:
                    new_chunk[-1] = _drop_line_break(new_chunk[-1])

        # Verify context match at the expected line, then at the nearest lines
        # around it, so a drifted hunk lands on its closest matching context.
        match_len = len(expected_old)
        found_idx = -1
        search_radius = 20
        for distance in range(search_radius + 1):
            for cand in ((idx,) if distance == 0 else (idx - distance, idx + distance)):
                if 0 <= cand and cand + match_len <= len(res) and res[cand : cand + match_len] == expected_old:
                    found_idx = cand
                    break
            if found_idx != -1:
                break

        if found_idx == -1:
            return res, False, f"Hunk context failed: {hunk_header.strip()}"
        res[found_idx : found_idx + match_len] = new_chunk
        offset = found_idx - expected_idx + len(new_chunk) - match_len

    return res, True, ""


def _resolve_patch_target(session: RollbackSession, rel_path: str) -> Path:
    """
    Maps a path named in a patch header to a file inside the workspace root.
    Patch text usually comes from an agent, so '../' segments, absolute paths and
    symlinks that lead outside the root are rejected, and the session's security
    policy (protected files such as .env) is enforced.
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
        raise SecurityViolationError(f"Unsafe path in patch header: '{rel_path}'")
    target = session.root / native
    try:
        target.resolve().relative_to(session.root)
    except ValueError:
        raise SecurityViolationError(
            f"Patch target '{rel_path}' resolves outside workspace root '{session.root}'"
        )
    if session.security_policy:
        session.security_policy.validate_target_path(target)
    return target


def apply_patch(
    session: RollbackSession,
    patch_content_or_path: str | Path,
    dry_run: bool = False,
    abort_on_failure: bool = True,
) -> PatchApplyResult:
    """
    Applies a unified patch to the live workspace files with atomic pre-patch checkpointing.
    """
    # A patch always spans several lines, so text with a newline is content,
    # never a file name. This stops patch text from being read as a path.
    is_path = isinstance(patch_content_or_path, Path) or "\n" not in str(patch_content_or_path)
    p_path = Path(patch_content_or_path)
    if is_path and p_path.is_file():
        # Read without newline translation so "\r\n" in content lines survives.
        patch_text = p_path.read_bytes().decode("utf-8", errors="surrogateescape")
    else:
        patch_text = str(patch_content_or_path)

    # Parse file patches. A hunk is read for exactly the number of lines its
    # header announces, so a removed line such as "-- comment" (shown as
    # "--- comment") is never mistaken for a file header.
    file_patches: Dict[str, List[List[str]]] = {}
    deleted_files: Set[str] = set()
    current_file: Optional[str] = None
    old_file: Optional[str] = None
    current_hunk: Optional[List[str]] = None
    old_left = new_left = 0

    for line in _split_lines(patch_text):
        if current_hunk is not None and (old_left > 0 or new_left > 0):
            if line.startswith(" ") or line in ("\n", "\r\n"):
                old_left -= 1
                new_left -= 1
                current_hunk.append(line if line.startswith(" ") else " " + line)
                continue
            if line.startswith("-"):
                old_left -= 1
                current_hunk.append(line)
                continue
            if line.startswith("+"):
                new_left -= 1
                current_hunk.append(line)
                continue
            if line.startswith("\\"):
                current_hunk.append(line)
                continue
            # A truncated hunk: stop reading it and treat this line as a header.
            old_left = new_left = 0
        elif current_hunk is not None and line.startswith("\\"):
            # "\ No newline at end of file" right after a hunk's last line.
            current_hunk.append(line)
            continue

        if line.startswith("diff --git"):
            # diff --git a/path b/path
            parts = line.strip().split()
            old_file = None
            if len(parts) >= 4:
                b_path = parts[3]
                if b_path.startswith("b/"):
                    current_file = b_path[2:]
                else:
                    current_file = b_path
                file_patches[current_file] = []
                current_hunk = None
        elif line.startswith("--- "):
            # --- a/path, or /dev/null for a created file
            clean = _header_path(line)
            old_file = None if clean == "/dev/null" else (clean[2:] if clean.startswith("a/") else clean)
            current_hunk = None
        elif line.startswith("+++ "):
            # +++ b/path, or /dev/null for a deleted file
            clean = _header_path(line)
            if clean == "/dev/null":
                target = old_file or current_file
                if target:
                    deleted_files.add(target)
            else:
                target = clean[2:] if clean.startswith("b/") else clean
            if target:
                current_file = target
                if current_file not in file_patches:
                    file_patches[current_file] = []
            current_hunk = None
        elif line.startswith("@@"):
            if current_file:
                m = _HUNK_HEADER_RE.match(line)
                old_left = int(m.group(2)) if m and m.group(2) is not None else 1
                new_left = int(m.group(4)) if m and m.group(4) is not None else 1
                current_hunk = [line]
                file_patches[current_file].append(current_hunk)

    if not file_patches:
        return PatchApplyResult(
            status="failed",
            message="No valid unified diff hunks found in patch.",
        )

    # A 'diff --git' header without hunks (rename, mode change, binary diff) has
    # nothing to apply; staging it would rewrite or create the file needlessly.
    file_patches = {k: v for k, v in file_patches.items() if v}
    if not file_patches:
        return PatchApplyResult(
            status="failed",
            message="No valid unified diff hunks found in patch.",
        )

    # Validate every target before reading or writing anything.
    targets: Dict[str, Path] = {}
    rejected: List[Dict[str, Any]] = []
    for rel_path in file_patches:
        try:
            targets[rel_path] = _resolve_patch_target(session, rel_path)
        except SecurityViolationError as exc:
            rejected.append({"file": rel_path, "error": str(exc)})
    if rejected:
        return PatchApplyResult(
            status="failed",
            failed_hunks=rejected,
            message=f"Patch rejected: {len(rejected)} file path(s) violate workspace containment.",
        )

    files_affected: List[str] = []
    failed_hunks: List[Dict[str, Any]] = []
    staged_contents: Dict[str, List[str]] = {}

    for rel_path, hunks in file_patches.items():
        file_path = targets[rel_path]
        orig_lines: List[str] = []
        if file_path.exists():
            # Bytes that are not UTF-8 survive as surrogates, so lines the
            # patch does not touch are written back exactly as they were.
            orig_lines = _split_lines(file_path.read_bytes().decode("utf-8", errors="surrogateescape"))

        new_lines, success, err_msg = _apply_hunks_to_lines(orig_lines, hunks)
        if success and rel_path in deleted_files and "".join(new_lines):
            success, err_msg = False, "File to delete still has content the patch does not remove"
        if not success:
            failed_hunks.append({"file": rel_path, "error": err_msg})
        else:
            files_affected.append(rel_path)
            staged_contents[rel_path] = new_lines

    if failed_hunks and abort_on_failure:
        return PatchApplyResult(
            status="failed",
            failed_hunks=failed_hunks,
            message=f"Patch application failed on {len(failed_hunks)} file(s).",
        )

    if dry_run:
        return PatchApplyResult(
            status="dry_run_success" if not failed_hunks else "failed",
            files_affected=files_affected,
            failed_hunks=failed_hunks,
            message=f"Dry-run simulation: {len(files_affected)} file(s) would be modified.",
        )

    # Save pre-patch checkpoint
    pre_cp = session.checkpoint(label="pre_patch_apply")

    # Apply staged contents to disk
    for rel_path, lines in staged_contents.items():
        dest = targets[rel_path]
        if rel_path in deleted_files:
            if dest.is_file() or dest.is_symlink():
                dest.unlink()
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes("".join(lines).encode("utf-8", errors="surrogateescape"))

    # Save post-patch checkpoint
    post_cp = session.checkpoint(label="post_patch_apply")

    return PatchApplyResult(
        status="applied",
        files_affected=files_affected,
        failed_hunks=failed_hunks,
        pre_checkpoint=pre_cp.id,
        post_checkpoint=post_cp.id,
        message=f"Applied patch successfully to {len(files_affected)} file(s).",
    )
