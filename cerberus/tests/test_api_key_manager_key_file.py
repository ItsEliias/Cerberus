"""APIKeyManager: owner-only files, atomic saves, and no new key over old ciphertext."""
import json
import os
import stat

import pytest
from cryptography.fernet import Fernet

from src.api_key_manager import APIKeyManager
from src.secret_storage import SecretStorageError


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_key_and_store_are_owner_only(tmp_path):
    old = os.umask(0)
    try:
        APIKeyManager(str(tmp_path)).save("openai", "sk-x")
    finally:
        os.umask(old)
    for name in (".key", "api_keys.json"):
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_existing_loose_key_is_tightened(tmp_path):
    (tmp_path / ".key").write_bytes(Fernet.generate_key())
    os.chmod(tmp_path / ".key", 0o644)
    APIKeyManager(str(tmp_path)).get_or_create_key()
    assert stat.S_IMODE((tmp_path / ".key").stat().st_mode) == 0o600


def test_failed_save_keeps_the_stored_keys(tmp_path, monkeypatch):
    mgr = APIKeyManager(str(tmp_path))
    mgr.save("openai", "sk-old")
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        mgr.save("brave", "bk")
    assert mgr.load() == {"openai": "sk-old"}
    assert sorted(p.name for p in tmp_path.iterdir()) == [".key", "api_keys.json"]


def test_missing_key_file_is_not_replaced(tmp_path, caplog):
    mgr = APIKeyManager(str(tmp_path))
    mgr.save("openai", "sk-old")
    good = (tmp_path / ".key").read_bytes()
    before = (tmp_path / "api_keys.json").read_bytes()
    (tmp_path / ".key").unlink()
    assert mgr.load() == {}
    assert ".key" in caplog.text
    with pytest.raises(SecretStorageError, match="backup"):
        mgr.save("brave", "bk")
    assert not (tmp_path / ".key").exists()
    assert (tmp_path / "api_keys.json").read_bytes() == before
    (tmp_path / ".key").write_bytes(good)
    assert mgr.load() == {"openai": "sk-old"}


def test_wrong_key_does_not_lose_other_providers(tmp_path):
    mgr = APIKeyManager(str(tmp_path))
    mgr.save("openai", "sk-old")
    good = (tmp_path / ".key").read_bytes()
    (tmp_path / ".key").write_bytes(Fernet.generate_key())
    mgr.save("brave", "bk")
    assert mgr.load() == {"brave": "bk"}
    (tmp_path / ".key").write_bytes(good)
    assert mgr.load() == {"openai": "sk-old"}


def test_damaged_store_is_kept_aside(tmp_path):
    (tmp_path / "api_keys.json").write_text('{"openai": "gAAAA-cut-off')
    mgr = APIKeyManager(str(tmp_path))
    mgr.save("brave", "bk")
    assert mgr.load() == {"brave": "bk"}
    kept = [p for p in tmp_path.iterdir() if ".damaged-" in p.name]
    assert len(kept) == 1 and "gAAAA-cut-off" in kept[0].read_text()
    json.loads((tmp_path / "api_keys.json").read_text())
