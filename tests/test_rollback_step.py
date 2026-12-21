import shutil
import tempfile
from pathlib import Path

import pytest

from rollback.core import create_session


@pytest.fixture
def workspace():
    temp_dir = tempfile.mkdtemp(prefix="rb_test_ws_")
    yield Path(temp_dir)
    shutil.rmtree(temp_dir, ignore_errors=True)


def test_rollback_step_moves_branch_tip(workspace):
    f = workspace / "counter.txt"
    f.write_text("0")
    session = create_session(str(workspace))
    cp0 = session.checkpoint("step0")
    f.write_text("1")
    session.checkpoint("step1")

    session.rollback_step(1)
    assert session.branches["main"] == cp0.id
    # The journal on disk agrees after a reload.
    assert create_session(str(workspace)).branches["main"] == cp0.id

    f.write_text("2")
    cp_new = session.checkpoint("after rollback")
    assert cp_new.parent_id == cp0.id
