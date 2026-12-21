import shutil
import tempfile
from pathlib import Path

import pytest

from rollback.core import RollbackSession, create_session


@pytest.fixture
def workspace():
    temp_dir = tempfile.mkdtemp(prefix="rb_test_ws_")
    yield Path(temp_dir)
    shutil.rmtree(temp_dir, ignore_errors=True)


def _assert_blobs_match_their_names(session):
    import hashlib

    for blob in session.blobs_dir.rglob("*"):
        if blob.is_file():
            assert hashlib.sha256(blob.read_bytes()).hexdigest() == blob.name


def test_file_edited_during_checkpoint_is_not_stored_under_stale_hash(workspace, monkeypatch):
    import hashlib

    target = workspace / "config.py"
    target.write_text("value = 'before'\n")
    session = create_session(str(workspace))

    original_hash = RollbackSession._hash_file
    edits = {"done": False}

    def hash_then_concurrent_edit(self, filepath):
        result = original_hash(self, filepath)
        if filepath.name == "config.py" and not edits["done"]:
            edits["done"] = True
            filepath.write_text("value = 'edited by another process'\n")
        return result

    monkeypatch.setattr(RollbackSession, "_hash_file", hash_then_concurrent_edit)
    cp = session.checkpoint("racy")
    monkeypatch.undo()

    _assert_blobs_match_their_names(session)
    recorded = session.get_checkpoint(cp.id).files["config.py"]

    target.write_text("value = 'later'\n")
    session.revert(cp.id)
    restored = target.read_bytes()
    assert hashlib.sha256(restored).hexdigest() == recorded.sha256
    assert restored == b"value = 'edited by another process'\n"
