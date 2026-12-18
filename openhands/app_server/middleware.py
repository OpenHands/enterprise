import asyncio
import logging
import os
import re
from collections import OrderedDict
from datetime import datetime, timedelta
from urllib.parse import urlparse

from fastapi import Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request as StarletteRequest
from starlette.responses import Response
from starlette.types import ASGIApp

from openhands.app_server.config import get_global_config

_RESUME_RE = re.compile(r'^/api/v1/sandboxes/[^/]+/resume/?$')


# OHE-2815: default Content-Security-Policy. Enforced by the browser.
# `unsafe-inline` is kept on script-src/style-src because React Router's
# SPA bootstrap emits inline <script>/<style> blocks; tightening to
# nonces or static hashes is a follow-up. PostHog hosts:
#   - us.i.posthog.com         — event ingest (fetch / xhr)
#   - us-assets.i.posthog.com  — SDK scripts, exception-autocapture,
#                                web-vitals, recorder, surveys, tracing-headers
_DEFAULT_CSP_DIRECTIVES: dict[str, str] = {
    'default-src': "'self'",
    'script-src': "'self' 'unsafe-inline' https://us-assets.i.posthog.com",
    'style-src': "'self' 'unsafe-inline' https://fonts.googleapis.com",
    'font-src': "'self' https://fonts.gstatic.com data:",
    'img-src': "'self' data: blob: https:",
    'connect-src': "'self' ws: wss: https://us.i.posthog.com https://us-assets.i.posthog.com {runtime_hosts}",
    'frame-src': "'self' {runtime_hosts}",
    'frame-ancestors': "'self'",
    'object-src': "'none'",
    'base-uri': "'self'",
    'form-action': "'self'",
    'worker-src': "'self' blob:",
}

# Path prefixes that are exempt from the *default* CSP. FastAPI's
# /docs (Swagger UI) and /redoc (ReDoc) serve HTML that pulls its
# CSS and JS from cdn.jsdelivr.net, which the default policy does
# not allowlist — the browser would block the docs page entirely.
# The override (``CONTENT_SECURITY_POLICY`` env var) still applies
# to these paths, so operators can opt back in to a strict policy
# if they want to lock the docs down.
_DEFAULT_CSP_SKIP_PATH_PREFIXES: tuple[str, ...] = ('/docs', '/redoc')


def _build_csp(directives: dict[str, str]) -> str:
    """Render a directive map as a CSP header value, dropping empty entries."""
    parts: list[str] = []
    for name, value in directives.items():
        if value == '' or value is None:
            continue
        parts.append(f'{name} {value}')
    return '; '.join(parts)


def _runtime_hosts_from_web_host() -> str:
    """Derive the runtime-host wildcard entry from ``WEB_HOST``.

    ``WEB_HOST`` is the deployment's bare hostname for the public app (see
    ``get_default_web_url`` and ``web_client_deployment_mode.get_deployment_mode``).
    In staging it's ``staging.all-hands.dev``; in prod it's
    ``app.all-hands.dev``; in self-hosted it's the customer apex such as
    ``openhands.example.com``.

    The runtime, however, lives on a *sibling* subdomain tree: in staging
    that's ``<sandbox>.staging-runtime.all-hands.dev`` and
    ``vscode-<sandbox>.staging-runtime.all-hands.dev``. A wildcard built
    directly off ``WEB_HOST`` (e.g. ``*.staging.all-hands.dev``) misses
    those siblings, so we instead drop the leftmost DNS label and wildcard
    the registrable domain (eTLD+1):

        ``staging.all-hands.dev``  -> ``https://*.all-hands.dev``
        ``app.all-hands.dev``      -> ``https://*.all-hands.dev``
        ``openhands.example.com``  -> ``https://*.example.com``
        ``app.example.co.uk``      -> ``https://*.example.co.uk``

    A CSP3 ``*.host`` source matches the host itself and any number of
    subdomains, so one entry covers both the API calls
    (``<sandbox>.<sibling>.<registrable>``) and the VS Code iframe
    (``vscode-<sandbox>.<sibling>.<registrable>``).

    Returns ``http://localhost:* http://127.0.0.1:*`` when ``WEB_HOST`` is
    ``localhost``: local sandboxes are published on random ports of the
    Docker host, and ``'self'`` only matches the app's own port.

    Returns an empty string when ``WEB_HOST`` is unset or any other
    single-label host, where the wildcard would either be invalid or too
    broad.
    """
    web_host = os.getenv('WEB_HOST', '').strip().rstrip('/')
    if not web_host:
        return ''
    # Tolerate schemes accidentally set in WEB_HOST (some operators set
    # `https://app.all-hands.dev`); strip them so we don't end up with
    # `https://https://*.host`.
    for prefix in ('https://', 'http://'):
        if web_host.startswith(prefix):
            web_host = web_host[len(prefix) :]
            break
    # Strip port (e.g. `localhost:3000`) so the dot-split below is sane.
    if ':' in web_host:
        web_host = web_host.split(':', 1)[0]
    if web_host == 'localhost':
        return 'http://localhost:* http://127.0.0.1:*'
    parts = web_host.split('.')
    if len(parts) < 2:
        # Single-label host (`localhost`, `nginx`, ...); no registrable
        # domain we can wildcard without becoming `*` itself.
        return ''
    registrable = '.'.join(parts[1:])
    return f'https://*.{registrable}'


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Adds browser security headers to every HTTP response.

    OHE-2815: emits ``Content-Security-Policy`` (enforce mode) plus the
    companion headers ``X-Content-Type-Options``, ``Referrer-Policy``,
    ``Permissions-Policy`` and ``X-Frame-Options`` on every response.
    HSTS is intentionally left to the edge proxy.

    The default CSP is **skipped** for paths under ``/docs`` (Swagger UI)
    and ``/redoc`` (ReDoc): FastAPI serves HTML there that loads its CSS
    and JS from ``cdn.jsdelivr.net``, which the default policy does not
    allowlist. The companion security headers are still set on those
    paths — only the CSP itself is omitted.

    Set ``CONTENT_SECURITY_POLICY`` to override the default policy string
    wholesale (use to relax directives in an emergency without a code
    change, or to opt back in to a strict policy on the docs paths). Set
    it to an empty string to disable CSP entirely.
    """

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    def _policy(self) -> tuple[str, bool]:
        """Return ``(policy, is_override)``.

        ``is_override`` is ``True`` when the policy came from the
        ``CONTENT_SECURITY_POLICY`` env var (including an explicit empty
        value, which signals "disable CSP"). ``False`` means the policy
        was built from ``_DEFAULT_CSP_DIRECTIVES`` and is subject to the
        docs-path skip.
        """
        override = os.getenv('CONTENT_SECURITY_POLICY')
        if override is not None:
            return override.strip(), True

        runtime_hosts = _runtime_hosts_from_web_host()
        directives = {
            name: value.format(runtime_hosts=runtime_hosts).strip()
            for name, value in _DEFAULT_CSP_DIRECTIVES.items()
        }
        return _build_csp(directives), False

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        headers = response.headers

        # OHE-2815: enforce-mode CSP. Override at runtime via the
        # CONTENT_SECURITY_POLICY env var (e.g. "" to disable). The
        # default policy is also skipped on the FastAPI docs paths
        # because their bundled HTML loads assets from cdn.jsdelivr.net;
        # an operator-set policy still applies there.
        # A route that sets its own policy keeps it over the default (the
        # OAuth consent page must allow a form redirect to the client).
        policy, is_override = self._policy()
        route_policy = not is_override and 'Content-Security-Policy' in headers
        if (
            policy
            and not route_policy
            and (is_override or not _is_docs_path(request.url.path))
        ):
            headers['Content-Security-Policy'] = policy

        headers['X-Content-Type-Options'] = 'nosniff'
        headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        headers['Permissions-Policy'] = (
            'camera=(), microphone=(), geolocation=(), interest-cohort=()'
        )
        # Defence-in-depth alongside CSP `frame-ancestors 'self'`.
        headers['X-Frame-Options'] = 'SAMEORIGIN'
        # HSTS is intentionally left to the edge reverse proxy.
        return response


def _is_docs_path(path: str) -> bool:
    """Return True if *path* is under a default-CSP-exempt docs prefix."""
    return any(
        path == prefix or path.startswith(f'{prefix}/')
        for prefix in _DEFAULT_CSP_SKIP_PATH_PREFIXES
    )


class LocalhostCORSMiddleware(CORSMiddleware):
    """Custom CORS middleware that allows any request from localhost/127.0.0.1 domains,
    while using standard CORS rules for other origins.
    """

    def __init__(self, app: ASGIApp) -> None:
        config = get_global_config()
        allow_origins = tuple(config.permitted_cors_origins)
        super().__init__(
            app,
            allow_origins=allow_origins,
            allow_credentials=True,
            allow_methods=['*'],
            allow_headers=['*'],
        )

    def is_allowed_origin(self, origin: str) -> bool:
        if origin and not self.allow_origins and not self.allow_origin_regex:
            parsed = urlparse(origin)
            hostname = parsed.hostname or ''

            # Allow any localhost/127.0.0.1 origin regardless of port
            if hostname in ['localhost', '127.0.0.1']:
                return True

            # Allow any origin when no specific origins are configured (development mode)
            # WARNING: This disables CORS protection. Use explicit CORS origins in production.
            logging.getLogger(__name__).warning(
                f'No CORS origins configured, allowing origin: {origin}. '
                'Set OH_PERMITTED_CORS_ORIGINS for production environments.'
            )
            return True

        # For missing origin or other origins, use the parent class's logic
        result: bool = super().is_allowed_origin(origin)
        return result


# Anchored: an API path containing 'assets/' (an app storage key) must be
# neither cached publicly nor exempt from rate limiting.
_FINGERPRINTED_ASSET_RE = re.compile(r'^/(?:canvas/)?assets/')


class CacheControlMiddleware(BaseHTTPMiddleware):
    """Middleware to disable caching for all routes by adding appropriate headers"""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        if _FINGERPRINTED_ASSET_RE.match(request.url.path):
            # The content of the assets directory has fingerprinted file names
            # so we cache aggressively. This matches both the top-level SPA
            # (`/assets/...`) and the Agent Canvas SPA mounted under a
            # sub-path (`/canvas/assets/...`); a plain prefix check here
            # would miss the latter and force full re-downloads of every
            # Canvas JS/CSS chunk on each page load.
            response.headers['Cache-Control'] = 'public, max-age=2592000, immutable'
        elif 'Cache-Control' not in response.headers:
            response.headers['Cache-Control'] = (
                'no-cache, no-store, must-revalidate, max-age=0'
            )
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'
        return response


class InMemoryRateLimiter:
    history: OrderedDict[str, list[datetime]]
    requests: int
    seconds: int
    sleep_seconds: int

    def __init__(self, requests: int = 2, seconds: int = 1, sleep_seconds: int = 1):
        self.requests = requests
        self.seconds = seconds
        self.sleep_seconds = sleep_seconds
        self.history = OrderedDict()

    def _clean_old_requests(self, key: str) -> None:
        now = datetime.now()
        cutoff = now - timedelta(seconds=self.seconds)
        # Keys are in order of their latest request, so the idle ones are first.
        # Remove them, or the dict keeps one entry per address ever seen.
        while self.history and next(iter(self.history.values()))[-1] <= cutoff:
            self.history.popitem(last=False)
        self.history[key] = [ts for ts in self.history.get(key, []) if ts > cutoff]
        self.history.move_to_end(key)

    async def __call__(self, request: Request) -> bool:
        key = request.client.host if request.client else 'unknown'
        now = datetime.now()

        self._clean_old_requests(key)

        self.history[key].append(now)

        if len(self.history[key]) > self.requests * 2:
            return False
        elif len(self.history[key]) > self.requests:
            if self.sleep_seconds > 0:
                await asyncio.sleep(self.sleep_seconds)
                return True
            else:
                return False

        return True


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, rate_limiter: InMemoryRateLimiter):
        super().__init__(app)
        self.rate_limiter = rate_limiter

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        if not self.is_rate_limited_request(request):
            return await call_next(request)
        ok = await self.rate_limiter(request)
        if not ok:
            return JSONResponse(
                status_code=429,
                content={'message': 'Too many requests'},
                headers={'Retry-After': '1'},
            )
        return await call_next(request)

    def is_rate_limited_request(self, request: StarletteRequest) -> bool:
        # Fingerprinted static assets (see CacheControlMiddleware) are
        # exempt: a single page load can easily request more of these than
        # `requests` allows in `seconds`, and since they're content-hashed
        # and served straight off disk there's no abuse risk in letting them
        # through uncounted. Using the same regex as CacheControlMiddleware
        # keeps the two middlewares' definitions of "asset path" in sync —
        # a prior `startswith('/assets')` check here missed the Agent Canvas
        # SPA's `/canvas/assets/*` files, so every cold load of /canvas
        # tripped the limiter and each file past the first 10/s picked up an
        # extra ~1s `asyncio.sleep` (or an outright 429 past 20/s).
        return not (
            _FINGERPRINTED_ASSET_RE.match(request.url.path)
            or self._is_sandbox_resume_request(request)
        )

    def _is_sandbox_resume_request(self, request: StarletteRequest) -> bool:
        return request.method == 'POST' and bool(_RESUME_RE.match(request.url.path))
