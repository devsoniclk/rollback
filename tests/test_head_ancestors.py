import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from rollback.core import create_session


@pytest.fixture
def workspace():
    temp_dir = tempfile.mkdtemp(prefix="rb_test_ws_")
    yield Path(temp_dir)
    shutil.rmtree(temp_dir, ignore_errors=True)


def test_resolve_head_ancestors(workspace):
    f = workspace / "f.txt"
    session = create_session(str(workspace))
    f.write_text("1")
    cp1 = session.checkpoint("one")
    f.write_text("2")
    cp2 = session.checkpoint("two")
    f.write_text("3")
    cp3 = session.checkpoint("three")

    assert session.resolve_checkpoint_id("HEAD~0") == cp3.id
    assert session.resolve_checkpoint_id("HEAD~") == cp2.id
    assert session.resolve_checkpoint_id("HEAD~1") == cp2.id
    assert session.resolve_checkpoint_id("head~2") == cp1.id
    with pytest.raises(ValueError):
        session.resolve_checkpoint_id("HEAD~3")

    session.revert("HEAD~2")
    assert f.read_text() == "1"


def test_cli_patch_between_head_and_its_parent(workspace):
    repo_root = Path(__file__).parent.parent

    def run(*args):
        return subprocess.run(
            [sys.executable, "-m", "rollback.cli", *args, "--root", str(workspace)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(repo_root)},
        )

    f = workspace / "f.txt"
    f.write_text("old\n")
    assert run("snapshot", "one").returncode == 0
    f.write_text("new\n")
    assert run("snapshot", "two").returncode == 0

    out = workspace.parent / f"{workspace.name}.patch"
    try:
        res = run("patch", "HEAD~1", "HEAD", "-o", str(out))
        assert res.returncode == 0, res.stdout + res.stderr
        text = out.read_text()
        assert "-old" in text and "+new" in text
    finally:
        out.unlink(missing_ok=True)
