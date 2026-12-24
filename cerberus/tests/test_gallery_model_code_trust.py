"""Image tools must not run code from a model repository nobody pinned, nor load
weights another local user could have put in the shared temp folder."""

import asyncio
import base64
import io
import sys
import types
from types import SimpleNamespace

import pytest
from PIL import Image

import routes.gallery_routes as gallery


def _call(path):
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, format="PNG")

    async def _json():
        return {"image": base64.b64encode(buf.getvalue()).decode()}

    endpoint = next(r.endpoint for r in gallery.setup_gallery_routes().routes if r.path == path)
    return asyncio.run(endpoint(SimpleNamespace(json=_json)))


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    monkeypatch.setattr(gallery, "require_privilege", lambda *a: None)


def test_background_removal_runs_only_pinned_model_code(monkeypatch):
    loads = []

    def _pipeline(task, **kwargs):
        loads.append(kwargs)
        return lambda image, return_mask: Image.new("L", image.size, 255)

    monkeypatch.setitem(sys.modules, "rembg", None)  # not installed
    monkeypatch.setitem(sys.modules, "transformers", types.SimpleNamespace(pipeline=_pipeline))

    for unpinned in (None, "main", "abc123"):
        if unpinned:
            monkeypatch.setenv("CERBERUS_RMBG_REVISION", unpinned)
        else:
            monkeypatch.delenv("CERBERUS_RMBG_REVISION", raising=False)
        assert "Install rembg" in _call("/api/image/remove-bg")["error"]
    assert loads == []

    commit = "0123456789" * 4
    monkeypatch.setenv("CERBERUS_RMBG_REVISION", commit)
    assert _call("/api/image/remove-bg")["image"]
    assert (loads[0]["revision"], loads[0]["code_revision"]) == (commit, commit)


def test_face_weights_live_in_the_data_folder(monkeypatch, tmp_path):
    used = []

    class _GFPGANer:
        def __init__(self, model_rootpath, **kwargs):
            used.append(model_rootpath)
            raise RuntimeError("stop here")

    monkeypatch.setattr(gallery, "DATA_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "gfpgan", types.SimpleNamespace(GFPGANer=_GFPGANer))
    monkeypatch.setitem(sys.modules, "cv2", types.SimpleNamespace())
    with pytest.raises(gallery.HTTPException):
        _call("/api/image/enhance-face")
    assert used == [str(tmp_path / "models" / "gfpgan")]
