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


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_revert_restores_permission_only_change(workspace):
    script = workspace / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)

    session = create_session(str(workspace))
    cp = session.checkpoint("executable")

    script.chmod(0o644)  # content unchanged, executable bit dropped

    plan = session.plan_revert(cp.id)
    assert plan.files_to_restore == ["run.sh"]

    actions = session.revert(cp.id)
    assert actions == {"run.sh": "restored"}
    assert script.stat().st_mode & 0o777 == 0o755
    assert script.read_text() == "#!/bin/sh\necho hi\n"
