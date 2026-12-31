"""Shared outbound-URL safety checks (SSRF guard).

Used by workflow ``http_get`` nodes, model provider calls, settings validation
and the built-in MCP demo server.  The guard rejects loopback, private,
link-local, reserved, multicast and unspecified addresses after DNS
resolution, and the guarded connection classes connect only to the addresses
that were checked (so a DNS rebinding between check and connect does not
bypass the check).
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import urllib.request
from contextvars import ContextVar
from urllib.parse import urlparse


class URLSafetyError(ValueError):
    """Base class for URLs rejected by the outbound network guard."""


class InvalidURLScheme(URLSafetyError):
    """URL is not a valid http(s) URL or violates the HTTPS-only policy."""


class UnresolvableURLHost(URLSafetyError):
    """The hostname did not resolve while checking the URL."""


class BlockedURLAddress(URLSafetyError):
    """The URL resolves to a local, private or otherwise non-public address."""


# Members of multi-user deployments only get public HTTPS model endpoints.
# The server sets this per request; owner/local single-user requests leave it off.
_public_only: ContextVar[bool] = ContextVar("qwq_outbound_public_only", default=False)

# Some proxy/VPN TUN clients (e.g. Clash) answer DNS with fake addresses in the
# benchmarking range 198.18.0.0/15 and route them to the real public host.  The
# project's LAN-address helper already skips this range for the same reason.
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_IPV4_TRANSLATED_PREFIX = ipaddress.ip_network("::ffff:0:0:0/96")


def set_public_only(enabled: bool):
    return _public_only.set(bool(enabled))


def reset_public_only(token) -> None:
    _public_only.reset(token)


def public_only() -> bool:
    return _public_only.get()


def _normalize_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return address.ipv4_mapped
        if address in _IPV4_TRANSLATED_PREFIX:
            return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return address


def _address_is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    address = _normalize_address(address)
    if isinstance(address, ipaddress.IPv4Address) and address in _FAKE_IP_NETWORK:
        return True
    return not (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def validate_public_url(url: str, *, https_only: bool = False, resolve: bool = True) -> str:
    """Validate that *url* targets a public address; raise URLSafetyError otherwise.

    ``resolve=False`` performs only syntactic checks (scheme, localhost names,
    literal IP addresses) without DNS lookups.
    """
    parsed = urlparse(url)
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise InvalidURLScheme("URL 格式无效") from exc
    if parsed.scheme not in ("http", "https") or not hostname:
        raise InvalidURLScheme("URL 必须是 http(s) 地址")
    if https_only and parsed.scheme != "https":
        raise InvalidURLScheme("仅允许 HTTPS 地址")
    host = hostname.strip().lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        raise BlockedURLAddress("不允许访问本机地址")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _address_is_public(literal):
            raise BlockedURLAddress("不允许访问内网、本机或保留地址")
        return url
    if not resolve:
        return url
    port = port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnresolvableURLHost(f"无法解析域名 {host}") from exc
    if not infos:
        raise UnresolvableURLHost(f"无法解析域名 {host}")
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if not _address_is_public(address):
            raise BlockedURLAddress("不允许访问内网、本机或保留地址")
    return url


def create_connection(
    address,
    timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address=None,
):
    """Like ``socket.create_connection`` but only connects to checked public addresses.

    Every address returned by ``getaddrinfo`` is validated up front; the socket
    then connects to one of those already-resolved addresses, so a DNS answer
    that changes between validation and connect cannot reach a private host.
    """
    host, port = address
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise OSError("getaddrinfo returns an empty list")
    for info in infos:
        try:
            resolved = ipaddress.ip_address(info[4][0])
        except ValueError as exc:
            raise BlockedURLAddress("无法识别的地址") from exc
        if not _address_is_public(resolved):
            raise BlockedURLAddress("不允许访问内网、本机或保留地址")
    last_error: OSError | None = None
    for af, socktype, proto, _canonname, sockaddr in infos:
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            if sock is not None:
                sock.close()
    raise last_error if last_error is not None else OSError("could not connect")


class _GuardedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = create_connection


class _GuardedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = create_connection


class _GuardedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_GuardedHTTPConnection, req)


class _GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_GuardedHTTPSConnection, req, context=self._context)


class PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect target so a public host cannot bounce to an internal one."""

    def __init__(self, *, https_only: bool = False):
        super().__init__()
        self._https_only = https_only

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_public_url(newurl, https_only=self._https_only)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def proxy_in_use(url: str) -> bool:
    """Return True when urllib would route *url* through a configured proxy."""
    proxies = urllib.request.getproxies()
    if not proxies:
        return False
    host = urlparse(url).hostname or ""
    try:
        return not urllib.request.proxy_bypass(host)
    except OSError:
        return True


def build_public_opener(
    *,
    context=None,
    https_only: bool = False,
    proxies: bool = True,
    guard_connection: bool = True,
):
    """Build a urllib opener that validates URLs, redirects and (optionally) connections.

    Connection pinning is skipped when a proxy applies: the connection goes to
    the (trusted, operator-configured) proxy and the proxy resolves the target
    host itself, so validating/pinning the local DNS answer would be wrong
    (and would block local proxies such as 127.0.0.1:1082).
    """
    handlers: list = [PublicRedirectHandler(https_only=https_only)]
    if guard_connection:
        handlers.extend(
            [_GuardedHTTPHandler(), _GuardedHTTPSHandler(context=context)]
        )
    else:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    if not proxies:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def public_opener_for(
    url: str,
    *,
    context=None,
    https_only: bool = False,
    proxies: bool = True,
):
    """Public opener for *url* that pins connections only when no proxy applies."""
    return build_public_opener(
        context=context,
        https_only=https_only,
        proxies=proxies,
        # Without a ProxyHandler in the opener there is no proxy hop, so the
        # connection guard must stay on regardless of ambient proxy settings.
        guard_connection=True if not proxies else not proxy_in_use(url),
    )
