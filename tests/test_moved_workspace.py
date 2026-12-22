import shutil
from pathlib import Path

from rollback.core import RollbackSession
from rollback.diff import compute_diff


def _move(old_root: Path, tmp_path: Path):
    """Moves a workspace and its journal elsewhere and reopens the session."""
    new_root = tmp_path / "after"
    shutil.move(str(old_root), str(new_root))
    return RollbackSession(root_dir=str(new_root)), new_root


def test_diff_reads_recorded_content_after_workspace_moves(tmp_path: Path):
    old_root = tmp_path / "before"
    old_root.mkdir()
    session = RollbackSession(root_dir=str(old_root))
    (old_root / "app.py").write_text("value = 1\n")
    cp1 = session.checkpoint("v1")
    (old_root / "app.py").write_text("value = 2\n")
    cp2 = session.checkpoint("v2")

    session, _ = _move(old_root, tmp_path)
    patch = compute_diff(session, cp1.id, cp2.id).files[0].patch
    assert "-value = 1\n" in patch
    assert "+value = 2\n" in patch


def test_merge_applies_source_changes_after_workspace_moves(tmp_path: Path):
    old_root = tmp_path / "before"
    old_root.mkdir()
    session = RollbackSession(root_dir=str(old_root))
    (old_root / "app.py").write_text("value = 1\n")
    session.checkpoint("base")

    session.create_branch("feature")
    session.checkout("feature")
    (old_root / "feature.py").write_text("enabled = True\n")
    (old_root / "app.py").write_text("value = 1\nextra = 2\n")
    session.checkpoint("feature work")

    session.checkout("main")
    (old_root / "main.py").write_text("main = True\n")
    session.checkpoint("main work")

    session, root = _move(old_root, tmp_path)
    result = session.merge_branch("feature")
    assert result.status == "clean"
    assert (root / "feature.py").read_text() == "enabled = True\n"
    assert (root / "app.py").read_text() == "value = 1\nextra = 2\n"
