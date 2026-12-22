"""Outbound URL safety checks (SSRF hardening).

Run before the server makes a request to a *user-supplied* URL — e.g. the custom
embedding endpoint set via ``POST /api/embeddings/endpoint``, which then triggers
an outbound ``httpx`` call.

Cerberus is local-first: pointing the embedding endpoint at a loopback or LAN
address (a local vLLM / llama.cpp / Ollama server) is a normal, intended setup.
So this guard does **not** blanket-block private addresses by default — that would
break the primary use case. What it *always* rejects:

  - a non-HTTP(S) scheme (``file://``, ``gopher://``, ``ftp://`` …), and
  - the link-local range (``169.254.0.0/16`` / ``fe80::/10``), i.e. the cloud
    instance-metadata SSRF credential-exfil vector — nobody serves embeddings
    there — plus multicast / reserved / unspecified addresses.

For exposed multi-tenant deployments, set ``EMBEDDING_BLOCK_PRIVATE_IPS=true`` to
additionally reject all private and loopback targets (full SSRF lockdown).

Cloud metadata endpoints that sit outside link-local (Alibaba's in shared space,
AWS's IPv6 IMDS in ULA space) are always rejected, and IPv6 transition addresses
(6to4, Teredo, the NAT64 Well-Known Prefix) are judged by the IPv4 destination
they carry, so they can never tunnel into private, shared or metadata space.
These rules are ported from odysseus (d6a1c42, 68ee91a and related commits).

``check_outbound_url`` alone leaves a gap: the HTTP client resolves the name
again when it connects, so a DNS record that changes in between (rebinding) gets
past the check. ``PinnedTransport`` / ``AsyncPinnedTransport`` close it. They
resolve once per connection, judge every answer with the same policy, and connect
to one of the judged addresses, while TLS SNI, certificate checks and the Host
header keep using the original name. Every redirect hop goes through the same
check. Use them (or ``safe_get`` / ``safe_post`` / ``safe_request``) for any URL
that a user, a model or fetched content can influence:

    async with httpx.AsyncClient(transport=AsyncPinnedTransport()) as client: ...
    safe_get(url, timeout=10, max_bytes=5_000_000)
"""

import ipaddress
import os
import socket
import time
import urllib.request
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from typing import Callable, Iterator, List, Optional, Tuple
from urllib.parse import urlparse

import httpcore
import httpx

ALLOWED_SCHEMES = ("http", "https")

# RFC 6598 shared address space (carrier-grade NAT). CPython does not classify
# it as ``is_private``, so strict mode rejects it explicitly.
_SHARED_ADDRESS_SPACE_V4 = ipaddress.ip_network("100.64.0.0/10")

_ANY_V4 = ipaddress.ip_address("0.0.0.0")

# RFC 6052 Well-Known Prefix for NAT64. The low 32 bits carry the IPv4 address
# the translator will contact; that destination is judged under strict policy.
# Network-specific prefixes (e.g. 64:ff9b:1::/48) are not decoded and stay
# rejected as reserved.
_NAT64_WELL_KNOWN_PREFIX_V6 = ipaddress.ip_network("64:ff9b::/96")

# Cloud metadata endpoints outside link-local (169.254.0.0/16, fe80::/10), which
# would otherwise pass the local-first checks when block_private=False.
_METADATA_IPS = frozenset({
    ipaddress.ip_address("100.100.100.200"),     # Alibaba, in shared space
    ipaddress.ip_address("168.63.129.16"),       # Azure WireServer, a public address
    ipaddress.ip_address("fd00:ec2::254"),       # AWS IMDS
    ipaddress.ip_address("fd00:ec2::23"),        # AWS EKS Pod Identity
    ipaddress.ip_address("fd20:ce::254"),        # Google Cloud
    ipaddress.ip_address("fd00:c1::a9fe:a9fe"),  # Oracle Cloud
})


def _nat64_well_known_embedded_ipv4(
    ip: ipaddress._BaseAddress,
) -> Optional[ipaddress.IPv4Address]:
    """Return the IPv4 target embedded in a ``64:ff9b::/96`` address, else None."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    if ip not in _NAT64_WELL_KNOWN_PREFIX_V6:
        return None
    return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)


def _default_resolver(host: str) -> List[str]:
    """Resolve a hostname to the list of IP strings it maps to (A + AAAA)."""
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def _classify(ip: ipaddress._BaseAddress, *, block_private: bool) -> Optional[str]:
    """Return a rejection reason for an IP, or None if it is allowed."""
    # IPv4-mapped IPv6 (e.g. ::ffff:169.254.169.254) — judge the embedded v4.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    elif isinstance(ip, ipaddress.IPv6Address):
        # 6to4 (2002::/16) embeds an IPv4 destination; judge it strictly so a
        # transition address cannot tunnel into private, shared or metadata space.
        if ip.sixtofour is not None:
            reason = _classify(ip.sixtofour, block_private=True)
            if reason:
                return f"6to4 translated destination blocked: {reason}"
            if block_private:
                return f"IPv6 transition address blocked: {ip}"
            return None
        # Teredo (2001::/32) embeds (server_v4, client_v4); reject if either is
        # non-public.
        if ip.teredo is not None:
            for embedded in ip.teredo:
                reason = _classify(embedded, block_private=True)
                if reason:
                    return f"Teredo translated destination blocked: {reason}"
            if block_private:
                return f"IPv6 transition address blocked: {ip}"
            return None
        translated = _nat64_well_known_embedded_ipv4(ip)
        if translated is not None:
            reason = _classify(translated, block_private=True)
            if reason:
                return f"NAT64 translated destination blocked: {reason}"
            return None
    if ip in _METADATA_IPS:
        return f"metadata endpoint blocked: {ip}"
    if ip.is_link_local:
        return f"link-local address blocked (SSRF metadata risk): {ip}"
    # IPv6 loopback is also reserved; its policy must match IPv4 loopback. So must
    # 0.0.0.0: model servers print it as their address and it connects to loopback.
    if ip.is_loopback or ip == _ANY_V4:
        if block_private:
            return f"private/shared/loopback address blocked: {ip}"
        return None
    if ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return f"disallowed address: {ip}"
    if block_private and (
        ip.is_private
        or (isinstance(ip, ipaddress.IPv4Address) and ip in _SHARED_ADDRESS_SPACE_V4)
        # fec0::/10, retired for ULA. CPython calls it neither private nor global.
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
    ):
        return f"private/shared/loopback address blocked: {ip}"
    return None


# Judges one address: a rejection reason, or None when it may be contacted.
AddressJudge = Callable[[ipaddress._BaseAddress], Optional[str]]


def _vet_addresses(
    raw_ips, *, block_private: bool, judge: Optional[AddressJudge] = None
) -> Tuple[List[str], str]:
    """Judge a name's resolved addresses. Returns ``(usable, reason)``.

    One blocked address rejects the whole answer, so ``usable`` is empty when
    ``reason`` is set. The exception is an IPv6 link-local answer beside a usable
    one under the local-first policy: mDNS names (``nas.local`` on macOS) always
    carry one, so it is skipped rather than allowed to block the LAN address.
    """
    skip_link_local = judge is None and not block_private
    if judge is None:
        judge = lambda ip: _classify(ip, block_private=block_private)
    usable: List[str] = []
    skipped = ""
    for raw in raw_ips or []:
        if not isinstance(raw, str):
            continue
        addr = raw.split("%")[0]  # strip IPv6 zone id
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        reason = judge(ip)
        if reason:
            if (
                skip_link_local
                and isinstance(ip, ipaddress.IPv6Address)
                and ip.ipv4_mapped is None
                and ip.is_link_local
            ):
                skipped = skipped or reason
                continue
            return [], reason
        if addr not in usable:
            usable.append(addr)
    if usable:
        return usable, ""
    return [], skipped or "host does not resolve to an IP"


def check_outbound_url(
    url: str,
    *,
    block_private: bool = False,
    resolver: Optional[Callable[[str], List[str]]] = None,
) -> Tuple[bool, str]:
    """Validate a user-supplied outbound URL.

    Returns ``(ok, reason)``. ``ok`` is True only when the URL is safe to fetch.
    ``resolver`` is injectable so callers/tests can avoid real DNS.
    """
    if not isinstance(url, str):
        return False, "URL must be a string"
    if not url or not url.strip():
        return False, "URL is required"
    try:
        parsed = urlparse(url.strip())
    except Exception as e:  # pragma: no cover - urlparse is very tolerant
        return False, f"unparseable URL: {e}"

    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False, f"scheme must be http or https, got '{parsed.scheme or '(none)'}'"
    host = parsed.hostname
    if not host:
        return False, "URL has no host"

    resolve = resolver or _default_resolver
    try:
        raw_ips = resolve(host)
    except Exception as e:
        return False, f"host does not resolve: {e}"
    if not raw_ips:
        return False, "host does not resolve"

    _usable, reason = _vet_addresses(raw_ips, block_private=block_private)
    return (False, reason) if reason else (True, "ok")


def check_outbound_host(
    host: str,
    *,
    block_private: bool = False,
    resolver: Optional[Callable[[str], List[str]]] = None,
) -> Tuple[bool, str]:
    """``check_outbound_url`` for a bare hostname or IP (mail servers)."""
    if not isinstance(host, str) or not host.strip():
        return False, "host is required"
    host = host.strip()
    if any(ch.isspace() or ch in "/\\@?#" for ch in host):
        return False, "host must be a bare hostname or IP address"
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        raw_ips = (resolver or _default_resolver)(bare)
    except Exception as e:
        return False, f"host does not resolve: {e}"
    _usable, reason = _vet_addresses(raw_ips, block_private=block_private)
    return (False, reason) if reason else (True, "ok")


# ---------------------------------------------------------------------------
# Connect-time pinning
# ---------------------------------------------------------------------------

class OutboundAddressBlocked(PermissionError):
    """The host resolves to an address the outbound policy does not allow."""


class ResponseTooLarge(httpx.RequestError):
    """The response body is larger than the caller's ``max_bytes``."""


def _vet_infos(
    host: str, infos, *, block_private: bool, judge: Optional[AddressJudge] = None
) -> List[str]:
    usable, reason = _vet_addresses(
        [info[4][0] for info in infos], block_private=block_private, judge=judge
    )
    if not usable:
        raise OutboundAddressBlocked(f"Blocked outbound connection to {host}: {reason}")
    return usable


def _attempt_timeouts(addresses: List[str], timeout: Optional[float]) -> Iterator[Tuple[str, Optional[float]]]:
    """Share one connect timeout between the addresses, so a dead IPv6 route
    cannot use up the time the IPv4 address needs."""
    deadline = None if timeout is None else time.monotonic() + timeout
    for i, address in enumerate(addresses):
        if deadline is None:
            yield address, None
        else:
            left = max(deadline - time.monotonic(), 0.001)
            yield address, left / (len(addresses) - i)


def connect_outbound_tcp(
    host: str,
    port: int,
    *,
    timeout: Optional[float] = None,
    source_address=None,
    block_private: bool = False,
) -> socket.socket:
    """``socket.create_connection`` under the outbound policy, for raw TCP
    clients (IMAP/SMTP). TLS callers wrap the socket with ``server_hostname=host``
    as usual, so certificate checks are unchanged."""
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    infos = socket.getaddrinfo(bare, port, 0, socket.SOCK_STREAM)
    error: Optional[OSError] = None
    for address, left in _attempt_timeouts(_vet_infos(host, infos, block_private=block_private), timeout):
        try:
            sock = socket.create_connection((address, port), left, source_address)
        except OSError as exc:
            error = exc
            continue
        sock.settimeout(timeout)
        return sock
    raise error  # _vet_infos never returns an empty list


class _PinnedBackend(httpcore.SyncBackend):
    def __init__(self, vet: Callable[..., List[str]]) -> None:
        self._vet = vet

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
            addresses = self._vet(host, infos)
        except OSError as exc:  # includes OutboundAddressBlocked
            raise httpcore.ConnectError(str(exc)) from exc
        error = None
        for address, left in _attempt_timeouts(addresses, timeout):
            try:
                return super().connect_tcp(address, port, left, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("Unix sockets are not allowed here")


class _AsyncPinnedBackend(httpcore.AnyIOBackend):
    def __init__(self, vet: Callable[..., List[str]]) -> None:
        self._vet = vet

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        import anyio

        started = time.monotonic()
        try:
            with anyio.fail_after(timeout):  # a slow lookup counts as connecting
                infos = await anyio.to_thread.run_sync(
                    lambda: socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM),
                    abandon_on_cancel=True,
                )
            addresses = self._vet(host, infos)
        except TimeoutError as exc:  # also an OSError, so it comes first
            raise httpcore.ConnectTimeout("DNS lookup timed out") from exc
        except OSError as exc:  # includes OutboundAddressBlocked
            raise httpcore.ConnectError(str(exc)) from exc
        if timeout is not None:
            timeout -= time.monotonic() - started
        error = None
        for address, left in _attempt_timeouts(addresses, timeout):
            try:
                return await super().connect_tcp(address, port, left, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("Unix sockets are not allowed here")


def _operator_proxy(url: httpx.URL) -> Optional[str]:
    """The proxy the operator's environment sets for ``url``, if any."""
    proxies = urllib.request.getproxies()
    proxy = proxies.get(url.scheme) or proxies.get("all")
    if not proxy or urllib.request.proxy_bypass(url.host):
        return None
    return proxy if "://" in proxy else f"http://{proxy}"


_DECODE_CHUNK = 64 * 1024


class _BodyLimit:
    """Decode a response body in small steps and stop at ``max_bytes``.

    Decoding happens here, not in httpx, because httpx inflates a whole network
    chunk at once: a few KB of gzip can become gigabytes in memory first.
    """

    def __init__(self, encoding: str, max_bytes: int) -> None:
        if encoding not in ("", "identity", "gzip", "x-gzip", "deflate"):
            raise httpx.DecodingError(f"Unsupported response encoding: {encoding}")
        self._gzip = "gzip" in encoding
        self._decoder = None
        if self._gzip:
            self._decoder = zlib.decompressobj(zlib.MAX_WBITS | 16)
        elif encoding == "deflate":
            self._decoder = zlib.decompressobj()
        self._head = b""
        self._started = False
        self._done = False
        self._max = max_bytes
        self._raw = self._decoded = 0

    def _count(self, raw: int = 0, decoded: int = 0) -> None:
        self._raw += raw
        self._decoded += decoded
        if self._raw > self._max or self._decoded > self._max:
            raise ResponseTooLarge(f"response body is over the {self._max:,}-byte limit")

    def feed(self, chunk: bytes) -> Iterator[bytes]:
        if self._decoder is None:
            self._count(decoded=len(chunk))
            yield chunk
            return
        self._count(raw=len(chunk))
        if not self._started:
            chunk = self._head + chunk
            if len(chunk) < 2:  # too short to tell a zlib header from raw deflate
                self._head = chunk
                return
        while not self._done:
            if self._decoder.eof:
                # Another gzip member may follow. Anything else after the end is
                # padding, which httpx ignores too.
                if not (self._gzip and chunk[:2] in (b"\x1f", b"\x1f\x8b")):
                    self._done = True
                    return
                self._decoder = zlib.decompressobj(zlib.MAX_WBITS | 16)
            try:
                data = self._decoder.decompress(chunk, _DECODE_CHUNK)
            except zlib.error as exc:
                if self._gzip or self._started:
                    raise httpx.DecodingError(f"Invalid compressed response: {exc}") from exc
                # Some servers send raw deflate without the zlib wrapper.
                self._started = True
                self._decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                continue
            self._started = True
            chunk = self._decoder.unused_data if self._decoder.eof else self._decoder.unconsumed_tail
            if data:
                self._count(decoded=len(data))
                yield data
            if not chunk and (self._decoder.eof or len(data) < _DECODE_CHUNK):
                return


class _LimitedStream(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, stream, limit: _BodyLimit) -> None:
        self._stream = stream
        self._limit = limit

    def __iter__(self):
        for chunk in self._stream:
            yield from self._limit.feed(chunk)

    async def __aiter__(self):
        async for chunk in self._stream:
            for piece in self._limit.feed(chunk):
                yield piece

    def close(self) -> None:
        self._stream.close()

    async def aclose(self) -> None:
        await self._stream.aclose()


def _limit_response(response: httpx.Response, max_bytes: int) -> httpx.Response:
    encoding = response.headers.get("content-encoding", "").strip().lower()
    headers = response.headers.copy()
    if encoding not in ("", "identity"):
        # The body handed on is already decoded, so neither header describes it.
        headers.pop("content-encoding", None)
        headers.pop("content-length", None)
    declared = headers.get("content-length", "")
    if declared.isdigit() and int(declared) > max_bytes:
        raise ResponseTooLarge(
            f"response body is {int(declared):,} bytes, over the {max_bytes:,}-byte limit"
        )
    return httpx.Response(
        status_code=response.status_code,
        headers=headers,
        stream=_LimitedStream(response.stream, _BodyLimit(encoding, max_bytes)),
        extensions=response.extensions,
    )


class _PinnedOptions:
    """Set-up shared by the sync and async transports."""

    def _configure(self, block_private, judge, verify, max_bytes, trust_env, limits) -> dict:
        self._vet = partial(_vet_infos, block_private=bool(block_private), judge=judge)
        self._local_first = judge is None and not block_private
        self._max_bytes = max_bytes
        self._trust_env = trust_env
        self._proxied = {}
        limits = limits or httpx.Limits(max_connections=100, max_keepalive_connections=20)
        # verify=True means what it means for a default httpx client: certifi, or
        # the operator's SSL_CERT_FILE / SSL_CERT_DIR.
        self._route_options = {
            "verify": httpx.create_ssl_context(verify=verify, trust_env=True),
            "limits": limits,
        }
        return {
            "ssl_context": self._route_options["verify"],
            "max_connections": limits.max_connections,
            "max_keepalive_connections": limits.max_keepalive_connections,
            "keepalive_expiry": limits.keepalive_expiry,
        }

    def _proxy_for(self, url: httpx.URL) -> Optional[str]:
        return _operator_proxy(url) if self._trust_env else None

    def _check_proxied(self, url: httpx.URL) -> None:
        """Behind an operator's proxy the proxy does the connecting, so the
        address cannot be pinned. The name is still judged first."""
        try:
            infos = socket.getaddrinfo(url.host, url.port, 0, socket.SOCK_STREAM)
        except socket.gaierror as exc:
            # Some networks only resolve names at the proxy. Allow that where LAN
            # addresses are allowed too, except for the metadata service's names.
            if self._local_first and not url.host.lower().rstrip(".").startswith("metadata"):
                return
            raise httpx.ConnectError(str(exc)) from exc
        try:
            self._vet(url.host, infos)
        except OSError as exc:
            raise httpx.ConnectError(str(exc)) from exc

    def _prepare(self, request: httpx.Request) -> None:
        if self._max_bytes is not None:
            request.headers["Accept-Encoding"] = "gzip, deflate"


class PinnedTransport(_PinnedOptions, httpx.HTTPTransport):
    """httpx transport that connects only to addresses it has just judged.

    ``block_private`` also refuses loopback, LAN and shared addresses; ``judge``
    replaces the policy for callers that have their own.
    ``max_bytes`` bounds the decoded body for callers that buffer it. A refused
    address raises ``httpx.ConnectError``, an oversized body ``ResponseTooLarge``;
    both are ``httpx.RequestError``. HTTP(S)_PROXY / NO_PROXY keep working as with
    a plain httpx client unless ``trust_env`` is False.
    """

    def __init__(self, *, block_private=False, judge: Optional[AddressJudge] = None,
                 verify=True, max_bytes: Optional[int] = None, trust_env: bool = True,
                 limits: Optional[httpx.Limits] = None) -> None:
        options = self._configure(block_private, judge, verify, max_bytes, trust_env, limits)
        super().__init__(**self._route_options)
        if not isinstance(getattr(self, "_pool", None), httpcore.ConnectionPool):
            raise RuntimeError("this httpx version cannot be pinned")  # never run unpinned
        self._pool = httpcore.ConnectionPool(
            network_backend=_PinnedBackend(self._vet), **options
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self._prepare(request)
        proxy = self._proxy_for(request.url)
        if proxy is None:
            response = super().handle_request(request)
        else:
            self._check_proxied(request.url)
            if proxy not in self._proxied:
                self._proxied[proxy] = httpx.HTTPTransport(proxy=proxy, **self._route_options)
            response = self._proxied[proxy].handle_request(request)
        if self._max_bytes is None:
            return response
        try:
            return _limit_response(response, self._max_bytes)
        except Exception:
            response.close()
            raise

    def close(self) -> None:
        for transport in self._proxied.values():
            transport.close()
        super().close()


class AsyncPinnedTransport(_PinnedOptions, httpx.AsyncHTTPTransport):
    """Async version of ``PinnedTransport``."""

    def __init__(self, *, block_private=False, judge: Optional[AddressJudge] = None,
                 verify=True, max_bytes: Optional[int] = None, trust_env: bool = True,
                 limits: Optional[httpx.Limits] = None) -> None:
        options = self._configure(block_private, judge, verify, max_bytes, trust_env, limits)
        super().__init__(**self._route_options)
        if not isinstance(getattr(self, "_pool", None), httpcore.AsyncConnectionPool):
            raise RuntimeError("this httpx version cannot be pinned")  # never run unpinned
        self._pool = httpcore.AsyncConnectionPool(
            network_backend=_AsyncPinnedBackend(self._vet), **options
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._prepare(request)
        proxy = self._proxy_for(request.url)
        if proxy is None:
            response = await super().handle_async_request(request)
        else:
            import anyio

            await anyio.to_thread.run_sync(self._check_proxied, request.url)
            if proxy not in self._proxied:
                self._proxied[proxy] = httpx.AsyncHTTPTransport(proxy=proxy, **self._route_options)
            response = await self._proxied[proxy].handle_async_request(request)
        if self._max_bytes is None:
            return response
        try:
            return _limit_response(response, self._max_bytes)
        except Exception:
            await response.aclose()
            raise

    async def aclose(self) -> None:
        for transport in self._proxied.values():
            await transport.aclose()
        await super().aclose()


def env_blocks_private(name: str) -> bool:
    """True when the operator's lockdown switch ``name`` is on."""
    return os.getenv(name, "false").strip().lower() == "true"


def safe_request(method: str, url, *, block_private: bool = False,
                 judge: Optional[AddressJudge] = None, verify=True,
                 max_bytes: Optional[int] = None, follow_redirects: bool = False,
                 **kwargs) -> httpx.Response:
    """``httpx.request`` over a ``PinnedTransport``."""
    transport = PinnedTransport(
        block_private=block_private, judge=judge, verify=verify, max_bytes=max_bytes
    )
    with httpx.Client(transport=transport, follow_redirects=follow_redirects) as client:
        return client.request(method, url, **kwargs)


def safe_get(url, **kwargs) -> httpx.Response:
    return safe_request("GET", url, **kwargs)


def safe_post(url, **kwargs) -> httpx.Response:
    return safe_request("POST", url, **kwargs)


# --- Model and image endpoints ---
#
# These hosts are configured by the operator, so loopback, LAN and Tailscale
# servers are the normal case and stay allowed. MODELENDPOINT_BLOCK_PRIVATE_IPS
# and IMAGE_BLOCK_PRIVATE_IPS lock them down.

_public_models_only: ContextVar[bool] = ContextVar("public_models_only", default=False)


@contextmanager
def public_models_only(active: bool = True):
    """Hold model calls made inside the block to public addresses. For endpoint
    URLs that came from an API token instead of the operator."""
    token = _public_models_only.set(active)
    try:
        yield
    finally:
        _public_models_only.reset(token)


def model_block_private() -> bool:
    return _public_models_only.get() or env_blocks_private("MODELENDPOINT_BLOCK_PRIVATE_IPS")


def model_get(url, **kwargs) -> httpx.Response:
    return safe_get(url, block_private=model_block_private(), **kwargs)


def model_post(url, **kwargs) -> httpx.Response:
    return safe_post(url, block_private=model_block_private(), **kwargs)


def image_http_client(*, timeout, model_endpoint: bool = False) -> httpx.AsyncClient:
    """Client for an image API (``model_endpoint``) or for the image it points at."""
    block_private = env_blocks_private("IMAGE_BLOCK_PRIVATE_IPS")
    if model_endpoint:
        block_private = block_private or model_block_private()
    return httpx.AsyncClient(
        timeout=timeout,
        transport=AsyncPinnedTransport(block_private=block_private, max_bytes=100 * 1024 * 1024),
    )
