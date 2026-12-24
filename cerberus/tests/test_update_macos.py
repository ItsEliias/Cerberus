"""update-macos.sh: it finds or installs Cerberus, keeps the owner's data and changes safe,
updates and starts it. Docker, Claude Code and Cerberus itself are stand-ins.

.github/workflows/mac.yml runs this with a Mac's own bash and tools.
"""

import os
import pty
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform == "win32":
    pytest.skip("a script for macOS", allow_module_level=True)

ROOT = Path(__file__).resolve().parent.parent
URL = "https://github.com/ItsEliias/Cerberus.git"
BRANCH = "feat/new"

_DOCKER = r'''#!/bin/bash
echo "docker $*" >> "$FAKES/log"
case "$1 $2" in
  "ps -a") if [ -n "$APP_FOLDER" ]; then case "$*" in *State*) echo "$APP_FOLDER|running";; *) echo "$APP_FOLDER";; esac; fi;;
  "compose exec") shift 5; exec claude "$@";;
esac
'''
_CLAUDE = r'''#!/bin/bash
echo "claude $*" >> "$FAKES/log"
case "$1 $2" in
  "--version ") echo "${CLAUDE_IS:-2.1.354} (Claude Code)";;
  "auth status") [ -f "$FAKES/signed-in" ] && echo '{"loggedIn": true, "authMethod": "claude.ai"}' || echo '{"loggedIn": false, "authMethod": "none"}';;
  "auth login") touch "$FAKES/signed-in";;
esac
'''


def _git(folder, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=folder, check=True, capture_output=True, text=True,
    ).stdout.strip()


class Mac:
    def __init__(self, tmp):
        self.home, self.fakes = tmp / "home", tmp / "fakes"
        self.home.mkdir()
        self.fakes.mkdir()
        self.env = {"HOME": str(self.home), "FAKES": str(self.fakes), "PATH": f"{self.fakes}:/usr/bin:/bin:/usr/sbin:/sbin",
                    "GIT_CONFIG_GLOBAL": str(tmp / "gitconfig"), "LANG": "en_US.UTF-8"}
        for name, body in {
            "docker": _DOCKER, "claude": _CLAUDE, "open": "#!/bin/sh\n", "brew": "#!/bin/sh\n", "curl": "#!/bin/sh\n", "pgrep": "#!/bin/sh\nexit 1\n",
            "mdfind": '#!/bin/sh\nfind "$HOME" -name start-macos.sh\n',
        }.items():
            self.fake(name, body)

        origin = tmp / "origin"
        (origin / "cerberus" / "docker" / "agent-sandbox").mkdir(parents=True)
        app = origin / "cerberus"
        for name in ("app.py", "docker-compose.yml"):
            (app / name).write_text("one\n")
        (app / ".gitignore").write_text("data/*\n!data/skills\n.env\nvenv/\n")
        (app / "start-macos.sh").write_text('#!/bin/sh\necho "STARTED from $PWD"\n')
        (app / "start-macos.sh").chmod(0o755)
        (app / "docker" / "agent-sandbox" / "Dockerfile").write_text("FROM browser:1\n")
        (app / "data" / "skills").mkdir(parents=True)
        (app / "data" / "skills" / "SKILL.md").write_text("shipped\n")
        _git(origin, "init", "-q", "-b", "cerberus")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", "one")
        (tmp / "gitconfig").write_text(f'[url "{origin}"]\n\tinsteadOf = {URL}\n')
        os.environ["GIT_CONFIG_GLOBAL"] = str(tmp / "gitconfig")
        self.origin = origin
        self.repo = self.clone("My Projects/Cerberus")
        _git(origin, "switch", "-qc", BRANCH)
        (app / "app.py").write_text("two\n")
        _git(origin, "commit", "-qam", "two")

    def fake(self, name, body):
        path = self.fakes / name
        path.write_text(body)
        path.chmod(0o755)

    def clone(self, where):
        folder = self.home / where
        folder.parent.mkdir(parents=True, exist_ok=True)
        _git(self.home, "clone", "-q", URL, str(folder))
        repo = folder / "cerberus"
        (repo / "data" / "app.db").write_text("my chats\n")
        (repo / ".env").write_text("APP_PORT=7001 # mine\n")
        (repo / "venv" / "bin").mkdir(parents=True)
        shutil.copy("/bin/sh", repo / "venv" / "bin" / "python3")
        return repo

    def run(self, answers="", **env):
        """Run it in a terminal, as the pasted command does."""
        ours, theirs = pty.openpty()
        os.write(ours, answers.encode())
        done = subprocess.run(
            ["/bin/bash", str(ROOT / "update-macos.sh"), BRANCH], cwd=self.home, env={**self.env, **env},
            stdin=theirs, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60,
        )
        os.close(ours)
        os.close(theirs)
        return done.returncode, done.stdout

    @property
    def log(self):
        path = self.fakes / "log"
        return path.read_text() if path.exists() else ""

    @property
    def backups(self):
        folder = self.home / "cerberus-backups"
        return sorted(folder.iterdir()) if folder.exists() else []


@pytest.fixture
def mac(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "")
    return Mac(tmp_path)


def test_it_backs_up_updates_and_starts(mac):
    code, out = mac.run()
    assert code == 0, out
    assert "STARTED from" in out and "My Projects/Cerberus/cerberus" in out
    assert (mac.repo / "app.py").read_text() == "two\n"
    assert _git(mac.repo, "branch", "--show-current") == BRANCH
    assert (mac.repo / "data" / "app.db").read_text() == "my chats\n"
    backup, = mac.backups
    assert (backup / "data" / "app.db").read_text() == "my chats\n"
    assert (backup / "env").exists() and backup.stat().st_mode & 0o077 == 0
    assert "docker build -t cerberus/agent-sandbox:1" in mac.log and "docker pull browser:1" in mac.log
    assert "claude auth login" in mac.log

    # Again, with nothing new: it still starts, and doesn't ask to sign in twice.
    code, out = mac.run()
    assert code == 0 and "signed in" in out, out
    assert len(mac.backups) == 2
    assert mac.log.count("claude auth login") == 1


def test_docker_install(mac):
    shutil.rmtree(mac.repo / "venv")
    for _ in range(2):
        code, out = mac.run(APP_FOLDER=str(mac.repo))
        assert code == 0, out
    assert "Runs in Docker" in out and "http://localhost:7001" in out
    assert "STARTED" not in out
    log = mac.log
    order = ["compose stop cerberus", "build -t cerberus/agent-sandbox", "opensandbox-server", "compose build", "claude auth login"]
    assert sorted(order, key=log.index) == order
    assert "orphans" not in log  # it would delete an old install's document search data
    assert (mac.repo / ".env").read_text().count("SANDBOX_PUBLISH_HOST=127.0.0.1") == 1


def test_your_changes_stop_it(mac):
    (mac.repo / "app.py").write_text("my edit\n")
    code, out = mac.run()
    assert code == 1 and "app.py" in out and "aren't committed" in out
    assert (mac.repo / "app.py").read_text() == "my edit\n"
    assert not mac.backups and "stop" not in mac.log


def test_edited_skills_are_kept(mac):
    skill = mac.repo / "data" / "skills" / "SKILL.md"
    skill.write_text("mine\n")
    code, out = mac.run()
    assert code == 0, out
    assert skill.read_text() == "mine\n"


def test_an_edited_skill_the_update_also_changes_stops_it(mac):
    (mac.origin / "cerberus" / "data" / "skills" / "SKILL.md").write_text("theirs\n")
    _git(mac.origin, "commit", "-qam", "three")
    skill = mac.repo / "data" / "skills" / "SKILL.md"
    skill.write_text("mine\n")
    code, out = mac.run()
    assert code == 1 and "couldn't switch" in out and "Your data is safe" in out
    assert skill.read_text() == "mine\n"


def test_your_own_commits_stop_it(mac):
    _git(mac.repo, "fetch", "-q", "origin")
    _git(mac.repo, "switch", "-q", BRANCH)
    _git(mac.repo, "commit", "-q", "--allow-empty", "-m", "mine")
    head = _git(mac.repo, "rev-parse", "HEAD")
    code, out = mac.run()
    assert code == 1 and "aren't on GitHub" in out
    assert _git(mac.repo, "rev-parse", "HEAD") == head


def test_a_backup_that_fails_stops_it(mac):
    mac.fake("cp", "#!/bin/sh\nexit 1\n")
    code, out = mac.run()
    assert code == 1 and "couldn't be copied" in out
    assert (mac.repo / "app.py").read_text() == "one\n"


def test_a_database_somewhere_else_stops_it(mac):
    (mac.repo / ".env").write_text("DATABASE_URL=sqlite:////elsewhere/app.db\n")
    code, out = mac.run()
    assert code == 1 and "outside the data folder" in out


def test_offline_stops_before_anything_changes(mac):
    mac.origin.rename(mac.origin.with_name("gone"))
    code, out = mac.run()
    assert code == 1 and "couldn't be downloaded" in out and not mac.backups


def test_it_asks_when_it_cannot_find_the_folder(mac):
    mac.fake("mdfind", "#!/bin/sh\n")
    dragged = str(mac.repo.parent).replace(" ", "\\ ")
    code, out = mac.run(f"{dragged} \n")
    assert code == 0 and "STARTED" in out, out


def test_it_installs_when_there_is_none(mac):
    shutil.rmtree(mac.home / "My Projects")
    code, out = mac.run("\n")
    assert code == 0 and "Cerberus/cerberus" in out and "STARTED" in out, out
    app = mac.home / "Cerberus" / "cerberus"
    assert _git(app, "branch", "--show-current") == BRANCH and (app / "app.py").read_text() == "two\n"
    assert not mac.backups                     # there was nothing to copy
    assert "opensandbox-server" in mac.log and "claude auth login" in mac.log

    # Pasted again, it's an update. It asks nothing, though it never got to start.
    code, out = mac.run()
    assert code == 0 and "couldn't find" not in out and len(mac.backups) == 1, out


def test_installing_never_replaces_a_folder(mac):
    shutil.rmtree(mac.home / "My Projects")
    (mac.home / "Cerberus").mkdir()
    (mac.home / "Cerberus" / "notes.txt").write_text("mine")
    code, out = mac.run("\n")
    assert code == 1 and "already there" in out
    assert (mac.home / "Cerberus" / "notes.txt").read_text() == "mine"


def test_missing_mac_tools_stop_it_before_anything_changes(mac):
    mac.fake("git", "#!/bin/sh\nexit 1\n")
    code, out = mac.run()
    assert code == 1 and "command line" in out
    (mac.fakes / "git").unlink()
    if shutil.which("brew", path="/usr/bin:/bin:/usr/sbin:/sbin"):
        return
    (mac.fakes / "brew").unlink()
    code, out = mac.run()
    assert code == 1 and "brew.sh" in out and not mac.backups


def test_it_asks_which_copy(mac):
    other = mac.clone("other")
    code, out = mac.run("9\n")
    assert code == 1 and "one of the numbers" in out
    listed = [line for line in out.splitlines() if line.strip().startswith(("1)", "2)"))]
    number = next(line.strip()[0] for line in listed if "other" in line)
    code, out = mac.run(f"{number}\n")
    assert code == 0, out
    assert (other / "app.py").read_text() == "two\n" and (mac.repo / "app.py").read_text() == "one\n"


def test_an_old_claude_that_cannot_update_stops_it(mac):
    code, out = mac.run(CLAUDE_IS="2.1.99")
    assert code == 1 and "claude update" in mac.log and "needs to be version" in out


def test_without_docker_the_rest_still_updates(mac):
    if shutil.which("docker", path="/usr/bin:/bin:/usr/sbin:/sbin"):
        pytest.skip("Docker is on the system path here")
    (mac.fakes / "docker").unlink()
    code, out = mac.run()
    assert code == 0 and "leave out the Claude sandbox" in out and "STARTED" in out, out


def test_the_claude_version_matches_what_agent_mode_needs():
    from src.claude_agent import MIN_CLAUDE_VERSION
    wanted = ".".join(map(str, MIN_CLAUDE_VERSION))
    assert f'CLAUDE_VERSION="{wanted}"' in (ROOT / "update-macos.sh").read_text()
