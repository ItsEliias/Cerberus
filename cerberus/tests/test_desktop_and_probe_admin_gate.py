"""Launching programs on the desktop and probing another host over SSH are for
admins, and the Windows bridge never hands an address to cmd.exe."""

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.cerberus_os_routes as os_routes
import routes.hwfit_routes as hwfit_routes
import services.hwfit.hardware as hardware


class _Auth:
    is_configured = True

    def is_admin(self, user):
        return user == "root"


@pytest.fixture
def client_for(monkeypatch):
    monkeypatch.delenv("AUTH_ENABLED", raising=False)

    def _make(user, router):
        app = FastAPI()
        app.state.auth_manager = _Auth()

        @app.middleware("http")
        async def _user(request, call_next):
            request.state.current_user = user
            return await call_next(request)

        app.include_router(router)
        return TestClient(app)

    return _make


@pytest.fixture
def launcher(monkeypatch):
    calls = []

    async def _queue(command, args=None):
        calls.append(command)
        return {"ok": True}

    import src.cerberus_launcher_apps as apps
    monkeypatch.setattr(os_routes, "queue_desktop_command", _queue)
    monkeypatch.setattr(apps, "get_app_by_id", lambda app_id: {"id": app_id})
    for name in ("add_launcher_app", "update_launcher_app", "delete_launcher_app"):
        monkeypatch.setattr(apps, name, lambda *a, _n=name: calls.append(_n) or {"ok": True})
    return calls


DESKTOP = [
    ("POST", "command", {"command": "open_app", "args": {"app": "x"}}),
    ("POST", "launcher-apps", {"name": "x", "executablePath": "cmd.exe", "args": ["/c", "calc"]}),
    ("PUT", "launcher-apps/x", {}),
    ("DELETE", "launcher-apps/x", None),
    ("POST", "launcher-apps/x/test", None),
]


@pytest.mark.parametrize("method,path,body", DESKTOP)
def test_desktop_control_needs_an_admin(method, path, body, client_for, launcher, monkeypatch):
    router = os_routes.setup_cerberus_routes()
    url = f"/api/cerberus/desktop/{path}"
    assert client_for("mallory", router).request(method, url, json=body).status_code == 403
    assert client_for("api", router).request(method, url, json=body).status_code == 403
    assert launcher == []
    assert client_for("root", router).request(method, url, json=body).status_code == 200
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert client_for(None, router).request(method, url, json=body).status_code == 200
    assert len(launcher) == 2


@pytest.mark.parametrize("path", ["system", "models", "profiles", "image-models"])
def test_remote_hardware_probe_needs_an_admin(path, client_for, monkeypatch):
    probed = []

    def _detect(host="", **kwargs):
        probed.append(host)
        return {"error": "stub"}

    monkeypatch.setattr(hardware, "detect_system", _detect)
    router = hwfit_routes.setup_hwfit_routes()
    user, admin = client_for("mallory", router), client_for("root", router)
    assert user.get(f"/api/hwfit/{path}", params={"host": "gpu-box"}).status_code == 403
    assert probed == []
    assert user.get(f"/api/hwfit/{path}").status_code == 200  # this machine
    assert admin.get(f"/api/hwfit/{path}", params={"host": "gpu-box"}).status_code == 200
    assert probed == ["", "gpu-box"]


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    folder = Path(__file__).resolve().parents[1] / "desktop_bridge"
    monkeypatch.setenv("CERBERUS_BRIDGE_LOG", str(tmp_path / "bridge.log"))
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("bridge_under_test", folder / "desktop_bridge.py")
    module = importlib.util.module_from_spec(spec)
    # pydantic resolves the request model's annotations through sys.modules.
    monkeypatch.setitem(sys.modules, "bridge_under_test", module)
    spec.loader.exec_module(module)
    module.opened, module.started = [], []
    monkeypatch.setattr(module.os, "startfile", module.opened.append, raising=False)
    monkeypatch.setattr(module.subprocess, "Popen", lambda cmd, **kw: module.started.append(cmd))
    yield module
    sys.modules.pop("app_registry", None)


def test_bridge_opens_addresses_without_cmd(bridge, monkeypatch):
    monkeypatch.setattr(bridge, "pick_default_browser", lambda: {"ok": False})
    monkeypatch.setenv("WINDIR", "/nonexistent")
    url = "http://example.com/?a=1&calc.exe"
    assert bridge._launch_url(url)["ok"] is True
    assert bridge._launch_uri("steam://run/1&calc.exe", "Steam")["ok"] is True
    assert bridge._launch_url("file:///c:/x.exe")["ok"] is False
    assert bridge.opened == [url, "steam://run/1&calc.exe"]
    assert bridge.started == []


def test_bridge_closes_an_app_without_cmd(bridge, monkeypatch, tmp_path):
    (tmp_path / "System32").mkdir()
    (tmp_path / "System32" / "taskkill.exe").touch()
    monkeypatch.setenv("WINDIR", str(tmp_path))
    assert bridge._taskkill_image("a&calc.exe")["ok"] is True
    assert bridge.started == [[str(tmp_path / "System32" / "taskkill.exe"), "/IM", "a&calc.exe", "/F"]]
