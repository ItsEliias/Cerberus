"""Credential files are written atomically and readable by their owner only."""
import json
import os
import stat

import pytest

from core import atomic_io

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@posix_only
def test_secret_files_are_owner_only_and_modes_are_kept(tmp_path):
    path = tmp_path / "s.json"
    old = os.umask(0)
    try:
        atomic_io.atomic_write_json(str(path), {"a": 1}, mode=0o600)
        assert _mode(path) == 0o600
        atomic_io.atomic_write_json(str(path), {"a": 2})
        assert _mode(path) == 0o600  # not loosened by a caller that doesn't care
    finally:
        os.umask(old)


@posix_only
def test_temp_file_name_cannot_be_planted(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    path = tmp_path / "s.json"
    os.symlink(victim, f"{path}.tmp.{os.getpid()}")
    atomic_io.atomic_write_text(str(path), "secret")
    assert victim.read_text() == "untouched" and path.read_text() == "secret"


def test_interrupted_write_keeps_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "s.json"
    path.write_text('{"a": 1}')
    monkeypatch.setattr(atomic_io.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        atomic_io.atomic_write_json(str(path), {"a": 2})
    assert json.loads(path.read_text()) == {"a": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["s.json"]


@pytest.mark.parametrize("value", [None, b"bytes", 5])
def test_text_writer_rejects_non_strings(tmp_path, value):
    path = tmp_path / "t.md"
    path.write_text("keep")
    with pytest.raises(TypeError):
        atomic_io.atomic_write_text(str(path), value)
    assert path.read_text() == "keep"


def test_damaged_settings_are_kept_when_settings_are_saved(tmp_path, monkeypatch):
    from src import settings
    path = tmp_path / "settings.json"
    path.write_text('{"brave_api_key": "BSA-secret", "carddav_pass')
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(path))
    settings._invalidate_caches()
    try:
        settings.save_settings({"theme": "dark"})
    finally:
        settings._invalidate_caches()
    assert json.loads(path.read_text()) == {"theme": "dark"}
    kept = [p for p in tmp_path.iterdir() if ".damaged-" in p.name]
    assert len(kept) == 1 and "BSA-secret" in kept[0].read_text()
