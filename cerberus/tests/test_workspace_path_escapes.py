"""Workspace, project index and git routes stay inside the folders they serve."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import src.cerberus_mount_workspace as mount
import src.cerberus_project_index as index

DOCKER = {"workspace_mode": "docker_mount"}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "Projects" / "app").mkdir(parents=True)
    outside = tmp_path / "workspace-private"
    outside.mkdir()
    (outside / "README.md").write_text("private notes")
    monkeypatch.setenv("CERBERUS_WORKSPACE_CONTAINER", str(root))
    return root, outside


def test_project_path_with_dotdot_is_refused(workspace):
    root, outside = workspace
    for path in (f"{root}/../workspace-private", f"{root}/Projects/../../workspace-private",
                 "/workspace/../etc", str(outside)):
        resolved, err = mount.validate_project_path(path, DOCKER)
        assert resolved is None and err, path


def test_project_path_through_a_link_is_refused(workspace):
    root, outside = workspace
    (root / "Projects" / "link").symlink_to(outside)
    resolved, err = mount.validate_project_path(f"{root}/Projects/link", DOCKER)
    assert resolved is None and err


def test_normal_project_path_still_works(workspace):
    root, _outside = workspace
    resolved, err = mount.validate_project_path(f"{root}/Projects/app", DOCKER)
    assert err is None and resolved == (root / "Projects" / "app").resolve()


def test_linked_workspace_root_still_works(tmp_path, monkeypatch):
    real = tmp_path / "disk"
    (real / "app").mkdir(parents=True)
    (tmp_path / "ws").symlink_to(real)
    monkeypatch.setenv("CERBERUS_WORKSPACE_CONTAINER", str(tmp_path / "ws"))
    resolved, err = mount.validate_project_path(str(tmp_path / "ws" / "app"), DOCKER)
    assert err is None and resolved == real / "app"


def test_index_skips_files_linked_from_outside(workspace, tmp_path):
    root, outside = workspace
    project = root / "Projects" / "app"
    (project / "package.json").write_text('{"name": "app"}')
    (project / "docs.md").write_text("docs")
    (project / "guide.md").symlink_to(project / "docs.md")
    (project / "README.md").symlink_to(outside / "README.md")

    out = index.scan_directory(project, tmp_path)

    assert {f["path"] for f in out["files"]} == {"package.json", "docs.md", "guide.md"}
    assert "private notes" not in str(out)
    ws = index._ws_config(tmp_path)
    assert index._read_snippet(project, "README.md", ws) is None
    assert index._read_snippet(project, "../../../workspace-private/README.md", ws) is None
    assert index._read_snippet(project, "docs.md", ws) == "docs"


@pytest.mark.parametrize("project_id", ["../../settings", "..\\..\\settings", "/etc/x", "a\x00b"])
def test_project_id_cannot_leave_the_index_folder(tmp_path, project_id):
    assert index.index_path(tmp_path, project_id).parent == tmp_path / "project_indexes"
    assert index.summary_path(tmp_path, project_id).parent == tmp_path / "project_summaries"


def test_ordinary_project_ids_keep_their_file_names(tmp_path):
    assert index.index_path(tmp_path, "my-app_1.2").name == "my-app_1.2.json"


@pytest.fixture
def browse(workspace, monkeypatch):
    import routes.workspace_routes as wr

    monkeypatch.setattr(wr, "owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(wr, "load_workspace", lambda d: DOCKER)
    monkeypatch.setattr(wr, "is_mounted", lambda: True)
    endpoint = wr.setup_workspace_routes().routes[0].endpoint
    request = SimpleNamespace(state=SimpleNamespace(current_user="admin"))
    return lambda path: endpoint(request, path)


def test_browse_does_not_enter_a_sibling_with_the_same_prefix(workspace, browse):
    root, outside = workspace
    assert browse(str(outside))["path"] == str(root)
    assert browse(str(root / "Projects"))["path"] == str(root / "Projects")


@pytest.mark.parametrize("path", ["/work\x00space", "/a\nb", "/a\rb"])
def test_browse_rejects_control_characters(browse, path):
    with pytest.raises(HTTPException) as exc:
        browse(path)
    assert exc.value.status_code == 400


async def test_git_summary_of_another_repo_needs_an_admin(tmp_path, monkeypatch):
    import routes.git_routes as git

    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("AUTH_ENABLED", "true")
    ran = []

    async def fake_git(args, cwd):
        ran.append(cwd)
        return 0, "", ""

    monkeypatch.setattr(git, "_git", fake_git)
    endpoint = git.setup_git_routes().routes[0].endpoint
    auth = SimpleNamespace(is_configured=True, is_admin=lambda u: u == "admin")

    async def call(user, repo_path):
        request = SimpleNamespace(
            state=SimpleNamespace(current_user=user), headers={},
            app=SimpleNamespace(state=SimpleNamespace(auth_manager=auth)),
        )
        with pytest.raises(HTTPException) as exc:
            await endpoint(request, git.GitSummariseBody(repo_path=repo_path))
        return exc.value.status_code

    assert await call("bob", str(tmp_path)) == 403
    assert ran == []
    assert await call("admin", str(tmp_path)) == 400  # allowed, nothing to summarise
    assert ran and set(ran) == {str(tmp_path)}
