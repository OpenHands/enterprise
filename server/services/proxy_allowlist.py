"""Matching proxied URLs against the allowlist (OHE-4336).

Where the app server proxies a request to a URL a user supplied, it connects
only when the URL matches an enabled row of ``proxy_allowlist`` for that
feature's purpose. A feature that proxies calls ``ensure_proxy_url_allowed``
with its purpose, after adding the purpose to ``KNOWN_PURPOSES``. Matching compares the parsed parts of the URL, never
the raw string, so ``https://mcp.example.com@evil.test/`` and
``https://mcp.example.com.evil.test/`` do not match ``mcp.example.com``.

A URL is rejected outright, before any comparison, when parsers could disagree
about where its host or path is: user info, backslashes, control characters,
percent-encoded hosts, encoded slashes and dot segments.

Rules:
- the scheme and the port must equal the row's (the default port of the scheme
  when the URL names none);
- the host equals the row's host, or, for a ``*.suffix`` row, is exactly one
  label under ``suffix``. A wildcard needs at least two labels after the ``*.``
  and is for a domain the vendor fully controls, never a shared platform;
- the path equals the row's path prefix or continues it at a ``/``.
"""

from __future__ import annotations

import ipaddress
import re
import time
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from openhands.app_server.mcp.ssrf_guard import guard_disabled
from storage.proxy_allowlist_store import ProxyAllowlistStore

DEFAULT_PORTS = {'http': 80, 'https': 443}
CACHE_TTL_SECONDS = 30.0

PURPOSE_MCP = 'mcp'
# Every feature that proxies to a user-supplied URL has one entry here; the
# admin API refuses a row for any other purpose.
KNOWN_PURPOSES = (PURPOSE_MCP,)

_LABEL = re.compile(r'^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$')
_FORBIDDEN_URL_CHARS = re.compile(r'[\x00-\x20\x7f\\]')
_ENCODED_SEPARATOR = re.compile(r'%(2f|5c)', re.IGNORECASE)


class InvalidProxyUrlError(ValueError):
    """The URL, or an allowlist field, is not one we can match safely."""


class ProxyUrlNotAllowedError(Exception):
    pass


@dataclass(frozen=True)
class NormalizedUrl:
    scheme: str
    host: str
    port: int
    path: str


@dataclass(frozen=True)
class AllowlistRule:
    scheme: str
    host_pattern: str
    port: int
    path_prefix: str


def normalize_host(host: str) -> str:
    host = host.strip().lower().rstrip('.')
    if not host:
        raise InvalidProxyUrlError('Host is empty.')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return host
    try:
        ascii_host = host.encode('idna').decode('ascii')
    except UnicodeError as exc:
        raise InvalidProxyUrlError(f'Host {host!r} is not a valid name.') from exc
    labels = ascii_host.split('.')
    # A numeric last label is never a real top-level domain, but resolvers read
    # hosts like 127.1 or 2130706433 as IPv4 addresses.
    if (
        len(ascii_host) > 253
        or not all(_LABEL.match(label) for label in labels)
        or labels[-1].isdigit()
    ):
        raise InvalidProxyUrlError(f'Host {host!r} is not a valid name.')
    return ascii_host


def normalize_host_pattern(pattern: str) -> str:
    pattern = pattern.strip()
    if not pattern.startswith('*.'):
        return normalize_host(pattern)
    suffix = normalize_host(pattern[2:])
    if len(suffix.split('.')) < 2:
        raise InvalidProxyUrlError(
            'A wildcard needs a domain under it, such as *.mcp.example.com.'
        )
    try:
        ipaddress.ip_address(suffix)
    except ValueError:
        return f'*.{suffix}'
    raise InvalidProxyUrlError('A wildcard cannot be used with an IP address.')


def _path_segments(path: str) -> list[str]:
    if _ENCODED_SEPARATOR.search(path):
        raise InvalidProxyUrlError('Path contains an encoded slash.')
    decoded = unquote(path)
    if _FORBIDDEN_URL_CHARS.search(decoded):
        raise InvalidProxyUrlError('Path contains a control character or backslash.')
    segments = decoded.split('/')
    if any(segment in ('.', '..') for segment in segments):
        raise InvalidProxyUrlError('Path contains a dot segment.')
    return segments


def normalize_path_prefix(prefix: str) -> str:
    prefix = prefix.strip() or '/'
    if not prefix.startswith('/') or '?' in prefix or '#' in prefix:
        raise InvalidProxyUrlError('Path must start with / and have no query.')
    _path_segments(prefix)
    return prefix if prefix == '/' else prefix.rstrip('/')


def normalize_purpose(purpose: str) -> str:
    purpose = purpose.strip().lower()
    if purpose not in KNOWN_PURPOSES:
        raise InvalidProxyUrlError(
            f'Purpose must be one of: {", ".join(KNOWN_PURPOSES)}.'
        )
    return purpose


def normalize_scheme(scheme: str) -> str:
    scheme = scheme.strip().lower()
    if scheme not in DEFAULT_PORTS:
        raise InvalidProxyUrlError('Scheme must be http or https.')
    return scheme


def normalize_url(url: str) -> NormalizedUrl:
    if _FORBIDDEN_URL_CHARS.search(url):
        raise InvalidProxyUrlError(
            'URL contains a space, control character or backslash.'
        )
    try:
        parts = urlsplit(url)
        port = parts.port
        hostname = parts.hostname
    except ValueError as exc:
        raise InvalidProxyUrlError('URL is not valid.') from exc
    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS or not hostname:
        raise InvalidProxyUrlError(
            'URL must be an http:// or https:// URL with a host.'
        )
    if '@' in parts.netloc:
        raise InvalidProxyUrlError('URL must not contain user info.')
    if '%' in hostname:
        raise InvalidProxyUrlError('Host must not be percent-encoded.')
    if port == 0:
        raise InvalidProxyUrlError('URL port is not valid.')
    _path_segments(parts.path)
    return NormalizedUrl(
        scheme=scheme,
        host=normalize_host(hostname),
        port=port or DEFAULT_PORTS[scheme],
        path=parts.path or '/',
    )


def _host_matches(pattern: str, host: str) -> bool:
    if not pattern.startswith('*.'):
        return host == pattern
    suffix = pattern[1:]
    label = host[: -len(suffix)]
    return host.endswith(suffix) and bool(label) and '.' not in label


def _path_matches(prefix: str, path: str) -> bool:
    return prefix == '/' or path == prefix or path.startswith(prefix + '/')


def rule_matches(rule: AllowlistRule, url: NormalizedUrl) -> bool:
    return (
        rule.scheme == url.scheme
        and rule.port == url.port
        and _host_matches(rule.host_pattern, url.host)
        and _path_matches(rule.path_prefix, url.path)
    )


_cache: tuple[float, dict[str, tuple[AllowlistRule, ...]]] | None = None


def invalidate_allowlist_cache() -> None:
    global _cache
    _cache = None


async def _enabled_rules(purpose: str) -> tuple[AllowlistRule, ...]:
    global _cache
    now = time.monotonic()
    if _cache is not None and now - _cache[0] < CACHE_TTL_SECONDS:
        return _cache[1].get(purpose, ())
    rules: dict[str, list[AllowlistRule]] = {}
    for entry in await ProxyAllowlistStore.list_enabled():
        rules.setdefault(entry.purpose, []).append(
            AllowlistRule(
                scheme=entry.scheme,
                host_pattern=entry.host_pattern,
                port=entry.port,
                path_prefix=entry.path_prefix,
            )
        )
    _cache = (now, {key: tuple(value) for key, value in rules.items()})
    return _cache[1].get(purpose, ())


def host_is_allowlisted(host: str, port: int, purpose: str) -> bool:
    """Whether an enabled row for ``purpose`` names this host and port.

    Synchronous and read-only: it uses the last loaded snapshot, however old,
    and answers ``False`` when there is none. The connection guard calls it from
    the probe's own event loop, where the database is out of reach; the route
    has just refreshed the snapshot by running ``ensure_proxy_url_allowed``.
    The scheme and path are not known at connect time and are not compared.
    """
    if _cache is None:
        return False
    try:
        normalized = normalize_host(host)
    except InvalidProxyUrlError:
        return False
    return any(
        rule.port == port and _host_matches(rule.host_pattern, normalized)
        for rule in _cache[1].get(purpose, ())
    )


async def ensure_proxy_url_allowed(url: str, purpose: str) -> None:
    """Raise unless ``url`` matches an enabled allowlist row for ``purpose``.

    ``InvalidProxyUrlError`` for a URL that cannot be matched safely at all,
    ``ProxyUrlNotAllowedError`` for a well-formed URL that no row covers.

    ``MCP_TEST_ALLOW_LOCAL_TARGETS=true`` (local development) skips the check,
    as it does the connection guard.
    """
    if guard_disabled():
        return
    normalized = normalize_url(url)
    for rule in await _enabled_rules(purpose):
        if rule_matches(rule, normalized):
            return
    raise ProxyUrlNotAllowedError(
        f'The app server may not connect to {normalized.host!r}: it is not on '
        f'the proxy allowlist for {purpose!r}. Ask a super admin to add it.'
    )
