"""The MCP server must keep every agent-supplied file path inside the workspace."""
from __future__ import annotations

from pathlib import Path

import pytest

from rollback.concurrency import MVCCManager
from rollback.mcp_server import RollbackMCPServer


@pytest.fixture
def server(tmp_path: Path) -> RollbackMCPServer:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("x = 1\n")
    srv = RollbackMCPServer(root_dir=str(ws))
    srv.execute_tool("rollback_snapshot", {"label": "start"})
    return srv


def test_report_is_written_inside_workspace(server, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # server cwd differs from the workspace
    server.execute_tool("rollback_report", {"output_file": "dossier.html"})
    assert (server.session.root / "dossier.html").is_file()
    assert not (tmp_path / "dossier.html").exists()


@pytest.mark.parametrize("bad", ["../outside.html", "/tmp/rollback-escape.html"])
def test_report_outside_workspace_is_refused(server, tmp_path, bad):
    with pytest.raises(ValueError):
        server.execute_tool("rollback_report", {"output_file": bad})
    assert not (tmp_path / "outside.html").exists()


def test_report_cannot_overwrite_protected_file(server):
    with pytest.raises(ValueError):
        server.execute_tool("rollback_report", {"output_file": ".env"})


def test_patch_export_outside_workspace_is_refused(server, tmp_path):
    (server.session.root / "app.py").write_text("x = 2\n")
    with pytest.raises(ValueError):
        server.execute_tool("rollback_patch", {"action": "export", "patch_file": "../leak.patch"})
    assert not (tmp_path / "leak.patch").exists()


def test_patch_apply_cannot_read_files_outside_workspace(server, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("diff --git a/app.py b/app.py\n")
    with pytest.raises(ValueError):
        server.execute_tool("rollback_patch", {"action": "apply", "patch_file": str(secret)})
    with pytest.raises(ValueError):
        server.execute_tool("rollback_patch", {"action": "apply", "patch_content": str(secret)})


def test_sandbox_write_outside_workspace_is_refused(server, tmp_path):
    with pytest.raises(ValueError):
        server.execute_tool(
            "rollback_speculative_sandbox",
            {"action": "commit", "writes": {"../escaped.txt": "pwned\n"}},
        )
    assert not (tmp_path / "escaped.txt").exists()


def test_sandbox_write_inside_workspace_still_works(server):
    server.execute_tool(
        "rollback_speculative_sandbox",
        {"action": "commit", "writes": {"pkg/new.py": "y = 2\n"}, "validate_first": True},
    )
    assert (server.session.root / "pkg" / "new.py").read_text() == "y = 2\n"


def test_occ_write_outside_workspace_is_refused(server, tmp_path):
    with pytest.raises(ValueError):
        server.execute_tool("rollback_occ_transaction", {"writes": {"../escaped.txt": "pwned\n"}})
    assert not (tmp_path / "escaped.txt").exists()


def test_mvcc_manager_rejects_escaping_paths(tmp_path):
    mgr = MVCCManager(str(tmp_path))
    tx = mgr.begin_transaction(agent_id="a")
    for bad in ("../x", "/etc/passwd", "a/../../x"):
        with pytest.raises(ValueError):
            mgr.stage_write(tx, bad, "data")
        with pytest.raises(ValueError):
            mgr.record_read(tx, bad)


def test_sandbox_rejects_escaping_paths(server):
    sandbox = server.session.speculative_sandbox()
    for bad in ("../x", "/etc/passwd", "a/../../x"):
        with pytest.raises(ValueError):
            sandbox.write_file(bad, "data")
