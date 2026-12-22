"""Scanned PDFs: read on this machine, in a process that can't reach anything."""

import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import src.pdf_ocr as ocr

WORKER = Path(ocr.__file__).with_name("pdf_ocr_worker.py")
LINUX = sys.platform.startswith("linux")


def _can_confine():
    if not LINUX:
        return False
    import ctypes
    return ctypes.CDLL(None, use_errno=True).syscall(444, None, ctypes.c_size_t(0), 1) > 0


needs_walls = pytest.mark.skipif(not _can_confine(), reason="needs Landlock")


def scan(*pages):
    """A PDF whose pages are pictures of text."""
    pytest.importorskip("liteparse")
    image = pytest.importorskip("PIL.Image")
    from PIL import ImageDraw, ImageFont
    out = []
    for text in pages:
        page = image.new("RGB", (1240, 600), "white")
        ImageDraw.Draw(page).multiline_text(
            (80, 100), text, fill="black", font=ImageFont.load_default(size=48), spacing=30)
        out.append(page)
    buffer = io.BytesIO()
    out[0].save(buffer, "PDF", save_all=True, append_images=out[1:], resolution=150)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "_CACHE_DIR", tmp_path / "ocr_cache")
    ocr._warned.clear()


# ── Reading ─────────────────────────────────────────────────────────────────

@needs_walls
def test_reads_the_asked_pages_and_caches_them(monkeypatch):
    data = scan("Total due 128 dollars", "Return the blue folder")
    found = ocr.recognize_pages(data, [1, 2, 9])
    assert "128 dollars" in found[1] and "blue folder" in found[2]
    monkeypatch.setattr(ocr, "_run_worker", lambda *a: pytest.fail("should be cached"))
    assert ocr.recognize_pages(data, [2])[2] == found[2]


@needs_walls
def test_scanned_file_reaches_search_and_chat(tmp_path, monkeypatch):
    import src.document_processor as dp
    from src.personal_docs import extract_pdf_text
    monkeypatch.setattr(dp, "analyze_image_with_vl", lambda *a, **k: pytest.fail("vision model not needed"))
    path = tmp_path / "scan.pdf"
    path.write_bytes(scan("Total due 128 dollars"))
    assert "128 dollars" in extract_pdf_text(str(path))
    assert "128 dollars" in dp._process_pdf(str(path))


@needs_walls
@pytest.mark.parametrize("data", [b"", b"not a pdf", b"%PDF-1.7\n" + b"\xff" * 500])
def test_broken_files_give_nothing(data):
    assert ocr.recognize_pages(data, [1]) == {}


def test_pages_with_their_own_text_are_left_alone(tmp_path, monkeypatch):
    path = tmp_path / "x.pdf"
    path.write_bytes(b"x")
    asked = []
    monkeypatch.setattr(ocr, "recognize_pages", lambda d, p, budget_s: asked.append(p) or {2: "found text", 3: "s"})
    assert ocr.fill_scanned_pages(str(path), ["long enough " * 10, "", "Chapter 1"]) == {2: "found text"}
    assert asked == [[2, 3]]
    assert ocr.fill_scanned_pages(str(path), ["long enough " * 10]) == {}


def test_vision_model_still_gets_pages_recognition_cannot_read(tmp_path, monkeypatch):
    import src.document_processor as dp
    path = tmp_path / "scan.pdf"
    path.write_bytes(scan("anything"))
    monkeypatch.setattr(ocr, "recognize_pages", lambda *a, **k: {})
    monkeypatch.setattr(dp, "analyze_image_with_vl", lambda *a, **k: "a photo of a cat")
    assert "a photo of a cat" in dp._process_pdf(str(path))


def test_too_big_is_skipped(monkeypatch):
    monkeypatch.setattr(ocr, "MAX_PDF_BYTES", 3)
    monkeypatch.setattr(ocr, "_run_worker", lambda *a: pytest.fail("should not run"))
    assert ocr.recognize_pages(b"12345", [1]) == {}


# ── Containment ─────────────────────────────────────────────────────────────

ATTACK = """
import os, socket
def attempt(name, fn):
    try:
        fn()
        send({"page": 1, "text": name + " worked"})
    except OSError as exc:
        send({"page": 1, "text": f"{name} refused {exc.errno}"})
def udp():
    socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
attempt("read passwd", lambda: open("/etc/passwd").read())
attempt("read home", lambda: os.listdir(os.path.expanduser("~root") or "/"))
attempt("write tmp", lambda: open("/tmp/cerberus-ocr-escape", "w"))
attempt("udp", udp)
attempt("unix", lambda: socket.socket(socket.AF_UNIX))
attempt("exec", lambda: os.execv("/bin/true", ["true"]))
attempt("spawn", lambda: os.posix_spawn("/bin/true", ["true"], {}))
attempt("signal parent", lambda: os.kill(os.getppid(), 0))
"""


@needs_walls
def test_code_running_in_the_reader_can_reach_nothing(tmp_path, monkeypatch):
    """Stands in for a PDF that took the reader over: same process, same walls."""
    source = WORKER.read_text()
    marker = '    for number in job["pages"]:'
    assert source.count(marker) == 1
    hostile = tmp_path / "worker.py"
    attack = f"    exec({ATTACK!r}, {{'send': send}})\n"
    hostile.write_text(source.replace(marker, attack + marker))
    monkeypatch.setattr(ocr, "_WORKER", hostile)
    monkeypatch.setenv("CERBERUS_SECRET", "hunter2")
    seen = []
    real = ocr._messages
    monkeypatch.setattr(ocr, "_messages", lambda s, n: (seen.append(m) or m for m in real(s, 50)))
    pytest.importorskip("liteparse")
    ocr._run_worker(b"%PDF", [1], ocr._tessdata(), 20)
    results = [m["text"] for m in seen if "refused" in m.get("text", "") or "worked" in m.get("text", "")]
    assert len(results) == 8, seen
    assert all(re.search(r"refused (1|13)$", r) for r in results), results
    assert not os.path.exists("/tmp/cerberus-ocr-escape")


@needs_walls
@pytest.mark.parametrize("wall", ["landlock([", "seccomp()"])
def test_a_missing_wall_stops_it_before_the_pdf_is_opened(tmp_path, monkeypatch, wall):
    source = WORKER.read_text()
    call = f"        {wall}"
    assert source.count(call) == 1
    broken = tmp_path / "worker.py"
    broken.write_text(source.replace(call, f"        (lambda *a: None)({wall.split('(')[1]}"))
    monkeypatch.setattr(ocr, "_WORKER", broken)
    assert ocr.recognize_pages(scan("Total due 128 dollars"), [1]) == {}
    assert "not confined" in ocr._warned


def test_worker_gets_no_secrets_and_a_deadline(monkeypatch):
    seen = {}

    class Proc:
        def __init__(self, command, **kwargs):
            seen.update(kwargs, command=command)
            self.stdin, self.stdout = io.BytesIO(), io.BytesIO(b'{"page": 1, "text": "no ready line"}\n')

        def kill(self):
            seen["killed"] = True

        def wait(self):
            pass

    monkeypatch.setenv("OPENAI_API_KEY", "hunter2")
    monkeypatch.setattr(ocr, "_command", lambda job, tessdata: ["x"])
    monkeypatch.setattr(ocr.subprocess, "Popen", Proc)
    assert ocr._run_worker(b"", [1], "/t", 5) == {}  # no proof, no text
    assert "hunter2" not in json.dumps(seen["env"])
    assert set(seen["env"]) == {"LANG", "OMP_THREAD_LIMIT"}
    assert seen["killed"]


def test_a_slow_file_is_cut_off(monkeypatch):
    monkeypatch.setattr(ocr, "_command", lambda job, tessdata: [
        sys.executable, "-c",
        'import time; print(\'{"ready": true}\\n{"page": 1, "text": "kept"}\', flush=True); time.sleep(60)'])
    assert ocr._run_worker(b"", [1, 2], "/t", 2) == {1: "kept"}


@pytest.mark.parametrize("output", [
    b"\x80\x04garbage\n", b"[1, 2]\n", b'{"page": 99, "text": "x"}\n',
    b'{"page": 1, "text": 5}\n', b'{"page": 1, "text": "' + b"a" * 2_000_000,
])
def test_odd_output_is_ignored(output):
    stream = io.BytesIO(b'{"ready": true}\n' + output)
    messages = list(ocr._messages(stream, 5))
    assert not [m for m in messages if m.get("page") == 1 and isinstance(m.get("text"), str)]


def test_reader_never_unpickles():
    """LiteParse's own pool unpickles what the worker sends. We must not use it."""
    for source in (WORKER.read_text(), Path(ocr.__file__).read_text()):
        assert "import pickle" not in source
        assert "pool_size" not in source and "parse_timeout" not in source


@pytest.mark.parametrize("platform", ["win32", "freebsd14"])
def test_no_walls_available_means_no_recognition(monkeypatch, platform):
    monkeypatch.setattr(ocr.sys, "platform", platform)
    assert ocr._command({}, "/t") is None


def test_macos_profile_denies_by_default(monkeypatch):
    monkeypatch.setattr(ocr.sys, "platform", "darwin")
    monkeypatch.setattr(ocr.os.path, "exists", lambda p: True)
    command = ocr._command({"pages": [1]}, "/venv/share/tessdata")
    assert command[0] == "/usr/bin/sandbox-exec"
    profile = command[2]
    assert "(deny default)" in profile
    assert "(deny network*)" in profile and "(deny file-write*)" in profile
    home = str(Path.home())
    assert f'(subpath "{home}")' not in profile and '(subpath "/")' not in profile
