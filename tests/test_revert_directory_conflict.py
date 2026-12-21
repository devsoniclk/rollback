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


def test_revert_restores_file_replaced_by_new_directory(workspace):
    target = workspace / "settings"
    target.write_text("debug = false\n")
    session = create_session(str(workspace))
    cp = session.checkpoint("file")

    target.unlink()
    (target / "nested").mkdir(parents=True)
    (target / "base.py").write_text("x = 1\n")
    (target / "nested" / "dev.py").write_text("y = 2\n")

    plan = session.plan_revert(cp.id)
    assert "settings" in plan.files_to_resurrect

    actions = session.revert(cp.id)
    assert target.is_file()
    assert target.read_text() == "debug = false\n"
    assert actions["settings"] == "restored"
    assert actions["settings/base.py"] == "removed"


def test_revert_refuses_to_clear_directory_with_untracked_content(workspace):
    target = workspace / "settings"
    target.write_text("debug = false\n")
    session = create_session(str(workspace))
    cp = session.checkpoint("file")

    target.unlink()
    (target / "__pycache__").mkdir(parents=True)
    (target / "__pycache__" / "base.cpython.pyc").write_bytes(b"\x00")
    (target / "base.py").write_text("x = 1\n")

    with pytest.raises(RuntimeError, match="a directory now occupies that path"):
        session.revert(cp.id)
    # Nothing was touched.
    assert (target / "base.py").read_text() == "x = 1\n"
    assert (target / "__pycache__" / "base.cpython.pyc").exists()
