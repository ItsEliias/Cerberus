"""Tests for outbound URL safety / SSRF hardening (src/url_safety.py).

A stub resolver is injected so the tests never touch real DNS.
"""

from src.url_safety import check_outbound_url


def _resolver(mapping):
    def resolve(host):
        if host in mapping:
            return mapping[host]
        raise OSError(f"unresolvable: {host}")
    return resolve


PUBLIC = _resolver({"example.com": ["93.184.216.34"]})
LOOPBACK = _resolver({"localhost": ["127.0.0.1"]})
LAN = _resolver({"nas.local": ["192.168.1.50"]})
METADATA = _resolver({"evil.example": ["169.254.169.254"]})
MAPPED_METADATA = _resolver({"evil6.example": ["::ffff:169.254.169.254"]})


def test_non_http_scheme_blocked():
    for url in ("file:///etc/passwd", "ftp://x/y", "gopher://h", "redis://h:6379"):
        ok, reason = check_outbound_url(url, resolver=PUBLIC)
        assert ok is False, url
        assert "scheme" in reason


def test_missing_host_or_empty_blocked():
    assert check_outbound_url("", resolver=PUBLIC)[0] is False
    assert check_outbound_url("http://", resolver=PUBLIC)[0] is False


def test_public_url_allowed():
    ok, reason = check_outbound_url("https://example.com/v1/embeddings", resolver=PUBLIC)
    assert ok is True, reason


def test_cloud_metadata_blocked_even_when_private_allowed():
    # The headline SSRF vector must be blocked regardless of block_private.
    ok, reason = check_outbound_url("http://evil.example/latest/meta-data/", resolver=METADATA)
    assert ok is False
    assert "link-local" in reason


def test_ipv4_mapped_metadata_blocked():
    ok, reason = check_outbound_url("http://evil6.example/", resolver=MAPPED_METADATA)
    assert ok is False
    assert "link-local" in reason


def test_loopback_and_lan_allowed_by_default_local_first():
    # Local-first: a localhost / LAN embedding server is a legitimate target.
    assert check_outbound_url("http://localhost:8080/v1", resolver=LOOPBACK)[0] is True
    assert check_outbound_url("http://nas.local:1234/v1", resolver=LAN)[0] is True


def test_strict_mode_blocks_private_and_loopback():
    ok, reason = check_outbound_url("http://localhost:8080", block_private=True, resolver=LOOPBACK)
    assert ok is False and "private" in reason
    ok, reason = check_outbound_url("http://nas.local", block_private=True, resolver=LAN)
    assert ok is False and "private" in reason


def test_unresolvable_host_blocked():
    ok, reason = check_outbound_url("http://does-not-resolve.invalid", resolver=PUBLIC)
    assert ok is False
    assert "resolve" in reason


# --- Ported from odysseus (d6a1c42, 68ee91a): metadata endpoints outside
# link-local and IPv6 transition addresses. ---

def _one(ip):
    return _resolver({"h.example": [ip]})


def test_aws_ipv6_imds_blocked_even_when_private_allowed():
    ok, reason = check_outbound_url("http://h.example/", resolver=_one("fd00:ec2::254"))
    assert ok is False and "metadata" in reason


def test_alibaba_metadata_blocked_even_when_private_allowed():
    ok, reason = check_outbound_url("http://h.example/", resolver=_one("100.100.100.200"))
    assert ok is False and "metadata" in reason


def test_other_ula_hosts_still_allowed_local_first():
    assert check_outbound_url("http://h.example/", resolver=_one("fd12::1"))[0] is True
    assert check_outbound_url("http://h.example/", block_private=True, resolver=_one("fd12::1"))[0] is False


def test_6to4_cannot_tunnel_to_metadata():
    ok, reason = check_outbound_url("http://h.example/", resolver=_one("2002:a9fe:a9fe::"))
    assert ok is False and "6to4" in reason
    assert check_outbound_url("http://h.example/", resolver=_one("2002:808:808::"))[0] is True


def test_teredo_cannot_tunnel_to_private_space():
    # Teredo client address 192.168.1.1 (obfuscated as 3f57:fefe).
    ok, reason = check_outbound_url(
        "http://h.example/", resolver=_one("2001:0:4136:e378:8000:63bf:3f57:fefe")
    )
    assert ok is False and "Teredo" in reason


def test_nat64_judges_embedded_ipv4_strictly():
    assert check_outbound_url("http://h.example/", resolver=_one("64:ff9b::808:808"))[0] is True
    ok, reason = check_outbound_url("http://h.example/", resolver=_one("64:ff9b::a9fe:a9fe"))
    assert ok is False and "NAT64" in reason
    ok, reason = check_outbound_url("http://h.example/", resolver=_one("64:ff9b::7f00:1"))
    assert ok is False and "NAT64" in reason


def test_ipv6_loopback_matches_ipv4_loopback_policy():
    assert check_outbound_url("http://h.example/", resolver=_one("::1"))[0] is True
    assert check_outbound_url("http://h.example/", block_private=True, resolver=_one("::1"))[0] is False


def test_shared_address_space_blocked_in_strict_mode():
    assert check_outbound_url("http://h.example/", resolver=_one("100.64.1.1"))[0] is True
    assert check_outbound_url("http://h.example/", block_private=True, resolver=_one("100.64.1.1"))[0] is False


def test_unparseable_resolution_fails_closed():
    ok, reason = check_outbound_url("http://h.example/", resolver=_one("not-an-ip"))
    assert ok is False and "resolve" in reason


def test_retired_site_local_ipv6_counts_as_private():
    import ipaddress
    from src.webhook_manager import _judge_address
    ip = ipaddress.ip_address("fec0::1")
    assert check_outbound_url("http://[fec0::1]/", block_private=True)[0] is False
    assert check_outbound_url("http://[fec0::1]/", block_private=False)[0] is True
    assert _judge_address(ip)
    assert _judge_address(ipaddress.ip_address("2606:4700::1111")) is None
