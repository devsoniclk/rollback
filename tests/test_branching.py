import pytest
from pathlib import Path
from rollback.core import RollbackSession


def test_timeline_branching(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    # Base checkpoint
    f = tmp_path / "code.py"
    f.write_text("v1_main")
    cp_base = session.checkpoint("base")

    # Create experimental branch
    session.create_branch("experiment", from_checkpoint=cp_base.id)
    branches = session.list_branches()
    assert "experiment" in branches["branches"]
    assert branches["current"] == "main"

    # Switch to experiment
    session.checkout("experiment")
    assert session.current_branch == "experiment"

    # Mutate on experiment branch
    f.write_text("v2_experiment")
    session.checkpoint("experiment_feature")

    # Switch back to main
    session.checkout("main")
    assert session.current_branch == "main"
    assert f.read_text() == "v1_main"

    # Switch back to experiment
    session.checkout("experiment")
    assert session.current_branch == "experiment"
    assert f.read_text() == "v2_experiment"


def test_head_follows_checked_out_branch(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    f = tmp_path / "code.py"
    f.write_text("main")
    cp_main = session.checkpoint("main work")

    session.create_branch("feature")
    session.checkout("feature")
    f.write_text("feature")
    cp_feature = session.checkpoint("feature work")

    session.checkout("main")
    assert f.read_text() == "main"
    assert session.resolve_checkpoint_id("HEAD") == cp_main.id

    # Discarding uncommitted edits on main must go back to main, not feature.
    f.write_text("scratch")
    session.revert("HEAD")
    assert f.read_text() == "main"

    # Drift is measured against the checked out branch.
    assert session.scan_drift().is_dirty is False

    session.checkout("feature")
    assert session.resolve_checkpoint_id("HEAD") == cp_feature.id
