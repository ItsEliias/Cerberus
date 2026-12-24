"""sessions.headers and mcp_servers.env hold API keys: encrypted at rest,
upgraded in place from older databases, and safe with a lost or wrong key."""
import json
import os
import sqlite3
import subprocess
import sys

import pytest
from cryptography.fernet import Fernet

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUTH = {"Authorization": "Bearer sk-session-secret", "X-Org": "o1"}
ROWS = {
    "plain": json.dumps(AUTH),
    "double": json.dumps(json.dumps(AUTH)),
    "empty": "{}",
    "null": None,
    "broken": '{"Authorization": "Bearer sk-bro',
    "list": '["odd"]',
}


class Install:
    """A data folder driven through real process starts."""

    def __init__(self, path):
        self.path = path
        self.db = str(path / "app.db")

    def start(self, code="", **env):
        result = subprocess.run(
            [sys.executable, "-W", "ignore", "-c",
             "import json, logging; logging.basicConfig()\n"
             "from core.database import SessionLocal, Session, McpServer, ModelEndpoint, engine\n" + code],
            cwd=ROOT, capture_output=True, text=True, timeout=120,
            env={**os.environ, "CERBERUS_DATA_DIR": str(self.path), "DATABASE_URL": f"sqlite:///{self.db}", **env},
        )
        assert result.returncode == 0, result.stderr
        return result

    def read(self, sid):
        out = self.start(
            f"print('\\n@@' + json.dumps(SessionLocal().query(Session).filter(Session.id == {sid!r}).one().headers))"
        ).stdout
        return json.loads(out.rsplit("@@", 1)[1])

    def raw(self, sql="SELECT id, headers FROM sessions"):
        with sqlite3.connect(self.db) as conn:
            return dict(conn.execute(sql).fetchall())

    def insert(self, rows):
        with sqlite3.connect(self.db) as conn:
            for sid, headers in rows.items():
                conn.execute(
                    "INSERT INTO sessions (id, name, endpoint_url, model, headers, created_at, updated_at) "
                    "VALUES (?, ?, 'http://x/v1', 'm', ?, '2026-01-01', '2026-01-01')", (sid, sid, headers))
            conn.execute(
                "INSERT INTO mcp_servers (id, name, transport, env, created_at, updated_at) "
                "VALUES ('mcp', 'm', 'stdio', '{\"API_KEY\": \"mcp-secret\"}', '2026-01-01', '2026-01-01')")


@pytest.fixture
def upgraded(tmp_path):
    """A database written by an older version, then started once."""
    install = Install(tmp_path)
    install.start()
    install.insert(ROWS)
    install.start()
    return install


def test_upgrade_encrypts_every_readable_row_and_leaves_the_rest(upgraded):
    raw = upgraded.raw()
    for sid in ("plain", "double"):
        assert "sk-session-secret" not in raw[sid]
        assert upgraded.read(sid) == AUTH
    for sid in ("empty", "null", "broken", "list"):
        assert raw[sid] == ROWS[sid]
    env = upgraded.raw("SELECT id, env FROM mcp_servers")["mcp"]
    assert "mcp-secret" not in env
    out = upgraded.start("print(SessionLocal().query(McpServer).one().env)").stdout
    assert json.loads(out) == {"API_KEY": "mcp-secret"}
    # Not left behind in free pages either (what the broken row holds aside).
    blob = open(upgraded.db, "rb").read()
    assert b"sk-session-secret" not in blob and b"mcp-secret" not in blob


def test_second_start_changes_nothing(upgraded):
    before = upgraded.raw()
    upgraded.start()
    assert upgraded.raw() == before


def test_older_build_still_parses_an_upgraded_row(upgraded):
    """Going back a version must not crash: the row is a plain JSON object."""
    value = json.loads(upgraded.raw()["plain"])
    assert list(value) == ["__enc__"]


@pytest.mark.parametrize("key", ["missing", "wrong"])
def test_lost_key_starts_loudly_and_destroys_nothing(upgraded, key):
    key_file = upgraded.path / ".app_key"
    good = key_file.read_bytes()
    before = upgraded.raw()
    with sqlite3.connect(upgraded.db) as conn:  # plaintext that would normally be upgraded
        conn.execute("UPDATE sessions SET headers = ? WHERE id = 'empty'", (ROWS["plain"],))
    if key == "missing":
        key_file.unlink()
    else:
        key_file.write_bytes(Fernet.generate_key())

    result = upgraded.start("print([s.headers for s in SessionLocal().query(Session).filter(Session.id != 'broken')])")
    assert ".app_key" in result.stderr and "ERROR" in result.stderr
    assert "sk-session-secret" not in result.stderr
    after = upgraded.raw()
    assert {k: v for k, v in after.items() if k != "empty"} == {k: v for k, v in before.items() if k != "empty"}
    assert after["empty"] == ROWS["plain"]
    if key == "missing":
        assert not key_file.exists()

    key_file.write_bytes(good)
    upgraded.start()
    assert upgraded.read("plain") == AUTH
    assert upgraded.read("empty") == AUTH


def test_chats_can_still_be_created_while_the_key_is_missing(upgraded):
    (upgraded.path / ".app_key").unlink()
    upgraded.start(
        "db = SessionLocal()\n"
        "db.add(Session(id='new', name='n', endpoint_url='u', model='m', headers={'Authorization': 'Bearer zz'}))\n"
        "db.commit()\n"
    )
    assert upgraded.raw()["new"] == "{}"


def test_interrupted_migration_resumes(tmp_path):
    install = Install(tmp_path)
    install.start()
    install.insert({f"s{i:03d}": ROWS["plain"] for i in range(450)})
    # Killed after the second batch was committed.
    subprocess.run(
        [sys.executable, "-W", "ignore", "-c",
         "import os\n"
         "import src.secret_storage as ss\n"
         "real, n = ss.seal_dict, [0]\n"
         "def seal(d):\n"
         "    n[0] += 1\n"
         "    if n[0] > 420: os._exit(9)\n"
         "    return real(d)\n"
         "ss.seal_dict = seal\n"
         "import core.database\n"],
        cwd=ROOT, timeout=120,
        env={**os.environ, "CERBERUS_DATA_DIR": str(tmp_path), "DATABASE_URL": f"sqlite:///{install.db}"},
    )
    encrypted = sum("__enc__" in v for v in install.raw().values())
    assert encrypted == 400
    install.start()
    assert all("__enc__" in v for v in install.raw().values())
    assert install.read("s449") == AUTH


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_files_from_older_versions_are_locked_down(upgraded):
    names = ["app.db", "settings.json", "auth.json", "sessions.json", "api_keys.json"]
    (upgraded.path / "mcp_oauth" / "g").mkdir(parents=True)
    for name in names[1:] + ["mcp_oauth/g/token.json"]:
        (upgraded.path / name).write_text("{}")
        os.chmod(upgraded.path / name, 0o644)
    os.chmod(upgraded.db, 0o644)
    upgraded.start()
    for name in names + ["mcp_oauth/g/token.json"]:
        assert os.stat(upgraded.path / name).st_mode & 0o077 == 0, name


def test_bulk_update_is_encrypted_too(upgraded):
    upgraded.start(
        "db = SessionLocal()\n"
        "db.query(Session).filter(Session.id == 'empty').update({'headers': {'Authorization': 'Bearer sk-bulk'}})\n"
        "db.commit()\n"
    )
    assert "sk-bulk" not in upgraded.raw()["empty"]
    assert upgraded.read("empty") == {"Authorization": "Bearer sk-bulk"}
