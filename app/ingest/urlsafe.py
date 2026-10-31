"""Decide whether a user-supplied URL may be fetched by this server (SSRF defence).

A link is only fetched if it is http(s) on a normal port, has no embedded credentials, and EVERY address its host
resolves to is a public one. Private, loopback, link-local (cloud metadata is 169.254.169.254), carrier-grade NAT,
multicast and reserved ranges are refused. Call `check_url` again for every redirect hop."""
import ipaddress
import socket
from urllib.parse import urlsplit

from app.errors import ErrorCode, PipelineError

PORTS = {None, 80, 443}
BAD_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home.arpa")


def _resolve(host: str) -> list[str]:
    try:
        return list({info[4][0] for info in socket.getaddrinfo(host, None)})
    except socket.gaierror:
        return []


def is_blocked_ip(text: str) -> bool:
    ip = ipaddress.ip_address(text.split("%")[0])  # drop an IPv6 zone id
    if ip.version == 6 and ip.ipv4_mapped:  # ::ffff:127.0.0.1 is just 127.0.0.1
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast


def _refuse(why: str) -> PipelineError:
    return PipelineError(ErrorCode.LINK_BLOCKED, why)


def check_url(url: str) -> str:
    """Return the URL if it is safe to fetch, else raise PipelineError(LINK_BLOCKED)."""
    if len(url) > 2000 or any(c in url for c in "\r\n\t "):
        raise _refuse("malformed url")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    try:
        port = parts.port
    except ValueError:
        raise _refuse("bad port") from None
    if parts.scheme not in ("http", "https") or not host:
        raise _refuse("only http and https links are allowed")
    if parts.username or parts.password:
        raise _refuse("credentials in url")
    if port not in PORTS:
        raise _refuse(f"port {port} not allowed")
    if host == "localhost" or host.endswith(BAD_SUFFIXES):
        raise _refuse("internal host name")
    addresses = _resolve(host)
    if not addresses:
        raise _refuse("host does not resolve")
    # ponytail: the check and the later connection resolve DNS separately, so a hostile DNS server could
    # answer differently the second time (rebinding). Pin the connection to the checked IP if that matters.
    if any(is_blocked_ip(a) for a in addresses):
        raise _refuse("host resolves to a non-public address")
    return url
