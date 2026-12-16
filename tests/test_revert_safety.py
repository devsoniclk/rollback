import json
import shutil
from pathlib import Path

import pytest

from rollback.core import RollbackSession
from rollback.security import SecurityViolationError


def _rewrite_checkpoint(session: RollbackSession, cid: str, mutate) -> None:
    cp_file = session.checkpoints_dir / f"{cid}.json"
    data = json.loads(cp_file.read_text())
    mutate(data)
    cp_file.write_text(json.dumps(data))


def test_revert_preflight_leaves_workspace_untouched_when_blob_missing(tmp_path: Path):
    (tmp_path / "a.txt").write_text("a1")
    (tmp_path / "b.txt").write_text("b1")
    session = RollbackSession(root_dir=str(tmp_path))
    cp = session.checkpoint("base")

    (tmp_path / "a.txt").write_text("a2")
    (tmp_path / "b.txt").write_text("b2")
    (tmp_path / "new.txt").write_text("unsaved agent work")

    digest = cp.files["b.txt"].sha256
    (session.blobs_dir / digest[:2] / digest).unlink()

    with pytest.raises(RuntimeError, match="backup blob missing for b.txt"):
        session.revert(cp.id)

    # Nothing was mutated: the new file was not deleted and a.txt was not restored.
    assert (tmp_path / "new.txt").read_text() == "unsaved agent work"
    assert (tmp_path / "a.txt").read_text() == "a2"
    assert (tmp_path / "b.txt").read_text() == "b2"


def test_revert_rejects_traversal_key_in_journal(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "f.txt").write_text("v1")
    session = RollbackSession(root_dir=str(ws))
    cp = session.checkpoint("base")

    def add_escape(data):
        state = dict(data["files"]["f.txt"], path="../escaped.txt")
        data["files"]["../escaped.txt"] = state

    _rewrite_checkpoint(session, cp.id, add_escape)
    (ws / "f.txt").write_text("v2")

    with pytest.raises(SecurityViolationError):
        session.revert(cp.id)
    assert not (tmp_path / "escaped.txt").exists()
    assert (ws / "f.txt").read_text() == "v2"


def test_revert_ignores_forged_backup_path(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    (ws / "f.txt").write_text("v1")
    session = RollbackSession(root_dir=str(ws))
    cp = session.checkpoint("base")

    def point_at_secret(data):
        data["files"]["f.txt"]["backup_path"] = str(secret)

    _rewrite_checkpoint(session, cp.id, point_at_secret)
    (ws / "f.txt").write_text("v2")

    session.revert(cp.id)
    assert (ws / "f.txt").read_text() == "v1"


def test_revert_refuses_to_write_through_symlinked_directory(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "x.txt").write_text("orig")
    outside = tmp_path / "outside"
    outside.mkdir()
    session = RollbackSession(root_dir=str(ws))
    cp = session.checkpoint("base")

    shutil.rmtree(ws / "sub")
    (ws / "sub").symlink_to(outside, target_is_directory=True)

    with pytest.raises(SecurityViolationError):
        session.revert(cp.id)
    assert not (outside / "x.txt").exists()


def test_imported_bundle_reverts_after_source_workspace_is_gone(tmp_path: Path):
    ws1 = tmp_path / "ws1"
    ws1.mkdir()
    (ws1 / "f.txt").write_text("v1")
    session1 = RollbackSession(root_dir=str(ws1))
    cp = session1.checkpoint("base")
    bundle = session1.export_bundle(tmp_path / "s.rbk.tar.gz")
    shutil.rmtree(ws1)

    ws2 = tmp_path / "ws2"
    session2 = RollbackSession.import_bundle(bundle, target_root=str(ws2))
    (ws2 / "f.txt").write_text("v2")

    session2.revert(cp.id)
    assert (ws2 / "f.txt").read_text() == "v1"
