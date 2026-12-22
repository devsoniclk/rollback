from pathlib import Path
from rollback.core import RollbackSession
from rollback.patch import apply_patch, export_patch


def test_export_and_apply_patch_roundtrip(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    f1 = tmp_path / "hello.py"
    f1.write_text("print('hello world')\n")
    cp1 = session.checkpoint("initial")

    f1.write_text("print('hello AI agents')\nprint('welcome to rollback')\n")
    f2 = tmp_path / "new_file.txt"
    f2.write_text("extra content\n")
    cp2 = session.checkpoint("updated")

    patch_text = export_patch(session, cp1.id, cp2.id)
    assert "diff --git" in patch_text
    assert "hello AI agents" in patch_text

    # Revert to cp1
    session.revert(cp1.id)
    assert f1.read_text() == "print('hello world')\n"
    assert not f2.exists()

    # Dry-run apply
    dry_res = apply_patch(session, patch_text, dry_run=True)
    assert dry_res.status == "dry_run_success"
    assert "hello.py" in dry_res.files_affected
    # Verify disk was NOT modified in dry-run
    assert f1.read_text() == "print('hello world')\n"

    # Actual apply
    apply_res = apply_patch(session, patch_text, dry_run=False)
    assert apply_res.status == "applied"
    assert "hello.py" in apply_res.files_affected
    assert "hello AI agents" in f1.read_text()
    assert apply_res.pre_checkpoint is not None
    assert apply_res.post_checkpoint is not None


def test_export_patch_to_file(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))

    f = tmp_path / "code.py"
    f.write_text("a = 1\n")
    cp1 = session.checkpoint("v1")

    f.write_text("a = 2\n")
    cp2 = session.checkpoint("v2")

    out_patch = tmp_path / "patch.diff"
    res = export_patch(session, cp1.id, cp2.id, output_file=out_patch)
    assert out_patch.exists()
    assert out_patch.read_text() == res


def _new_file_patch(rel_path: str, body: str = "pwned") -> str:
    return (
        f"diff --git a/{rel_path} b/{rel_path}\n"
        "--- /dev/null\n"
        f"+++ b/{rel_path}\n"
        "@@ -0,0 +1 @@\n"
        f"+{body}\n"
    )


def test_apply_patch_rejects_parent_traversal(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    session = RollbackSession(root_dir=str(ws))

    res = apply_patch(session, _new_file_patch("../escaped.txt"))
    assert res.status == "failed"
    assert res.failed_hunks and res.failed_hunks[0]["file"] == "../escaped.txt"
    assert not (tmp_path / "escaped.txt").exists()
    assert session.history == []  # nothing applied, no checkpoints taken


def test_apply_patch_rejects_absolute_path(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    session = RollbackSession(root_dir=str(ws))
    target = tmp_path / "abs.txt"

    patch = f"--- /dev/null\n+++ {target}\n@@ -0,0 +1 @@\n+pwned\n"
    res = apply_patch(session, patch)
    assert res.status == "failed"
    assert not target.exists()


def test_apply_patch_rejects_symlink_escape(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (ws / "link").symlink_to(outside, target_is_directory=True)
    session = RollbackSession(root_dir=str(ws))

    res = apply_patch(session, _new_file_patch("link/evil.txt"))
    assert res.status == "failed"
    assert not (outside / "evil.txt").exists()


def test_apply_patch_honours_security_policy(tmp_path: Path):
    from rollback.security import SecurityPolicy

    session = RollbackSession(
        root_dir=str(tmp_path), security_policy=SecurityPolicy(allowed_root=tmp_path)
    )
    res = apply_patch(session, _new_file_patch(".env", "SECRET=overwritten"))
    assert res.status == "failed"
    assert not (tmp_path / ".env").exists()


def test_apply_patch_header_without_hunks_leaves_file_alone(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    blob = tmp_path / "image.bin"
    blob.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    (tmp_path / "a.txt").write_text("one\n")

    patch = (
        "diff --git a/image.bin b/image.bin\n"
        "Binary files a/image.bin and b/image.bin differ\n"
        "diff --git a/a.txt b/a.txt\n"
        "--- a/a.txt\n"
        "+++ b/a.txt\n"
        "@@ -1 +1 @@\n"
        "-one\n"
        "+two\n"
    )
    res = apply_patch(session, patch)
    assert res.status == "applied"
    assert res.files_affected == ["a.txt"]
    assert blob.read_bytes() == b"\x89PNG\r\n\x1a\n\xff\xfe"
    assert (tmp_path / "a.txt").read_text() == "two\n"


def test_exported_patch_is_accepted_by_git_apply(tmp_path: Path):
    import shutil
    import subprocess

    session = RollbackSession(root_dir=str(tmp_path))
    (tmp_path / "kept.txt").write_text("a\nb\n")
    (tmp_path / "gone.txt").write_text("old\n")
    cp1 = session.checkpoint("v1")

    (tmp_path / "kept.txt").write_text("a\nc\n")
    (tmp_path / "gone.txt").unlink()
    (tmp_path / "new.txt").write_text("fresh\n")
    cp2 = session.checkpoint("v2")

    patch_text = export_patch(session, cp1.id, cp2.id)
    # Each 'diff --git' header sits on its own line, and created or deleted
    # files carry the mode line git needs to recognise them.
    assert "diff --git a/kept.txt b/kept.txt\n--- a/kept.txt\n" in patch_text
    assert "diff --git a/gone.txt b/gone.txt\ndeleted file mode 100644\n" in patch_text
    assert "diff --git a/new.txt b/new.txt\nnew file mode 100644\n" in patch_text

    if shutil.which("git") is None:
        return
    session.revert(cp1.id)
    res = subprocess.run(
        ["git", "apply", "-"], input=patch_text, text=True, cwd=tmp_path, capture_output=True
    )
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "kept.txt").read_text() == "a\nc\n"
    assert (tmp_path / "new.txt").read_text() == "fresh\n"
    assert not (tmp_path / "gone.txt").exists()
    assert not (tmp_path / "dev").exists()


def test_patch_roundtrip_for_files_without_final_newline(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    f = tmp_path / "VERSION"
    f.write_text("1.0")
    other = tmp_path / "notes.txt"
    other.write_text("first\nlast")
    cp1 = session.checkpoint("v1")

    f.write_text("1.1")
    other.write_text("first\nlast\nadded\n")
    cp2 = session.checkpoint("v2")

    patch_text = export_patch(session, cp1.id, cp2.id)
    # The changed lines stay on separate lines, followed by the standard marker.
    assert "-1.0\n\\ No newline at end of file\n+1.1\n\\ No newline at end of file\n" in patch_text

    session.revert(cp1.id)
    res = apply_patch(session, patch_text)
    assert res.status == "applied", res.failed_hunks
    assert f.read_text() == "1.1"
    assert other.read_text() == "first\nlast\nadded\n"

    # Applying the reverse direction restores the missing final newline state.
    back = apply_patch(session, export_patch(session, cp2.id, cp1.id))
    assert back.status == "applied", back.failed_hunks
    assert f.read_text() == "1.0"
    assert other.read_text() == "first\nlast"


def test_apply_patch_tracks_line_shift_between_hunks(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    f = tmp_path / "big.txt"
    original = "".join(f"line {i}\n" for i in range(200))
    f.write_text(original)
    cp1 = session.checkpoint("v1")

    # The first hunk adds 40 lines, which moves the second change 40 lines down.
    inserted = "".join(f"new {i}\n" for i in range(40))
    changed = original.replace("line 5\n", "line 5\n" + inserted).replace("line 150\n", "LINE 150\n")
    f.write_text(changed)
    cp2 = session.checkpoint("v2")

    patch_text = export_patch(session, cp1.id, cp2.id)
    session.revert(cp1.id)
    res = apply_patch(session, patch_text)
    assert res.status == "applied", res.failed_hunks
    assert f.read_text() == changed


def test_apply_patch_inserts_zero_context_hunk_after_its_line(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    f = tmp_path / "list.txt"
    f.write_text("a\nb\nc\n")
    patch_text = (
        "--- a/list.txt\n"
        "+++ b/list.txt\n"
        "@@ -2,0 +3 @@\n"
        "+inserted\n"
    )
    res = apply_patch(session, patch_text)
    assert res.status == "applied", res.failed_hunks
    assert f.read_text() == "a\nb\ninserted\nc\n"


def test_apply_patch_deletes_files_the_patch_removes(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    (tmp_path / "keep.txt").write_text("a\nb\n")
    (tmp_path / "gone.txt").write_text("x\n")
    (tmp_path / "old.txt").write_text("y\n")
    patch_text = (
        "--- a/keep.txt\n"
        "+++ b/keep.txt\n"
        "@@ -1,2 +1,2 @@\n"
        " a\n"
        "-b\n"
        "+c\n"
        "--- a/gone.txt\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-x\n"
        "diff --git a/old.txt b/old.txt\n"
        "deleted file mode 100644\n"
        "--- a/old.txt\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-y\n"
    )
    res = apply_patch(session, patch_text)
    assert res.status == "applied", res.failed_hunks
    assert (tmp_path / "keep.txt").read_text() == "a\nc\n"
    assert not (tmp_path / "gone.txt").exists()
    assert not (tmp_path / "old.txt").exists()


def test_apply_patch_reads_removed_lines_that_look_like_headers(tmp_path: Path):
    session = RollbackSession(root_dir=str(tmp_path))
    sql = tmp_path / "schema.sql"
    sql.write_text("-- old note\nSELECT 1;\n")
    cp1 = session.checkpoint("v1")
    sql.write_text("SELECT 1;\n++ counter\n")
    cp2 = session.checkpoint("v2")

    patch_text = export_patch(session, cp1.id, cp2.id)
    assert "\n--- old note\n" in patch_text
    assert "\n+++ counter\n" in patch_text
    session.revert(cp1.id)
    res = apply_patch(session, patch_text)
    assert res.status == "applied", res.failed_hunks
    assert res.files_affected == ["schema.sql"]
    assert sql.read_text() == "SELECT 1;\n++ counter\n"
    assert not (tmp_path / "counter").exists()
