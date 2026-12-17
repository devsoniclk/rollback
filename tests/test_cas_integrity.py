import json
import zlib
from pathlib import Path

import pytest

from rollback.cas import CASCorruptionError, CASStore


def test_rejects_hashes_that_are_not_hex_digests(tmp_path: Path) -> None:
    cas = CASStore(tmp_path / "cas")
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"not a CAS object")
    for bad in ["../../secret.txt", "ab/../../x", "A" * 64, "a" * 63, "", "g" * 64]:
        with pytest.raises(ValueError):
            cas.get_bytes(bad)
        with pytest.raises(ValueError):
            cas.exists(bad)


def test_detects_tampered_and_garbled_objects(tmp_path: Path) -> None:
    cas = CASStore(tmp_path / "cas")
    good = cas.put_bytes(b"original content")
    other = cas.put_bytes(b"something else")
    garbled = cas.put_bytes(b"will be garbled")

    # Swap in another object's bytes: valid zlib, wrong content.
    cas._object_path(good).write_bytes(zlib.compress(b"tampered content"))
    cas._object_path(garbled).write_bytes(b"\x00not zlib")

    with pytest.raises(CASCorruptionError):
        cas.get_bytes(good)
    with pytest.raises(CASCorruptionError):
        cas.get_bytes(garbled)
    assert cas.get_bytes(other) == b"something else"
    assert cas.verify() == sorted([good, garbled])


def test_stats_measure_real_raw_size(tmp_path: Path) -> None:
    cas = CASStore(tmp_path / "cas")
    payload = b"x" * 50_000
    cas.put_bytes(payload)
    cas.put_bytes(b"short")
    stats = cas.get_stats()
    assert stats.total_objects == 2
    assert stats.raw_bytes == len(payload) + len(b"short")
    assert stats.stored_bytes < stats.raw_bytes
    assert stats.deduplication_ratio > 2


def test_temp_files_and_stray_names_are_not_objects(tmp_path: Path) -> None:
    cas = CASStore(tmp_path / "cas")
    h = cas.put_bytes(b"keep me")
    shard = cas._object_path(h).parent
    tmp_file = shard / ".tmp-inflight"
    tmp_file.write_bytes(b"partial")
    stray = shard / "README"
    stray.write_bytes(b"not an object")

    assert cas.get_stats().total_objects == 1
    assert cas.prune_unreferenced(set()) == 1
    assert tmp_file.exists() and stray.exists()
    assert not cas.exists(h)


def test_no_temp_files_left_after_put(tmp_path: Path) -> None:
    cas = CASStore(tmp_path / "cas")
    h = cas.put_bytes(b"data")
    assert [p.name for p in cas._object_path(h).parent.iterdir()] == [h[2:]]


def test_cli_verify(tmp_path: Path, monkeypatch, capsys) -> None:
    from rollback import cli
    from rollback.core import create_session

    session = create_session(str(tmp_path))
    cas = session.cas_store
    h = cas.put_bytes(b"content")

    monkeypatch.setattr("sys.argv", ["rollback", "cas", "--verify", "--json", "--root", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert json.loads(capsys.readouterr().out) == {"corrupt_objects": [], "ok": True}

    cas._object_path(h).write_bytes(zlib.compress(b"changed"))
    monkeypatch.setattr("sys.argv", ["rollback", "cas", "--verify", "--root", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert h in capsys.readouterr().out
