"""Skill URL importer — GitHub path parsing."""
import httpx
import pytest

from services.memory.skill_importer import (
    ResolvedSource,
    SkillImportError,
    _assert_github_url,
    _fetch_bytes,
    _list_github_dir,
    parse_skill_source,
)


def test_parse_github_blob_skill_md():
    src = parse_skill_source(
        "https://github.com/anthropics/skills/blob/main/skills/pdf/SKILL.md"
    )
    assert src.owner == "anthropics"
    assert src.repo == "skills"
    assert src.ref == "main"
    assert src.path.endswith("skills/pdf/SKILL.md")


def test_parse_github_tree_directory():
    src = parse_skill_source(
        "https://github.com/example/my-skills/tree/develop/caveman-skill"
    )
    assert src.owner == "example"
    assert src.repo == "my-skills"
    assert src.ref == "develop"
    assert src.path == "caveman-skill"


def test_parse_raw_github():
    src = parse_skill_source(
        "https://raw.githubusercontent.com/o/r/main/path/SKILL.md"
    )
    assert src.owner == "o"
    assert src.repo == "r"
    assert src.ref == "main"
    assert src.path == "path/SKILL.md"


def test_rejects_non_github():
    with pytest.raises(SkillImportError):
        parse_skill_source("https://example.com/skill.md")


def _response(url, status=200, *, headers=None, **kwargs):
    return httpx.Response(status, headers=headers, request=httpx.Request("GET", url), **kwargs)


def _mock_get(monkeypatch, responses):
    """Serve ``responses[url]``; returns the list of URLs that were requested."""
    seen = []

    def fake(url, **kwargs):
        assert kwargs["block_private"] is True
        assert kwargs["max_bytes"]
        seen.append(url)
        return responses[url]

    monkeypatch.setattr("services.memory.skill_importer.safe_get", fake)
    return seen


@pytest.mark.parametrize("target", [
    "https://evil.example/secret", "http://169.254.169.254/latest/", "file:///etc/passwd", "//evil.example/x",
])
def test_fetch_bytes_never_requests_a_redirect_target_off_github(monkeypatch, target):
    url = "https://raw.githubusercontent.com/o/r/main/SKILL.md"
    seen = _mock_get(monkeypatch, {url: _response(url, 302, headers={"location": target})})
    with pytest.raises(SkillImportError, match="redirect target"):
        _fetch_bytes(url)
    assert seen == [url]


def test_fetch_bytes_follows_a_redirect_inside_github(monkeypatch):
    first = "https://raw.githubusercontent.com/o/r/main/SKILL.md"
    second = "https://raw.githubusercontent.com/o/renamed/main/SKILL.md"
    _mock_get(monkeypatch, {
        first: _response(first, 301, headers={"location": "/o/renamed/main/SKILL.md"}),
        second: _response(second, content=b"# skill"),
    })
    assert _fetch_bytes(first) == b"# skill"


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/skills.sh", "http://127.0.0.1:7000/?x=skills.sh",
    "https://skills.sh.evil.example/o/r/s", "https://evil.example/skills.sh/a",
])
def test_only_the_real_skills_sh_host_is_fetched(monkeypatch, url):
    seen = _mock_get(monkeypatch, {})
    with pytest.raises(SkillImportError):
        parse_skill_source(url)
    assert seen == []


def test_skills_sh_link_resolves_through_its_redirect(monkeypatch):
    link = "https://skills.sh/o/r/pdf"
    target = "https://github.com/o/r/tree/main/skills/pdf"
    _mock_get(monkeypatch, {
        link: _response(link, 302, headers={"location": target}),
        target: _response(target, text="<html>"),
    })
    src = parse_skill_source(link)
    assert (src.owner, src.repo, src.ref, src.path) == ("o", "r", "main", "skills/pdf")


def test_assert_github_url_allows_api_host():
    _assert_github_url(
        "https://api.github.com/repos/o/r/contents?ref=main",
        context="redirect target",
    )


def test_list_github_dir_accepts_api_github_response(monkeypatch):
    monkeypatch.setattr(
        "services.memory.skill_importer._fetch_text",
        lambda url: "# skill\n",
    )
    url = "https://api.github.com/repos/o/r/contents?ref=main"
    _mock_get(monkeypatch, {url: _response(url, json=[{
        "name": "SKILL.md",
        "type": "file",
        "download_url": "https://raw.githubusercontent.com/o/r/main/SKILL.md",
    }])})

    out = {}
    src = ResolvedSource(owner="o", repo="r", ref="main", path="")
    _list_github_dir(src, "", out)
    assert "SKILL.md" in out


def test_list_github_dir_surfaces_rate_limit(monkeypatch):
    url = "https://api.github.com/repos/o/r/contents?ref=main"
    _mock_get(monkeypatch, {
        url: _response(url, 403, json={"message": "API rate limit exceeded for 203.0.113.1"}),
    })
    src = ResolvedSource(owner="o", repo="r", ref="main", path="")
    with pytest.raises(SkillImportError, match="rate limit"):
        _list_github_dir(src, "", {})


def test_fetch_bytes_surfaces_github_error_detail(monkeypatch):
    url = "https://raw.githubusercontent.com/o/r/main/SKILL.md"
    _mock_get(monkeypatch, {url: _response(url, 403, json={"message": "Forbidden"})})
    with pytest.raises(SkillImportError, match=r"GitHub request failed \(403\): Forbidden"):
        _fetch_bytes(url)
