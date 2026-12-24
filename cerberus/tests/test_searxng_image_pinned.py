"""Regression guard for issue #1414 — a broken upstream `searxng:latest` tag
(2026.6.2 crashed on boot with KeyError: 'default_doi_resolver') failed the
searxng healthcheck, and because `cerberus` waits on it via
`depends_on: condition: service_healthy`, the whole app never started on fresh
Docker installs.

Pin the SearXNG image to a known-good build so a bad upstream `latest` can't
block startup, and keep the three compose files on the same one.
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILES = sorted(ROOT.glob("docker-compose*.yml"))
IMAGE = re.compile(r"docker\.io/searxng/searxng:(\d{4})\.(\d+)\.(\d+)-[0-9a-f]+@sha256:[0-9a-f]{64}")


def _image(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))["services"]["searxng"]["image"]


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.name)
def test_searxng_image_is_pinned_not_latest(path):
    match = IMAGE.fullmatch(_image(path))
    assert match, f"{path.name}: pin SearXNG to a dated tag and digest (issue #1414)"
    # Builds before 23 October 2026 trust the certificate authority whose keys leaked.
    assert tuple(map(int, match.groups())) >= (2026, 10, 23)


def test_all_compose_files_use_the_same_build():
    assert len(COMPOSE_FILES) == 3
    assert len({_image(path) for path in COMPOSE_FILES}) == 1
