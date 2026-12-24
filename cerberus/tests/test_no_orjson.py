"""orjson has unpatched memory-safety flaws, and chromadb/chromadb-client pull it in."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BANNED = {"orjson", "chromadb", "chromadb-client"}


def _names(text):
    for line in text.splitlines():
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line.split("#", 1)[0])
        if match:
            yield re.sub(r"[-_.]+", "-", match.group(1)).lower()


@pytest.mark.parametrize("path", sorted(ROOT.glob("requirements*")), ids=lambda p: p.name)
def test_requirements_do_not_bring_in_orjson(path):
    assert BANNED.isdisjoint(_names(path.read_text(encoding="utf-8")))


def test_app_code_does_not_import_orjson_or_chromadb():
    pattern = re.compile(r"^\s*(?:import|from)\s+(?:orjson|chromadb)\b", re.M)
    skip = {"tests", "venv", ".venv", "node_modules", "data", "vendor"}
    offenders = [
        str(path.relative_to(ROOT))
        for path in ROOT.rglob("*.py")
        if not skip.intersection(path.relative_to(ROOT).parts)
        and pattern.search(path.read_text(encoding="utf-8", errors="ignore"))
    ]
    assert offenders == []
