import os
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


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_checkpoint_does_not_copy_files_outside_root_through_symlinks(workspace, tmp_path):
    outside = tmp_path / "home_secret.txt"
    outside.write_text("ssh-private-key-material\n")
    link = workspace / "notes.txt"
    link.symlink_to(outside)
    (workspace / "main.py").write_text("print('hi')\n")

    session = create_session(str(workspace))
    cp = session.checkpoint("with link")

    assert "notes.txt" not in cp.files
    assert "main.py" in cp.files
    for blob in session.blobs_dir.rglob("*"):
        if blob.is_file():
            assert b"ssh-private-key-material" not in blob.read_bytes()

    # The outside file is not part of the workspace: editing it later must not
    # make revert replace the link with a stale copy.
    outside.write_text("rotated-key\n")
    (workspace / "main.py").write_text("print('changed')\n")
    session.revert(cp.id)
    assert link.is_symlink()
    assert link.read_text() == "rotated-key\n"
    assert (workspace / "main.py").read_text() == "print('hi')\n"
