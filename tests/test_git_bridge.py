import subprocess
import pytest
from pathlib import Path
from rollback.core import RollbackSession
from rollback.git_bridge import GitBridge


def test_git_bridge_status_non_git(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    bridge = GitBridge(session)
    status = bridge.get_status()
    assert not status.is_git_repo


def test_git_bridge_export_and_import(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    f = tmp_path / "app.py"
    f.write_text("print('version 1')\n")
    session.checkpoint("Initial commit")

    f.write_text("print('version 2')\n")
    session.checkpoint("Second commit")

    bridge = GitBridge(session)
    # Export checkpoints to git
    res = bridge.export_to_git(git_branch="main")
    assert res["status"] == "success"
    assert res["exported_commits"] >= 1

    status = bridge.get_status()
    assert status.is_git_repo
    assert status.git_head is not None

    # Test importing back into a clean rollback session
    session2 = RollbackSession(root_dir=str(tmp_path), journal_dir=str(tmp_path / ".rollback2"))
    bridge2 = GitBridge(session2)
    cids = bridge2.import_from_git(max_commits=5)
    assert len(cids) >= 1


def test_git_bridge_status_reports_checked_out_branch_tip(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    (tmp_path / "a.txt").write_text("one")
    cp1 = session.checkpoint("one")
    (tmp_path / "a.txt").write_text("two")
    session.checkpoint("two")
    session.create_branch("feature", from_checkpoint=cp1.id)
    session.checkout("feature")

    status = GitBridge(session).get_status()
    assert status.rollback_branch == "feature"
    assert status.rollback_head == cp1.id


def test_git_import_keeps_subjects_containing_pipes(tmp_path: Path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "a.txt").write_text("one\n")
    git("add", "a.txt")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "Support a|b syntax in the parser")

    session = RollbackSession(root_dir=str(tmp_path))
    cids = GitBridge(session).import_from_git(max_commits=1)
    assert len(cids) == 1
    assert session.get_checkpoint(cids[0]).label == "git: Support a|b syntax in the parser"


def test_git_export_rejects_unknown_branch(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    (tmp_path / "a.txt").write_text("one\n")
    session.checkpoint("one")

    with pytest.raises(ValueError, match="'typo' does not exist"):
        GitBridge(session).export_to_git(branch="typo")
    # Nothing was exported and no repository was created.
    assert not (tmp_path / ".git").exists()
