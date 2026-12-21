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


def test_interrupted_journal_write_keeps_previous_history(workspace, monkeypatch):
    import json

    f = workspace / "a.txt"
    f.write_text("1")
    session = create_session(str(workspace))
    cp1 = session.checkpoint("one")

    real_dump = json.dump

    def dump_then_crash(obj, fp, *args, **kwargs):
        if isinstance(obj, list):  # history.json
            fp.write("[")
            raise KeyboardInterrupt("simulated crash mid write")
        return real_dump(obj, fp, *args, **kwargs)

    f.write_text("2")
    monkeypatch.setattr(json, "dump", dump_then_crash)
    with pytest.raises(KeyboardInterrupt):
        session.checkpoint("two")
    monkeypatch.undo()

    reopened = create_session(str(workspace))
    assert reopened.history == [cp1.id]
    reopened.revert(cp1.id)
    assert f.read_text() == "1"
    assert not [p for p in reopened.journal_dir.iterdir() if p.name.endswith(".tmp")]
