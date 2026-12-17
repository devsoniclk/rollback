import json
import multiprocessing
import tempfile
from pathlib import Path

import pytest

from rollback.core import RollbackSession
from rollback.lease import LeaseConflictError, LeaseStoreError


def _manager(tmpdir):
    return RollbackSession(tmpdir).lease_manager


def test_directory_lease_covers_files_inside_it():
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        lm.acquire("agent-a", ["src"], mode="exclusive")
        with pytest.raises(LeaseConflictError) as exc:
            lm.acquire("agent-b", ["src/core.py"], mode="exclusive")
        assert exc.value.conflicting_leases[0]["overlapping_paths"] == ["src/core.py"]


def test_file_lease_blocks_lease_on_its_directory():
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        lm.acquire("agent-a", ["src/core.py"], mode="exclusive")
        with pytest.raises(LeaseConflictError):
            lm.acquire("agent-b", ["src"], mode="shared")


def test_sibling_with_shared_prefix_does_not_conflict():
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        lm.acquire("agent-a", ["src"], mode="exclusive")
        lease = lm.acquire("agent-b", ["src2/core.py", "srcfile.py"], mode="exclusive")
        assert lease.agent_id == "agent-b"


def test_equivalent_spellings_of_a_path_conflict():
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        lm.acquire("agent-a", ["src/core.py"], mode="exclusive")
        for spelling in ["./src/core.py", "src/../src/core.py", "src//core.py", str(Path(tmpdir) / "src" / "core.py")]:
            with pytest.raises(LeaseConflictError):
                lm.acquire("agent-b", [spelling], mode="exclusive")


def test_whole_workspace_lease_conflicts_with_everything():
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        lm.acquire("agent-a", ["."], mode="exclusive")
        with pytest.raises(LeaseConflictError):
            lm.acquire("agent-b", ["anything/at/all.py"], mode="shared")


def test_paths_outside_workspace_are_rejected():
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        with pytest.raises(ValueError):
            lm.acquire("agent-a", ["../elsewhere.py"])
        with pytest.raises(ValueError):
            lm.acquire("agent-a", [str(Path(tmpdir).parent / "elsewhere.py")])


@pytest.mark.parametrize("ttl", [-1, float("inf"), float("nan"), "soon", True])
def test_bad_ttl_is_rejected(ttl):
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        with pytest.raises(ValueError):
            lm.acquire("agent-a", ["a.py"], ttl_seconds=ttl)


def test_bad_renewal_and_empty_requests_are_rejected():
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        lease = lm.acquire("agent-a", ["a.py"], ttl_seconds=30)
        with pytest.raises(ValueError):
            lm.renew(lease.token, additional_seconds=float("inf"))
        with pytest.raises(ValueError):
            lm.acquire("", ["a.py"])
        with pytest.raises(ValueError):
            lm.acquire("agent-a", [])


def test_corrupt_store_fails_closed():
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        lm.acquire("agent-a", ["a.py"])
        lm.leases_file.write_text("{not json", encoding="utf-8")
        with pytest.raises(LeaseStoreError):
            lm.acquire("agent-b", ["a.py"])
        # The damaged store is left for a person to inspect, not overwritten.
        assert lm.leases_file.read_text(encoding="utf-8") == "{not json"


def test_store_is_replaced_atomically():
    with tempfile.TemporaryDirectory() as tmpdir:
        lm = _manager(tmpdir)
        lm.acquire("agent-a", ["a.py"])
        lm.acquire("agent-b", ["b.py"])
        data = json.loads(lm.leases_file.read_text(encoding="utf-8"))
        assert {item["agent_id"] for item in data} == {"agent-a", "agent-b"}
        leftovers = [p.name for p in lm.leases_file.parent.iterdir() if p.name.startswith(".leases-")]
        assert leftovers == []


def _try_acquire(args):
    workspace, agent = args
    from rollback.core import RollbackSession
    from rollback.lease import LeaseConflictError

    try:
        RollbackSession(workspace).lease_manager.acquire(agent, ["shared/target.py"], mode="exclusive", ttl_seconds=60)
        return True
    except LeaseConflictError:
        return False


def test_concurrent_processes_get_one_exclusive_lease():
    with tempfile.TemporaryDirectory() as tmpdir:
        RollbackSession(tmpdir)
        ctx = multiprocessing.get_context("spawn")
        with ctx.Pool(8) as pool:
            results = pool.map(_try_acquire, [(tmpdir, f"agent-{i}") for i in range(16)])
        assert sum(results) == 1
        active = RollbackSession(tmpdir).lease_manager.list_active()
        assert len(active) == 1
