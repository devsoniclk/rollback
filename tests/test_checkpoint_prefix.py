import os

import pytest

from rollback.core import RollbackSession


def _two_checkpoints(tmp_path):
    session = RollbackSession(root_dir=str(tmp_path))
    (tmp_path / "a.txt").write_text("one")
    first = session.checkpoint("one")
    (tmp_path / "a.txt").write_text("two")
    second = session.checkpoint("two")
    return session, first, second


def test_unique_prefix_resolves(tmp_path):
    session, first, second = _two_checkpoints(tmp_path)
    shared = os.path.commonprefix([first.id, second.id])
    n = len(shared) + 1
    assert session.resolve_checkpoint_id(first.id[:n]) == first.id
    assert session.resolve_checkpoint_id(second.id[:n]) == second.id


def test_ambiguous_prefix_is_refused(tmp_path):
    session, first, second = _two_checkpoints(tmp_path)
    shared = "cp_"
    assert first.id.startswith(shared) and second.id.startswith(shared)
    with pytest.raises(ValueError, match="ambiguous"):
        session.resolve_checkpoint_id(shared)
    # A revert by an ambiguous prefix must not touch the workspace.
    with pytest.raises(ValueError, match="ambiguous"):
        session.revert(shared)
    assert (tmp_path / "a.txt").read_text() == "two"


def test_empty_identifier_is_not_a_prefix(tmp_path):
    session = RollbackSession(root_dir=str(tmp_path))
    (tmp_path / "a.txt").write_text("one")
    session.checkpoint("one")
    with pytest.raises(ValueError, match="not found"):
        session.resolve_checkpoint_id("")
