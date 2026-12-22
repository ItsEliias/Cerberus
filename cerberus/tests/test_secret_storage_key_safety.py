"""The app key: created once and atomically, never replaced while encrypted
values exist, and nothing the app can't decrypt is ever overwritten."""
import json
import os
import stat
import subprocess
import sys
import time

import pytest
from cryptography.fernet import Fernet

from src import integrations, secret_storage as ss, vault_store

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def store(tmp_path, monkeypatch):
    """secret_storage pointed at an empty data folder."""
    monkeypatch.delenv("CERBERUS_ACCEPT_LOST_APP_KEY", raising=False)
    monkeypatch.setattr(ss, "_KEY_PATH", tmp_path / ".app_key")
    monkeypatch.setattr(ss, "_fernet", None)
    monkeypatch.setattr(ss, "_key_mismatch", False)
    monkeypatch.setattr(ss, "_database_probe", None)
    monkeypatch.setattr(ss, "_STORE_FILES", tuple(
        str(tmp_path / n) for n in ("integrations.json", "settings.json", "vault.json")
    ))
    monkeypatch.setattr(integrations, "DATA_FILE", str(tmp_path / "integrations.json"))

    def restart(key=None):
        """Forget the cached key; optionally swap the file ("" removes it)."""
        if key is not None:
            (tmp_path / ".app_key").unlink(missing_ok=True)
            if key:
                (tmp_path / ".app_key").write_bytes(key)
        ss._fernet = None

    return tmp_path, restart


# ── key file ──

@posix_only
def test_new_key_is_owner_only_whatever_the_umask(store):
    data, _ = store
    old = os.umask(0)
    try:
        ss.encrypt("x")
    finally:
        os.umask(old)
    assert _mode(data / ".app_key") == 0o600
    assert [p.name for p in data.iterdir()] == [".app_key"]  # no temp file left


@posix_only
def test_existing_loose_key_is_tightened(store):
    data, restart = store
    restart(Fernet.generate_key())
    os.chmod(data / ".app_key", 0o644)
    ss.encrypt("x")
    assert _mode(data / ".app_key") == 0o600


@pytest.mark.parametrize("hard_links", [True, False])
def test_processes_starting_together_agree_on_one_key(tmp_path, hard_links):
    script = (
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "import core.atomic_io\n"
        "from src import secret_storage as ss\n"
        "ss._KEY_PATH = Path(sys.argv[1]); ss._STORE_FILES = ()\n"
        "if sys.argv[2] == 'False':\n"
        "    def no_link(*a, **k): raise OSError(1, 'not supported')\n"
        "    os.link = no_link\n"
        "Path(f'{sys.argv[1]}.ready.{os.getpid()}').touch()\n"
        "while not os.path.exists(sys.argv[1] + '.go'): time.sleep(0.001)\n"
        "print(ss.encrypt('secret'))\n"
    )
    key = str(tmp_path / ".app_key")
    env = {**os.environ, "CERBERUS_DATA_DIR": str(tmp_path), "DATABASE_URL": "sqlite:///:memory:"}
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    procs = [
        subprocess.Popen([sys.executable, "-c", script, key, str(hard_links)], cwd=root, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(4)
    ]
    deadline = time.time() + 60
    while len(list(tmp_path.glob("*.ready.*"))) < 4 and time.time() < deadline:
        time.sleep(0.02)
    open(key + ".go", "w").close()
    results = [p.communicate(timeout=90) for p in procs]
    fernet = Fernet(open(key, "rb").read())
    for out, err in results:
        assert out.strip(), err
        assert fernet.decrypt(out.strip()[4:].encode()) == b"secret"


def test_reading_never_creates_a_key(store):
    data, _ = store
    foreign = "enc:" + Fernet(Fernet.generate_key()).encrypt(b"x").decode()
    assert ss.decrypt(foreign) == ""
    assert not (data / ".app_key").exists()


# ── lost, wrong or damaged key ──

def _lose_key(store, how):
    data, restart = store
    integrations.save_integrations([{"id": "a", "name": "A", "api_key": "real-key"}])
    good = (data / ".app_key").read_bytes()
    restart({"missing": b"", "wrong": Fernet.generate_key(), "damaged": b"gar"}[how])
    return data, restart, good


@pytest.mark.parametrize("how", ["missing", "damaged"])
def test_no_new_key_while_ciphertext_exists(store, how):
    data, restart, good = _lose_key(store, how)
    before = (data / "integrations.json").read_bytes()
    with pytest.raises(ss.SecretStorageError, match="backup"):
        ss.encrypt("new")
    with pytest.raises(ss.SecretStorageError):
        integrations.save_integrations([{"id": "b", "name": "B", "api_key": "k"}])
    assert (data / "integrations.json").read_bytes() == before
    restart(good)
    assert integrations.load_integrations()[0]["api_key"] == "real-key"


def test_ciphertext_in_the_database_counts_too(store, monkeypatch):
    token = "enc:" + Fernet(Fernet.generate_key()).encrypt(b"x").decode()
    monkeypatch.setattr(ss, "_database_probe", lambda: iter(['{"__enc__": "%s"}' % token]))
    with pytest.raises(ss.SecretStorageError):
        ss.encrypt("new")


def test_owner_can_accept_a_lost_key(store, monkeypatch):
    _lose_key(store, "missing")
    monkeypatch.setenv("CERBERUS_ACCEPT_LOST_APP_KEY", "1")
    assert ss.check_stored_secrets()
    assert ss.decrypt(ss.encrypt("new")) == "new"


def test_half_written_key_from_a_first_start_is_replaced(store):
    data, restart = store
    restart(b"gar")
    assert ss.decrypt(ss.encrypt("x")) == "x"


@pytest.mark.parametrize("how", ["missing", "wrong", "damaged"])
def test_startup_check_reports_the_key_and_holds_back_upgrades(store, how, caplog):
    _lose_key(store, how)
    assert not ss.check_stored_secrets()
    assert not ss.may_upgrade_plaintext()
    assert ".app_key" in caplog.text


def test_startup_check_passes_when_the_key_matches(store):
    _lose_key(store, "wrong")
    # Something saved since proves the current key is the one in use.
    integrations.save_integrations([{"id": "b", "name": "B", "api_key": "k"}])
    assert ss.check_stored_secrets()


def test_saving_integrations_with_the_wrong_key_keeps_unreadable_keys(store):
    data, restart, good = _lose_key(store, "wrong")
    items = integrations.load_integrations()
    assert items[0]["api_key"] == ""
    items[0]["name"] = "Renamed"
    integrations.save_integrations(items)
    restart(good)
    loaded = integrations.load_integrations()
    assert (loaded[0]["name"], loaded[0]["api_key"]) == ("Renamed", "real-key")


def test_loading_a_plaintext_neighbour_does_not_erase_unreadable_keys(store):
    data, restart, good = _lose_key(store, "wrong")
    raw = json.loads((data / "integrations.json").read_text())
    raw.append({"id": "p", "name": "P", "api_key": "plain"})
    (data / "integrations.json").write_text(json.dumps(raw))
    integrations.load_integrations()
    restart(good)
    assert integrations.load_integrations()[0]["api_key"] == "real-key"


def test_text_that_only_looks_encrypted_is_encrypted(store):
    stored = ss.encrypt("enc:my odd password")
    assert stored != "enc:my odd password"
    assert ss.decrypt(stored) == "enc:my odd password"
    assert ss.encrypt(stored) == stored


# ── vault.json ──

def test_vault_session_is_encrypted_and_upgraded(store):
    data, _ = store
    path = data / "vault.json"
    path.write_text(json.dumps({"email": "a@b.c", "session": "BWSESSION=="}))
    assert vault_store.load(str(path))["session"] == "BWSESSION=="
    assert "BWSESSION" not in path.read_text()
    assert vault_store.load(str(path)) == {"email": "a@b.c", "session": "BWSESSION=="}
    if os.name != "nt":
        assert _mode(path) == 0o600


def test_vault_session_survives_a_save_with_the_wrong_key(store):
    data, restart = store
    path = str(data / "vault.json")
    vault_store.save(path, {"session": "S"})
    good = (data / ".app_key").read_bytes()
    restart(Fernet.generate_key())
    cfg = vault_store.load(path)
    assert not cfg["session"]
    vault_store.save(path, {**cfg, "email": "new@b.c"})
    restart(good)
    assert vault_store.load(path) == {"session": "S", "email": "new@b.c"}
    cfg.pop("session")
    vault_store.save(path, cfg)  # locking the vault does remove it
    assert "session" not in vault_store.load(path)


def test_vault_routes_and_agent_tool_never_write_the_session_in_plaintext(store, monkeypatch):
    import asyncio
    from routes import vault_routes
    from src import tool_implementations as ti
    data, _ = store
    path = data / "vault.json"
    monkeypatch.setattr(vault_routes, "VAULT_FILE", path)
    monkeypatch.setattr(ti, "VAULT_FILE", str(path))
    vault_routes._save_config({"session": "ROUTE-SESSION"})
    assert "ROUTE-SESSION" not in path.read_text()

    async def fake_bw(args, session=None, input_text=None):
        return "TOOL-SESSION", "", 0
    monkeypatch.setattr(ti, "_run_bw", fake_bw)
    assert asyncio.run(ti.do_vault_unlock('{"master_password": "x"}'))["exit_code"] == 0
    assert "TOOL-SESSION" not in path.read_text()
    assert vault_routes._load_config()["session"] == "TOOL-SESSION"


# ── CardDAV password in settings.json ──

def test_carddav_password_is_encrypted_and_upgraded(store, monkeypatch):
    import asyncio
    from routes import contacts_routes as cr
    data, _ = store
    path = data / "settings.json"
    monkeypatch.setattr(cr, "SETTINGS_FILE", path)
    path.write_text(json.dumps({"carddav_password": "old-pass", "theme": "dark"}))
    assert cr._get_carddav_config()["password"] == "old-pass"
    assert "old-pass" not in path.read_text()
    assert json.loads(path.read_text())["theme"] == "dark"
    assert cr._get_carddav_config()["password"] == "old-pass"

    put = next(r.endpoint for r in cr.setup_contacts_routes().routes
               if r.path.endswith("/config") and "PUT" in r.methods)
    asyncio.run(put({"carddav_password": "new-pass"}, _admin="a"))
    assert "new-pass" not in path.read_text()
    asyncio.run(put({"carddav_username": "u", "carddav_password": "***"}, _admin="a"))
    assert cr._get_carddav_config()["password"] == "new-pass"


# ── backups from another install ──

def test_a_backup_from_another_install_does_not_block_saving_secrets(store):
    from routes.backup_routes import _merge_backup
    data, _ = store
    foreign = "enc:" + Fernet(Fernet.generate_key()).encrypt(b"their password").decode()
    backup = {"theme": "dark", "carddav_password": foreign,
              "caldav": [{"url": "https://dav.example", "password": foreign}]}
    current, unreadable = {}, set()
    _merge_backup(current, backup, unreadable)
    (data / "settings.json").write_text(json.dumps(current))
    assert current == {"theme": "dark", "caldav": [{"url": "https://dav.example", "password": ""}]}
    assert unreadable == {"carddav_password", "caldav"}
    assert ss.decrypt(ss.encrypt("mine")) == "mine"


def test_a_backup_from_this_install_keeps_its_secrets_and_never_loses_saved_ones(store):
    from routes.backup_routes import _merge_backup
    _, restart = store
    mine, newer = ss.encrypt("old"), ss.encrypt("new")
    current, unreadable = {"a": newer, "b": {"password": newer}}, set()
    _merge_backup(current, {"a": mine}, unreadable)
    assert current["a"] == mine and not unreadable
    restart("")  # the key file goes missing: what is saved must survive an import
    _merge_backup(current, {"a": mine, "b": {"password": mine}}, unreadable)
    assert current == {"a": mine, "b": {"password": newer}}
    assert unreadable == {"a", "b"}
