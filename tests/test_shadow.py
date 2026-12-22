import sys
import tempfile
from pathlib import Path
import pytest
from rollback.core import RollbackSession
from rollback.shadow import ShadowCloneManager, ShadowEvaluationResult, ShadowHypothesis


def test_shadow_clone_lifecycle() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        session = RollbackSession(tmpdir)
        # Create initial workspace file
        main_file = Path(tmpdir) / "calculator.py"
        main_file.write_text("def add(a, b): return a - b  # Buggy!\n")
        session.checkpoint("initial_buggy_state")

        manager = session.shadow_manager
        assert isinstance(manager, ShadowCloneManager)

        # 1. Create hypothesis
        hyp = manager.create_hypothesis("fix-subtraction", description="Fix inverted operator in add()")
        assert isinstance(hyp, ShadowHypothesis)
        assert hyp.hypothesis_id == "fix-subtraction"
        assert hyp.status == "active"
        shadow_dir = Path(hyp.shadow_path)
        assert shadow_dir.exists()
        assert (shadow_dir / "calculator.py").exists()

        # 2. Modify inside shadow clone
        (shadow_dir / "calculator.py").write_text("def add(a, b): return a + b  # Fixed!\n")
        (shadow_dir / "new_helper.py").write_text("# new helper module\n")
        # Main workspace remains unmutated
        assert "return a - b" in main_file.read_text()

        # 3. Evaluate hypothesis with passing command
        cmd = f'"{sys.executable}" -c "import calculator; assert calculator.add(2, 3) == 5"'
        eval_res = manager.evaluate_hypothesis("fix-subtraction", test_cmd=cmd, timeout_sec=10.0)
        assert isinstance(eval_res, ShadowEvaluationResult)
        assert eval_res.passed is True
        assert eval_res.score == 1.0
        assert eval_res.exit_code == 0
        assert any("calculator.py" in d for d in eval_res.delta_files)
        assert any("new_helper.py" in d for d in eval_res.delta_files)

        # 4. List hypotheses
        hyps = manager.list_hypotheses()
        assert len(hyps) == 1
        assert hyps[0].status == "evaluated"
        assert hyps[0].score == 1.0

        # 5. Promote hypothesis
        promo = manager.promote_hypothesis("fix-subtraction", create_checkpoint=True)
        assert promo["status"] == "promoted"
        assert promo["promoted_files_count"] >= 2
        assert "return a + b" in main_file.read_text()
        assert (Path(tmpdir) / "new_helper.py").exists()
        assert promo["checkpoint_id"] is not None

        # 6. Discard hypothesis
        hyp2 = manager.create_hypothesis("experimental", description="To discard")
        assert Path(hyp2.shadow_path).exists()
        discarded = manager.discard_hypothesis("experimental")
        assert discarded is True
        assert not Path(hyp2.shadow_path).exists()


def test_shadow_clone_error_cases_and_persistence() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        session = RollbackSession(tmpdir)
        (Path(tmpdir) / "app.py").write_text("x = 1\n")
        session.checkpoint("base")

        manager = session.shadow_manager

        # Non-existent hypothesis evaluate
        with pytest.raises(KeyError):
            manager.evaluate_hypothesis("ghost-hyp", test_cmd="exit 0")

        # Non-existent hypothesis promote
        with pytest.raises(KeyError):
            manager.promote_hypothesis("ghost-hyp")

        # Non-existent hypothesis discard returns False
        assert manager.discard_hypothesis("ghost-hyp") is False

        # Timeout handling
        manager.create_hypothesis("timeout-hyp")
        eval_res = manager.evaluate_hypothesis(
            "timeout-hyp",
            test_cmd=f'"{sys.executable}" -c "import time; time.sleep(5)"',
            timeout_sec=0.2,
        )
        assert eval_res.passed is False
        assert eval_res.exit_code == 124
        assert "timed out" in eval_res.stderr

        # Persistence across fresh manager reload
        new_manager = ShadowCloneManager(session)
        assert new_manager.get_hypothesis("timeout-hyp") is not None
        assert new_manager.get_hypothesis("timeout-hyp").status == "evaluated"


@pytest.mark.parametrize("bad_id", ["../..", "..", "../outside", "<absolute>", "a/b", ""])
def test_create_hypothesis_rejects_ids_that_leave_the_shadow_dir(tmp_path: Path, bad_id: str) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    keep = root / "important.py"
    keep.write_text("keep me\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.txt").write_text("not yours\n")
    session = RollbackSession(str(root))
    if bad_id == "<absolute>":
        bad_id = str(outside)

    with pytest.raises(ValueError, match="Invalid hypothesis id"):
        session.shadow_manager.create_hypothesis(bad_id)

    assert keep.read_text() == "keep me\n"
    assert (outside / "data.txt").exists()


def test_discard_never_removes_a_directory_outside_the_shadow_dir(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "data.txt").write_text("keep\n")
    session = RollbackSession(str(root))
    manager = session.shadow_manager
    hyp = manager.create_hypothesis("try-1")

    # Tampered metadata points the clone at an unrelated directory.
    hyp.shadow_path = str(victim)
    manager._save_metadata()

    with pytest.raises(ValueError):
        ShadowCloneManager(session).discard_hypothesis("try-1")
    assert (victim / "data.txt").exists()


def test_promote_applies_files_the_hypothesis_deleted(tmp_path: Path) -> None:
    session = RollbackSession(str(tmp_path))
    (tmp_path / "keep.py").write_text("keep = True\n")
    (tmp_path / "legacy.py").write_text("old = True\n")
    (tmp_path / "edited.py").write_text("v1\n")
    session.checkpoint("start")

    manager = session.shadow_manager
    hyp = manager.create_hypothesis("drop-legacy")
    shadow = Path(hyp.shadow_path)
    (shadow / "legacy.py").unlink()
    (shadow / "edited.py").unlink()

    # The main workspace changed edited.py after the clone was made.
    (tmp_path / "edited.py").write_text("v2 from main\n")

    res = manager.promote_hypothesis("drop-legacy")
    assert res["deleted_files"] == ["legacy.py"]
    assert not (tmp_path / "legacy.py").exists()
    assert (tmp_path / "keep.py").exists()
    assert (tmp_path / "edited.py").read_text() == "v2 from main\n"
