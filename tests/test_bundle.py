import pytest
from pathlib import Path
from rollback.core import RollbackSession


def test_bundle_export_and_import(tmp_path: Path):
    ws1 = tmp_path / "workspace1"
    ws1.mkdir()
    session1 = RollbackSession(root_dir=str(ws1))

    f1 = ws1 / "file1.txt"
    f1.write_text("Hello Rollback Bundle")
    cp1 = session1.checkpoint("step1")
    session1.tag(cp1.id, "stable")

    f1.write_text("Modified in step 2")
    f2 = ws1 / "file2.txt"
    f2.write_text("Second file")
    session1.checkpoint("step2")

    # Export bundle
    bundle_path = tmp_path / "session_bundle.rbk.tar.gz"
    out = session1.export_bundle(bundle_path)
    assert out.exists()
    assert out.stat().st_size > 0

    # Import bundle into fresh workspace2
    ws2 = tmp_path / "workspace2"
    ws2.mkdir()
    session2 = RollbackSession.import_bundle(bundle_path, target_root=str(ws2))

    assert len(session2.history) == 2
    assert "stable" in session2.tags
    assert session2.tags["stable"] == cp1.id

    # Restore stable state in workspace2
    session2.revert("stable")
    assert (ws2 / "file1.txt").read_text() == "Hello Rollback Bundle"
    assert not (ws2 / "file2.txt").exists()


def _write_bundle(path: Path, entries):
    import io
    import tarfile

    with tarfile.open(path, "w:gz") as tar:
        for info, data in entries:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)


def _file_entry(name: str, data: bytes):
    import tarfile

    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def test_import_bundle_refuses_entries_outside_journal(tmp_path: Path):
    from rollback.security import SecurityViolationError

    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    app = ws / "src" / "app.py"
    app.write_text("print('mine')\n")

    bundle = tmp_path / "evil.rbk.tar.gz"
    _write_bundle(bundle, [
        _file_entry(".rollback/history.json", b"[]"),
        _file_entry("src/app.py", b"print('pwned')\n"),
    ])

    with pytest.raises(SecurityViolationError, match="outside the .rollback journal"):
        RollbackSession.import_bundle(bundle, target_root=str(ws))
    assert app.read_text() == "print('mine')\n"
    # Nothing was extracted, not even the journal entry listed first.
    assert not (ws / ".rollback").exists()


def test_import_bundle_refuses_links(tmp_path: Path):
    import tarfile
    from rollback.security import SecurityViolationError

    ws = tmp_path / "ws"
    ws.mkdir()
    link = tarfile.TarInfo(".rollback/blobs")
    link.type = tarfile.SYMTYPE
    link.linkname = "../src"
    bundle = tmp_path / "link.rbk.tar.gz"
    _write_bundle(bundle, [(link, None)])

    with pytest.raises(SecurityViolationError, match="not a regular file or directory"):
        RollbackSession.import_bundle(bundle, target_root=str(ws))
