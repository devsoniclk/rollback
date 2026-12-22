import shutil
import tempfile
from pathlib import Path

import pytest

from rollback.core import RollbackSession
from rollback.diff import compute_diff
from rollback.selective import SelectiveRevertEngine


@pytest.fixture
def workspace():
    tmp_dir = tempfile.mkdtemp(prefix="rb_read_only_")
    yield Path(tmp_dir)
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _blob_files(session: RollbackSession):
    return sorted(p for p in session.blobs_dir.rglob("*") if p.is_file())


def test_plans_drift_and_diffs_do_not_store_blobs(workspace):
    session = RollbackSession(root_dir=str(workspace))
    (workspace / "app.py").write_text("print('v1')\n")
    cp = session.checkpoint("v1")

    (workspace / "app.py").write_text("print('edited, not checkpointed')\n")
    (workspace / "new.py").write_text("print('new')\n")
    before = _blob_files(session)

    assert session.plan_revert(cp.id).files_to_restore == ["app.py"]
    assert session.scan_drift().modified_files == ["app.py"]
    assert compute_diff(session, cp.id).total_files_changed == 2
    plan = SelectiveRevertEngine(session).plan_selective_revert(cp.id, ["app.py"])
    assert plan.files_to_restore == ["app.py"]

    assert _blob_files(session) == before

    # Checkpoints still store what they record.
    session.checkpoint("v2")
    assert len(_blob_files(session)) == len(before) + 2


def test_revert_does_not_store_the_state_it_discards(workspace):
    session = RollbackSession(root_dir=str(workspace))
    (workspace / "app.py").write_text("print('v1')\n")
    cp = session.checkpoint("v1")
    before = _blob_files(session)

    (workspace / "app.py").write_text("print('discarded')\n")
    assert session.revert(cp.id) == {"app.py": "restored"}

    assert _blob_files(session) == before
    assert (workspace / "app.py").read_text() == "print('v1')\n"
