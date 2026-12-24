"""Which scripts the browser may run in Cerberus's own pages.

The main app names the CDN files it loads instead of trusting the whole CDN
host, and the Command Center page, which used to be served with no policy at
all, may only run our own files plus its own inline bootstrap script.
"""

import base64
import hashlib
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from core.middleware import SecurityHeadersMiddleware, _inline_script_hashes

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"


@pytest.fixture(scope="module")
def client():
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def root():
        return {"ok": True}

    @app.get("/command-center/x")
    def proxied():
        return {"ok": True}

    with TestClient(app) as test_client:
        yield test_client


def _policy(response):
    directives = {}
    for part in response.headers["content-security-policy"].split(";"):
        name, *sources = part.split()
        assert name not in directives, f"duplicate {name}"
        directives[name] = sources
    return directives


def _allowed(url, sources):
    """CSP host-source matching: a path ending in / is a prefix, others exact."""
    return any(url.startswith(s) if s.endswith("/") else url == s for s in sources)


def test_app_allows_exactly_the_cdn_scripts_it_uses(client):
    scripts = _policy(client.get("/"))["script-src"]
    used = re.findall(r'<script[^>]+src="(https://[^"]+)"', (STATIC / "index.html").read_text("utf-8"))
    used += re.findall(r"script\.src = '(https://[^']+)'", (STATIC / "js" / "codeRunner.js").read_text("utf-8"))
    assert len(used) >= 3
    for url in used:
        assert _allowed(url, scripts), url
    for url in (
        "https://cdn.jsdelivr.net/npm/evil@1.0.0/index.js",
        "https://cdn.jsdelivr.net/gh/someone/repo/x.js",
        "https://cdn.jsdelivr.net/npm/mermaid@11/dist/other.js",
    ):
        assert not _allowed(url, scripts), url
    assert "https://cdn.jsdelivr.net" not in scripts
    assert "'unsafe-inline'" not in scripts


def test_app_blocks_plugins_and_foreign_base_urls(client):
    policy = _policy(client.get("/"))
    assert policy["object-src"] == ["'none'"]
    assert policy["base-uri"] == ["'self'"]


def test_command_center_page_runs_only_its_own_scripts(client):
    response = client.get("/static/cc-app/index.html")
    policy = _policy(response)
    page = response.text.replace("\r\n", "\n")
    inline = re.findall(r"<script[^>]*>(.*?)</script>", page, re.DOTALL)
    hashes = [
        "'sha256-%s'" % base64.b64encode(hashlib.sha256(s.encode()).digest()).decode()
        for s in inline
    ]
    assert inline
    assert policy["script-src"] == ["'self'", *hashes]
    # The sidebar shows it in a same-origin iframe, so that has to keep working.
    assert policy["frame-ancestors"] == ["'self'"]
    assert response.headers["x-frame-options"] == "SAMEORIGIN"


def test_command_center_page_has_no_inline_handlers():
    # They would be blocked by the policy above, silently breaking a button.
    page = (STATIC / "cc-app" / "index.html").read_text("utf-8")
    assert not re.search(r"<[^>]+\son\w+=", page)
    for path in (STATIC / "js" / "cyberapps").rglob("*.js"):
        source = path.read_text("utf-8")
        assert not re.search(r"<[a-z][^<>]*\son[a-z]+=[\"']", source), path.name


def test_proxied_command_center_is_left_alone(client):
    response = client.get("/command-center/x")
    assert "content-security-policy" not in response.headers
    assert "x-frame-options" not in response.headers


def test_inline_script_hashes_follow_the_file(tmp_path):
    page = tmp_path / "page.html"
    page.write_bytes(b'<script src="/a.js"></script><script type="module">one\r\n</script>')
    digest = base64.b64encode(hashlib.sha256(b"one\n").digest()).decode()
    assert _inline_script_hashes(str(page)) == f"'sha256-{digest}'"
    page.write_text("<script>changed</script>", "utf-8")
    assert digest not in _inline_script_hashes(str(page))
    assert _inline_script_hashes(str(tmp_path / "missing.html")) == ""


@pytest.mark.parametrize("url", ["javascript:alert(1)", "JaVaScRiPt:alert(1)", "data:text/html,x", "", None])
def test_report_sources_link_only_to_web_pages(url):
    from src.visual_report import generate_visual_report

    page = generate_visual_report(
        question="q",
        report_markdown="## H\n\nbody",
        sources=[{"url": url, "title": "Bad"}, {"url": "https://example.com/a?b=1", "title": "Good"}],
    )
    panel = page[page.index('<div class="sources-panel">'):]
    links = re.findall(r'<a href="([^"]*)"', panel[: panel.index("</details>")])
    assert links == ["#", "https://example.com/a?b=1"]


def test_rail_badge_ignores_other_origins():
    page = (STATIC / "index.html").read_text("utf-8")
    listener = page[page.index("CC iframe postMessages vitals"):]
    guard = listener[: listener.index("return;")]
    assert "e.origin !== window.location.origin" in guard
