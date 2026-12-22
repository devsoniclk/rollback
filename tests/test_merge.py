import json
import pytest
from pathlib import Path
from rollback.core import RollbackSession
from rollback.merge import MergeConflictError
from rollback.security import SecurityViolationError


def test_merge_fast_forward(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    f = tmp_path / "app.py"
    f.write_text("v1_base\n")
    cp_base = session.checkpoint("base")

    session.create_branch("feature", from_checkpoint=cp_base.id)
    session.checkout("feature")

    f.write_text("v2_feature\n")
    session.checkpoint("feature_work")

    # Switch back to main (which is still at cp_base)
    session.checkout("main")
    assert f.read_text() == "v1_base\n"

    # Merge feature into main -> should be fast-forward
    res = session.merge_branch("feature")
    assert res.status == "fast-forward"
    assert f.read_text() == "v2_feature\n"


def test_merge_clean_distinct_files(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    f1 = tmp_path / "f1.py"
    f2 = tmp_path / "f2.py"
    f1.write_text("f1_base\n")
    f2.write_text("f2_base\n")
    session.checkpoint("base")

    session.create_branch("feature")
    session.checkout("feature")
    f2.write_text("f2_modified_in_feature\n")
    session.checkpoint("feature_f2")

    session.checkout("main")
    f1.write_text("f1_modified_in_main\n")
    session.checkpoint("main_f1")

    # Merge feature into main
    res = session.merge_branch("feature")
    assert res.status == "clean"
    assert not res.has_conflicts
    assert f1.read_text() == "f1_modified_in_main\n"
    assert f2.read_text() == "f2_modified_in_feature\n"


def test_merge_non_overlapping_lines(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    f = tmp_path / "module.py"
    f.write_text("line1\nline2\nline3\nline4\n")
    session.checkpoint("base")

    session.create_branch("feature")
    session.checkout("feature")
    f.write_text("line1\nline2\nline3\nline4_modified_in_feature\n")
    session.checkpoint("feature_change")

    session.checkout("main")
    f.write_text("line1_modified_in_main\nline2\nline3\nline4\n")
    session.checkpoint("main_change")

    # Merge feature into main
    res = session.merge_branch("feature")
    assert res.status == "clean"
    assert not res.has_conflicts
    content = f.read_text()
    assert "line1_modified_in_main" in content
    assert "line4_modified_in_feature" in content


def test_merge_conflict_markers(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    f = tmp_path / "conflict.txt"
    f.write_text("base text\n")
    session.checkpoint("base")

    session.create_branch("feature")
    session.checkout("feature")
    f.write_text("feature conflicting text\n")
    session.checkpoint("feature_change")

    session.checkout("main")
    f.write_text("main conflicting text\n")
    session.checkpoint("main_change")

    # Merge without abort -> should insert conflict markers
    res = session.merge_branch("feature", abort_on_conflict=False)
    assert res.status == "conflict"
    assert res.has_conflicts
    assert "conflict.txt" in res.conflicting_files

    content = f.read_text()
    assert "<<<<<<< HEAD (main)" in content
    assert "main conflicting text" in content
    assert "=======" in content
    assert "feature conflicting text" in content
    assert ">>>>>>> feature" in content


def test_merge_abort_on_conflict(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    f = tmp_path / "conflict.txt"
    f.write_text("base text\n")
    session.checkpoint("base")

    session.create_branch("feature")
    session.checkout("feature")
    f.write_text("feature conflicting text\n")
    session.checkpoint("feature_change")

    session.checkout("main")
    f.write_text("main conflicting text\n")
    session.checkpoint("main_change")

    with pytest.raises(MergeConflictError):
        session.merge_branch("feature", abort_on_conflict=True)

    # Verify workspace reverted back to main state
    assert f.read_text() == "main conflicting text\n"


def test_merge_already_up_to_date(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    f = tmp_path / "file.py"
    f.write_text("content\n")
    session.checkpoint("base")

    session.create_branch("feature")
    res = session.merge_branch("feature")
    assert res.status == "up-to-date"


def test_merge_refuses_journal_paths_outside_workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    session = RollbackSession(root_dir=str(root))
    (root / "base.txt").write_text("base\n")
    session.checkpoint("base")

    session.create_branch("feature")
    session.checkout("feature")
    (root / "feature.txt").write_text("feature\n")
    feature_cp = session.checkpoint("feature work")

    session.checkout("main")
    (root / "main.txt").write_text("main\n")
    session.checkpoint("main work")

    # A forged journal (for example from an imported bundle) points a file
    # entry outside the workspace.
    cp_file = session.checkpoints_dir / f"{feature_cp.id}.json"
    data = json.loads(cp_file.read_text())
    entry = dict(data["files"]["feature.txt"])
    entry["path"] = "../escaped.txt"
    data["files"]["../escaped.txt"] = entry
    cp_file.write_text(json.dumps(data))

    with pytest.raises(SecurityViolationError):
        session.merge_branch("feature")
    assert not (tmp_path / "escaped.txt").exists()


def _diverge(tmp_path: Path, name: str, base: bytes, feat: bytes, main: bytes) -> RollbackSession:
    session = RollbackSession(root_dir=str(tmp_path))
    f = tmp_path / name
    f.write_bytes(base)
    session.checkpoint("base")
    session.create_branch("feat")
    session.checkout("feat")
    f.write_bytes(feat)
    session.checkpoint("feat change")
    session.checkout("main")
    f.write_bytes(main)
    session.checkpoint("main change")
    return session


def test_merge_keeps_crlf_line_endings(tmp_path: Path):
    base = b"".join(b"line%d\r\n" % i for i in range(10))
    session = _diverge(
        tmp_path, "win.txt", base,
        base.replace(b"line1\r\n", b"LINE1\r\n"),
        base.replace(b"line8\r\n", b"LINE8\r\n"),
    )
    res = session.merge_branch("feat")
    assert res.status == "clean"
    assert (tmp_path / "win.txt").read_bytes() == (
        base.replace(b"line1\r\n", b"LINE1\r\n").replace(b"line8\r\n", b"LINE8\r\n")
    )


def test_merge_keeps_bytes_that_are_not_utf8(tmp_path: Path):
    base = b"".join(b"caf\xe9 %d\n" % i for i in range(10))
    session = _diverge(
        tmp_path, "latin1.txt", base,
        base.replace(b"caf\xe9 1", b"CAF\xc9 1"),
        base.replace(b"caf\xe9 8", b"CAF\xc9 8"),
    )
    res = session.merge_branch("feat")
    assert res.status == "clean"
    assert (tmp_path / "latin1.txt").read_bytes() == (
        base.replace(b"caf\xe9 1", b"CAF\xc9 1").replace(b"caf\xe9 8", b"CAF\xc9 8")
    )


def test_merge_reports_binary_files_changed_on_both_sides_as_conflicts(tmp_path: Path):
    base = bytes(range(256)) * 4
    main = b"\x00main" + base[5:]
    session = _diverge(tmp_path, "blob.bin", base, base[:-5] + b"feat\x00", main)
    res = session.merge_branch("feat")
    assert res.status == "conflict"
    assert res.conflicting_files == ["blob.bin"]
    # The target branch's copy is left as it was, not a mangled text merge.
    assert (tmp_path / "blob.bin").read_bytes() == main
