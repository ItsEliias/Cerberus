"""Text recognition for scanned PDF pages, on this machine.

LiteParse (PDFium and Tesseract) reads the pages in a separate process that is
cut off from the network, your files and other programs before it opens the PDF
(src/pdf_ocr_worker.py): Landlock and seccomp on Linux, sandbox-exec on macOS.
The process proves that to itself on every run. Where it can't, as on Windows,
recognition is off and callers carry on with the text the PDF already has.

    python -m src.pdf_ocr scan.pdf      try it on a file
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from src.constants import DATA_DIR

logger = logging.getLogger(__name__)

# A page with less text than this is treated as a scan.
SCANNED_PAGE_CHARS = 50
MAX_PAGES = 50
MAX_PDF_BYTES = 100 * 1024 * 1024
MAX_PAGE_CHARS = 100_000
CHAT_BUDGET_S = 60.0
INDEX_BUDGET_S = 300.0

_WORKER = Path(__file__).with_name("pdf_ocr_worker.py")
_CACHE_DIR = Path(DATA_DIR) / "ocr_cache"
_CACHE_VERSION = "1"
_CACHE_DAYS = 90
# One document at a time: recognition is heavy, and uploads come in batches.
_gate = threading.Semaphore(1)
_warned: set = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.warning("Scanned PDFs can't be read: %s", message)


def _tessdata() -> Optional[str]:
    try:
        import liteparse  # noqa: F401
        import tessdata
    except ImportError as exc:
        _warn_once(f"{exc.name} isn't installed")
        return None
    path = tessdata.data_path()
    if not os.path.isfile(os.path.join(path, "eng.traineddata")):
        _warn_once("the language data is missing")
        return None
    return os.path.realpath(path)


def _macos_profile(tessdata: str) -> str:
    """Deny everything, then allow reading Python, its packages and the OS."""
    code = sorted({os.path.realpath(p) for p in (sys.prefix, sys.base_prefix)} | {sys.prefix})
    readable = [*code, tessdata, "/usr/lib", "/System", "/opt/homebrew/opt",
                "/opt/homebrew/Cellar", "/usr/local/opt", "/usr/local/Cellar",
                "/Library/Frameworks/Python.framework"]

    def rules(paths: Iterable[str]) -> str:
        return " ".join(f"(subpath {json.dumps(p)})" for p in paths)

    return "\n".join([
        "(version 1)",
        "(deny default)",
        '(import "system.sb")',
        "(allow file-read-metadata)",
        "(allow sysctl-read)",
        f"(allow file-read* {rules(readable)})",
        # Homebrew's python starts the copy inside Python.app.
        f"(allow process-exec* {rules(code)})",
        "(deny network*)",
        "(deny file-write*)",
    ])


def _command(job: dict, tessdata: str) -> Optional[List[str]]:
    base = [sys.executable, "-I", "-B", str(_WORKER), json.dumps(job)]
    if sys.platform.startswith("linux"):
        return base
    if sys.platform == "darwin":
        if getattr(sys, "frozen", False) or not os.path.exists("/usr/bin/sandbox-exec"):
            _warn_once("this build has no way to lock down the reader")
            return None
        # The worker script sits outside the readable paths, so pass its text.
        code = _WORKER.read_text(encoding="utf-8")
        return ["/usr/bin/sandbox-exec", "-p", _macos_profile(tessdata),
                sys.executable, "-I", "-B", "-c", code, json.dumps(job)]
    _warn_once("locking down the reader isn't supported on this system")
    return None


def recognize_pages(data: bytes, pages: Iterable[int], *, budget_s: float = CHAT_BUDGET_S) -> Dict[int, str]:
    """Text of the given 1-based pages. Missing pages weren't readable in time.

    Never raises: a scan that can't be read is just a page without text."""
    wanted = sorted({int(p) for p in pages if int(p) > 0})[:MAX_PAGES]
    if not wanted or len(data) > MAX_PDF_BYTES:
        return {}
    digest = hashlib.sha256(data).hexdigest()
    known = _load_cache(digest)
    missing = [p for p in wanted if p not in known]
    if missing:
        tessdata = _tessdata()
        if tessdata:
            with _gate:
                fresh = _run_worker(data, missing, tessdata, budget_s)
            if fresh:
                known.update(fresh)
                _save_cache(digest, known)
    return {p: known[p] for p in wanted if p in known}


def _run_worker(data: bytes, pages: List[int], tessdata: str, budget_s: float) -> Dict[int, str]:
    found: Dict[int, str] = {}
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    canary = tempfile.NamedTemporaryFile(prefix="cerberus-ocr-")
    proc = timer = None
    try:
        # The worker must be refused both of these before it opens the PDF.
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        command = _command({
            "pages": pages, "tessdata": tessdata,
            "canary": canary.name, "port": listener.getsockname()[1],
        }, tessdata)
        if command is None:
            return {}
        proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd="/",
            env={"LANG": "C.UTF-8", "OMP_THREAD_LIMIT": "2"},  # no secrets
            start_new_session=True,
        )
        timer = threading.Timer(budget_s, proc.kill)
        timer.daemon = True
        timer.start()
        threading.Thread(target=_feed, args=(proc.stdin, data), daemon=True).start()
        ready = False
        for message in _messages(proc.stdout, len(pages) + 2):
            if message.get("error") and "page" not in message:
                _warn_once(str(message["error"])[:200])
                break
            if message.get("ready") is True:
                ready = True
            elif ready and message.get("page") in pages and isinstance(message.get("text"), str):
                if not message.get("error"):
                    found[message["page"]] = message["text"][:MAX_PAGE_CHARS].strip()
        if not ready:
            _warn_once("the reader couldn't be locked down")
    except Exception as exc:
        logger.warning("Reading a scanned PDF failed: %s", exc)
    finally:
        if timer:
            timer.cancel()
        if proc:
            proc.kill()
            proc.wait()
            proc.stdout.close()
        listener.close()
        canary.close()
    return found


def _feed(stream, data: bytes) -> None:
    try:
        with stream:
            stream.write(data)
    except (OSError, ValueError):
        pass  # the worker stopped early


def _messages(stream, limit: int):
    """Parsed output lines, bounded in size and number. The worker may be
    under a hostile file's control, so anything odd ends the conversation."""
    for _ in range(limit):
        line = stream.readline(MAX_PAGE_CHARS * 8)
        if not line:
            return
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        yield message


# ── Cache: indexing re-reads the same files at every start ──────────────────

def _cache_path(digest: str) -> Path:
    return _CACHE_DIR / f"{digest}-{_CACHE_VERSION}.json"


def _load_cache(digest: str) -> Dict[int, str]:
    path = _cache_path(digest)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        os.utime(path)
        return {int(k): str(v) for k, v in saved.items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _save_cache(digest: str, pages: Dict[int, str]) -> None:
    try:
        from core.atomic_io import atomic_write_json
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(_CACHE_DIR, 0o700)
        atomic_write_json(str(_cache_path(digest)), {str(k): v for k, v in pages.items()})
        cutoff = time.time() - _CACHE_DAYS * 86400
        for old in _CACHE_DIR.glob("*.json"):
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("could not save recognized text: %s", exc)


def fill_scanned_pages(path: str, texts: List[str], *, budget_s: float = CHAT_BUDGET_S) -> Dict[int, str]:
    """Recognized text for the pages of ``texts`` that are nearly empty.

    ``texts`` is the PDF's own text per page. Returns {1-based page: text} for
    pages where recognition found more than the PDF had."""
    scans = [i for i, text in enumerate(texts, 1) if len(text.strip()) < SCANNED_PAGE_CHARS]
    if not scans:
        return {}
    try:
        if os.path.getsize(path) > MAX_PDF_BYTES:
            return {}
        data = Path(path).read_bytes()
    except OSError:
        return {}
    found = recognize_pages(data, scans, budget_s=budget_s)
    return {p: t for p, t in found.items() if len(t) > len(texts[p - 1].strip())}


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    from pypdf import PdfReader
    source = sys.argv[1]
    started = time.time()
    count = len(PdfReader(source).pages)
    result = recognize_pages(Path(source).read_bytes(), range(1, count + 1))
    for number, text in result.items():
        print(f"--- page {number} ---\n{text}")
    print(f"{len(result)} of {count} pages read in {time.time() - started:.1f}s")
    sys.exit(0 if result else 1)
