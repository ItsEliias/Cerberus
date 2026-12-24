"""Summarising a repository must not run programs its config names, and only
admins may point the summary at another repository on the host."""

import asyncio
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import routes.git_routes as git_routes

pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("git"), reason="needs git")


class _Auth:
    is_configured = True

    def is_admin(self, user):
        return user == "root"


def _request(user):
    return SimpleNamespace(
        headers={}, state=SimpleNamespace(current_user=user), client=None,
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=_Auth())),
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path = tmp_path / "repo"
    path.mkdir()

    def git(*args, **kwargs):
        done = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True, check=True, **kwargs)
        return done.stdout.strip()

    git("init", "-q")
    git("config", "user.name", "t")
    git("config", "user.email", "t@example.com")
    for n in range(3):
        (path / "f").write_text(str(n))
        git("add", ".")
        git("commit", "-qm", f"change {n}")
    return SimpleNamespace(path=path, git=git, marker=tmp_path / "ran")


def _program(repo):
    script = repo.path.parent / "program.sh"
    script.write_text(f"#!/bin/sh\ntouch '{repo.marker}'\nexit 1\n")
    script.chmod(0o755)
    return str(script)


def test_git_log_does_not_run_the_configured_signature_program(repo):
    commit = (
        f"tree {repo.git('rev-parse', 'HEAD^{tree}')}\nparent {repo.git('rev-parse', 'HEAD')}\n"
        "author t <t> 1 +0000\ncommitter t <t> 1 +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----\n\nsigned\n"
    )
    repo.git("update-ref", "HEAD", repo.git("hash-object", "-t", "commit", "-w", "--stdin", input=commit))
    repo.git("config", "gpg.program", _program(repo))
    repo.git("config", "log.showSignature", "true")
    code, out, _ = asyncio.run(git_routes._git(["log", "--oneline", "-n", "10"], cwd=str(repo.path)))
    assert code == 0 and "signed" in out and "change 0" in out
    assert not repo.marker.exists()


def test_git_diff_does_not_fetch_missing_objects(repo):
    tree = repo.git("rev-parse", "HEAD~2^{tree}")
    for key, value in {
        "extensions.partialClone": "origin", "remote.origin.promisor": "true",
        "remote.origin.url": str(repo.path), "remote.origin.uploadpack": _program(repo),
    }.items():
        repo.git("config", key, value)
    (repo.path / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    asyncio.run(git_routes._git(["diff", "--stat", "HEAD~2..HEAD"], cwd=str(repo.path)))
    assert not repo.marker.exists()


def test_only_admins_choose_the_repository(repo, monkeypatch):
    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    seen = []

    async def _summary(owner, text):
        seen.append(owner)
        return "summary"

    monkeypatch.setattr(git_routes, "_summarise_with_llm", _summary)
    monkeypatch.setattr(git_routes, "_save_summary_note", lambda *a: "note")
    endpoint = git_routes.setup_git_routes().routes[0].endpoint
    body = git_routes.GitSummariseBody(repo_path=str(repo.path))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(endpoint(_request("mallory"), body))
    assert exc.value.status_code == 403
    assert asyncio.run(endpoint(_request("root"), body))["summary"] == "summary"

    monkeypatch.setattr("src.constants.BASE_DIR", str(repo.path))
    assert asyncio.run(endpoint(_request("mallory"), git_routes.GitSummariseBody()))["note_id"] == "note"
    assert seen == ["root", "mallory"]
