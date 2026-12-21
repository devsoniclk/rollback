import shutil
import tempfile
from pathlib import Path

import pytest

from rollback.core import create_session
from rollback.middleware import transactional_step


@pytest.fixture
def workspace():
    temp_dir = tempfile.mkdtemp(prefix="rb_test_mw_")
    yield Path(temp_dir)
    shutil.rmtree(temp_dir, ignore_errors=True)


def test_scoped_step_rollback_keeps_files_outside_scope(workspace):
    (workspace / "a.py").write_text("a = 1\n")
    (workspace / "notes.txt").write_text("precious\n")
    session = create_session(str(workspace))

    with pytest.raises(RuntimeError):
        with transactional_step(session, target_files=["a.py"]):
            (workspace / "a.py").write_text("a = 2\n")
            raise RuntimeError("tool failed")

    assert (workspace / "a.py").read_text() == "a = 1\n"
    assert (workspace / "notes.txt").read_text() == "precious\n"


def test_partial_checkpoint_plan_and_selective_revert_leave_other_files(workspace):
    (workspace / "a.py").write_text("a = 1\n")
    (workspace / "b.py").write_text("b = 1\n")
    session = create_session(str(workspace))
    cp = session.checkpoint("scoped", target_files=["a.py"])
    assert session.get_checkpoint(cp.id).partial is True

    (workspace / "a.py").write_text("a = 2\n")
    plan = session.plan_revert(cp.id)
    assert plan.files_to_restore == ["a.py"]
    assert plan.files_to_delete == []

    from rollback.selective import SelectiveRevertError
    with pytest.raises(SelectiveRevertError):
        session.revert_file(cp.id, "b.py")
    assert (workspace / "b.py").read_text() == "b = 1\n"
