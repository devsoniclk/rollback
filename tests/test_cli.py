import shutil
import subprocess
import sys
import tempfile
import pytest
from pathlib import Path


@pytest.fixture
def workspace():
    temp_dir = tempfile.mkdtemp(prefix="rb_test_cli_")
    yield Path(temp_dir)
    shutil.rmtree(temp_dir, ignore_errors=True)


def test_cli_lifecycle(workspace):
    repo_root = Path(__file__).parent.parent
    f = workspace / "test.txt"
    f.write_text("v1\n")

    # 1. Init
    res = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "init", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res.returncode == 0
    assert "Initialized rollback journal" in res.stdout

    # 2. Snapshot with tag
    res = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "snapshot", "init_snap", "--tag", "stable_v1", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res.returncode == 0
    assert "Created checkpoint:" in res.stdout
    assert "stable_v1" in res.stdout

    # 3. Modify & Diff
    f.write_text("v2 rogue\n")
    res = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "diff", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res.returncode == 0
    assert "Diff:" in res.stdout
    assert "[MODIFIED] test.txt" in res.stdout

    # 4. Revert dry-run & Plan
    res = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "revert", "stable_v1", "--dry-run", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res.returncode == 0
    assert "Dry-run plan for stable_v1" in res.stdout
    assert "[WILL RESTORE]   test.txt" in res.stdout
    # Ensure dry run did not revert file yet
    assert f.read_text() == "v2 rogue\n"

    res_plan = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "plan", "stable_v1", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_plan.returncode == 0
    assert "Revert Plan to" in res_plan.stdout
    assert "[RESTORE]   test.txt" in res_plan.stdout

    # 5. Revert using tag
    res = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "revert", "stable_v1", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res.returncode == 0
    assert "[RESTORED] test.txt" in res.stdout
    assert f.read_text() == "v1\n"

    # 6. Branching CLI
    res_bcreate = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "branch", "create", "feature_x", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_bcreate.returncode == 0
    assert "Created branch 'feature_x'" in res_bcreate.stdout

    res_blist = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "branch", "list", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_blist.returncode == 0
    assert "feature_x" in res_blist.stdout

    # 7. Bundle Export & Import CLI
    bundle_file = workspace / "bundle.rbk.tar.gz"
    res_bexp = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "bundle", "export", str(bundle_file), "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_bexp.returncode == 0
    assert "Exported session bundle to" in res_bexp.stdout
    assert bundle_file.exists()

    ws_import = workspace / "imported_ws"
    res_bimp = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "bundle", "import", str(bundle_file), "--root", str(ws_import)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_bimp.returncode == 0
    assert "Imported session bundle into" in res_bimp.stdout

    # 8. Clean / GC
    res = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "clean", "--keep", "1", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res.returncode == 0
    assert "Cleaned journal:" in res.stdout

    # 9. Report / HTML Dossier CLI
    rep_html = workspace / "dossier.html"
    res_rep = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "report", "--html", str(rep_html), "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_rep.returncode == 0
    assert "Generated visual session dossier at" in res_rep.stdout
    assert rep_html.exists()

    # 10. Replay CLI
    res_rpl = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "replay", "HEAD", "--step", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_rpl.returncode == 0
    assert "Replayed" in res_rpl.stdout

    # 11. Patch CLI
    patch_out = workspace / "test.patch"
    res_patch = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "patch", "HEAD", "-o", str(patch_out), "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_patch.returncode == 0
    assert "Exported patch to" in res_patch.stdout

    # 12. Git Sync CLI
    res_git = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "git-sync", "status", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_git.returncode == 0
    assert "Git Bridge Status:" in res_git.stdout

    # 13. Drift CLI
    res_drift = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "drift", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_drift.returncode == 0
    assert "Workspace Sentinel Drift" in res_drift.stdout

    # 14. Integrity CLI
    res_integ = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "integrity", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_integ.returncode == 0
    assert "Integrity Audit" in res_integ.stdout

    # 15. Revert-File CLI
    f.write_text("v3 modified before selective revert\n")
    res_rev_file = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "revert-file", "stable_v1", "test.txt", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_rev_file.returncode == 0
    assert "Selective Revert successful" in res_rev_file.stdout
    assert f.read_text() == "v1\n"

    # 16. Heal CLI
    res_heal = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "heal", f'"{sys.executable}" -c "import sys; sys.exit(0)"', "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_heal.returncode == 0
    assert "Auto-Heal Check [PASSED]" in res_heal.stdout

    # 17. Lease CLI
    res_lease = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "lease", "acquire", "--agent", "cli-agent", "--paths", "test.txt", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_lease.returncode == 0
    assert "Acquired exclusive lease" in res_lease.stdout

    res_lease_list = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "lease", "list", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_lease_list.returncode == 0
    assert "Active Workspace Leases (1)" in res_lease_list.stdout

    # 18. Invariant CLI
    res_inv_add = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "invariant", "add", "--name", "cli_test_rule", "--pattern", f'"{sys.executable}" -c "exit(0)"', "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_inv_add.returncode == 0
    assert "Saved invariant rule" in res_inv_add.stdout

    res_inv_test = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "invariant", "test", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_inv_test.returncode == 0
    assert "Invariant Verification [PASSED]" in res_inv_test.stdout

    # 19. Shadow CLI
    res_sh_create = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "shadow", "create", "--id", "cli-hyp-1", "--desc", "CLI shadow test", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_sh_create.returncode == 0
    assert "Created shadow hypothesis" in res_sh_create.stdout

    res_sh_eval = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "shadow", "eval", "--id", "cli-hyp-1", "--cmd", f'"{sys.executable}" -c "exit(0)"', "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_sh_eval.returncode == 0
    assert "Shadow Hypothesis [PASSED]" in res_sh_eval.stdout

    # 20. Timeline CLI
    res_tl = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "timeline", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_tl.returncode == 0
    assert "Timeline DAG" in res_tl.stdout

    # 21. CAS CLI
    res_cas = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "cas", "--stats", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_cas.returncode == 0
    assert "Content-Addressed Storage (CAS) Deduplication" in res_cas.stdout

    # 22. Con-Guard CLI
    res_con_begin = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "con-guard", "begin", "--proposal", "cli-prop-1", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_con_begin.returncode == 0
    assert "Staged consensus proposal" in res_con_begin.stdout

    # 23. OCC CLI
    res_occ = subprocess.run(
        [sys.executable, "-m", "rollback.cli", "occ", "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert res_occ.returncode == 0
    assert "MVCC Concurrency Manager" in res_occ.stdout



def _run_cli(workspace, *args):
    repo_root = Path(__file__).parent.parent
    return subprocess.run(
        [sys.executable, "-m", "rollback.cli", *args, "--root", str(workspace)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(repo_root)},
    )


def test_cli_branch_create_reports_errors_without_traceback(workspace):
    res = _run_cli(workspace, "branch", "create", "feature")
    assert res.returncode == 1
    assert "Traceback" not in res.stderr
    assert "Error creating branch 'feature': No checkpoints exist" in res.stdout

    (workspace / "a.txt").write_text("one\n")
    assert _run_cli(workspace, "snapshot", "one").returncode == 0
    res = _run_cli(workspace, "branch", "create", "feature", "--from-cp", "missing")
    assert res.returncode == 1
    assert "Traceback" not in res.stderr
    assert "'missing' not found" in res.stdout


def test_cli_git_import_outside_repo_reports_error(workspace):
    if subprocess.run(["git", "-C", str(workspace), "rev-parse"], capture_output=True).returncode == 0:
        pytest.skip("temporary directory is inside a git work tree")
    res = _run_cli(workspace, "git-sync", "import")
    assert res.returncode == 1
    assert "Traceback" not in res.stderr
    assert "Git import failed:" in res.stdout
    assert "not a valid Git repository" in res.stdout


def test_cli_git_export_unknown_branch_fails(workspace):
    (workspace / "a.txt").write_text("one\n")
    assert _run_cli(workspace, "snapshot", "one").returncode == 0
    res = _run_cli(workspace, "git-sync", "export", "--branch", "typo")
    assert res.returncode == 1
    assert "Traceback" not in res.stderr
    assert "Git export failed: Branch 'typo' does not exist." in res.stdout
    assert not (workspace / ".git").exists()


def test_cli_apply_patch_reports_a_missing_patch_file(workspace):
    (workspace / "a.txt").write_text("one\n")
    res = _run_cli(workspace, "apply-patch", str(workspace / "typo.patch"))
    assert res.returncode == 1
    assert "Traceback" not in res.stderr
    assert "patch file '" in res.stdout and "typo.patch' not found" in res.stdout
    assert "No valid unified diff hunks" not in res.stdout
    assert (workspace / "a.txt").read_text() == "one\n"

    patch = workspace.parent / f"{workspace.name}-fix.patch"
    patch.write_text("--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-one\n+two\n")
    try:
        res = _run_cli(workspace, "apply-patch", str(patch))
    finally:
        patch.unlink()
    assert res.returncode == 0, res.stdout
    assert (workspace / "a.txt").read_text() == "two\n"
