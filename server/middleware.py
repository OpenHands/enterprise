import os
import re
from dataclasses import dataclass
from typing import Callable, Iterable, cast
from urllib.parse import urlsplit
from uuid import uuid4

import jwt
from fastapi import Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from openhands.app_server.config import get_global_config
from openhands.app_server.sandbox.sandbox_store import CALLBACK_KEY_HEADER
from openhands.app_server.user_auth.user_auth import AuthType, UserAuth, get_user_auth
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.auth_error import (
    AuthError,
    EmailNotVerifiedError,
    NoCredentialsError,
    TokenRefreshError,
    TosNotAcceptedError,
)
from server.auth.cookie_chunking import delete_chunked_cookie, read_chunked_cookie
from server.auth.gitlab_sync import schedule_gitlab_repo_sync
from server.auth.saas_user_auth import (
    SaasUserAuth,
    decode_keycloak_auth_cookie,
    decode_oauth_v2_cookie,
    token_manager,
)
from server.auth.session_cookies import (
    KEYCLOAK_AUTH_COOKIE_NAME,
    OAUTH_V2_COOKIE_NAME,
    has_session_cookie,
)
from server.constants import PERMITTED_CORS_ORIGINS, REQUIRE_VERIFIED_EMAILS
from server.logger import request_id_var
from server.routes.auth import set_response_cookie
from server.routes.oauth_v2 import _set_oauth_v2_cookie
from server.utils.url_utils import get_cookie_domain, get_cookie_samesite


class SetAuthCookieMiddleware:
    """
    Dual-cookie auth middleware (Phase 2).

    Reads both the new ``openhands_auth`` JWT cookie (new logins) and the old
    ``keycloak_auth`` chunked cookie (existing sessions). New logins produce
    the JWT cookie via the v2 routes; old sessions keep working until their
    cookies naturally expire. When an IDP token refreshes, the JWT cookie is
    re-minted (the old cookie is untouched). No forced re-login.
    """

    async def __call__(self, request: Request, call_next: Callable):
        # Logout clears cookies even for expired sessions; never re-mint them.
        if request.method == 'POST' and request.url.path == '/api/logout':
            return await call_next(request)

        v2_cookie = request.cookies.get(OAUTH_V2_COOKIE_NAME)
        keycloak_auth_cookie = read_chunked_cookie(request, KEYCLOAK_AUTH_COOKIE_NAME)
        logger.debug(
            'request_with_cookie',
            extra={
                'openhands_auth': bool(v2_cookie),
                'keycloak_auth': bool(keycloak_auth_cookie),
            },
        )
        try:
            if self._should_attach(request):
                self._check_tos(request)

            response: Response = await call_next(request)
            user_auth = self._get_user_auth(request)
            if not user_auth or user_auth.auth_type != AuthType.COOKIE:
                return response

            # OAuth v2 cookie: re-mint the small JWT cookie when the IDP
            # access token was refreshed. The old ``keycloak_auth`` cookie is
            # never touched on this path.
            if user_auth.oauth_v2_cookie and user_auth.refreshed:
                self._remint_v2_cookie(request, response, user_auth)
                # On re-authentication (token refresh), kick off background
                # sync for GitLab repos, mirroring the legacy path.
                user_id = await user_auth.get_user_id()
                if user_id:
                    schedule_gitlab_repo_sync(user_id)
                return response

            # Legacy ``keycloak_auth`` cookie path: re-set the chunked cookie
            # only if a refresh happened and the cookie was present.
            if (
                keycloak_auth_cookie
                and user_auth.refreshed
                and user_auth.access_token is not None
            ):
                set_response_cookie(
                    request=request,
                    response=response,
                    keycloak_access_token=user_auth.access_token.get_secret_value(),
                    keycloak_refresh_token=user_auth.refresh_token.get_secret_value(),
                    secure=False if request.url.hostname == 'localhost' else True,
                    accepted_tos=user_auth.accepted_tos or False,
                )
                user_id = await user_auth.get_user_id()
                if user_id:
                    schedule_gitlab_repo_sync(user_id)

            if (
                REQUIRE_VERIFIED_EMAILS
                and self._should_attach(request)
                and not request.url.path.startswith('/api/email')
                and request.url.path
                not in ('/api/settings', '/api/logout', '/api/authenticate')
                and not user_auth.email_verified
            ):
                raise EmailNotVerifiedError

            return response
        except EmailNotVerifiedError as e:
            return JSONResponse(
                {'error': str(e) or e.__class__.__name__}, status.HTTP_403_FORBIDDEN
            )
        except NoCredentialsError as e:
            logger.info(e.__class__.__name__)
            # The user is trying to use an expired token or has not logged in. No special event handling is required
            return JSONResponse(
                {'error': str(e) or e.__class__.__name__}, status.HTTP_401_UNAUTHORIZED
            )
        except TokenRefreshError as e:
            logger.warning('auth_service_unavailable', exc_info=True)
            return JSONResponse(
                {'error': str(e) or e.__class__.__name__},
                status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except AuthError as e:
            logger.warning('auth_error', exc_info=True)
            # Only attempt a Keycloak logout when this looked like a legacy
            # cookie session going bad. Bearer-token auth failures and v2
            # cookie failures must not revoke the user's offline session.
            if keycloak_auth_cookie:
                try:
                    await self._logout(request)
                except Exception as logout_error:
                    logger.debug(str(logout_error))

            # Send a response that deletes the auth cookie(s) if present.
            response = JSONResponse(
                {'error': str(e) or e.__class__.__name__}, status.HTTP_401_UNAUTHORIZED
            )
            if v2_cookie:
                response.delete_cookie(
                    OAUTH_V2_COOKIE_NAME,
                    domain=get_cookie_domain(),
                    samesite=get_cookie_samesite(),
                )
            if keycloak_auth_cookie:
                delete_chunked_cookie(
                    response,
                    KEYCLOAK_AUTH_COOKIE_NAME,
                    domain=get_cookie_domain(),
                    samesite=get_cookie_samesite(),
                )
            return response

    def _remint_v2_cookie(
        self, request: Request, response: Response, user_auth: SaasUserAuth
    ) -> None:
        """Re-mint the ``openhands_auth`` JWT cookie after an IDP refresh."""
        user_id = user_auth.user_id
        if not user_id:
            return
        _set_oauth_v2_cookie(
            request=request,
            response=response,
            user_id=user_id,
            access_token_expires_at=user_auth.access_token_expires_at,
            accepted_tos=bool(user_auth.accepted_tos),
            idp_provider_id=user_auth.idp_provider_id,
            refresh_token_expires_at=user_auth.idp_refresh_token_expires_at,
        )

    def _get_user_auth(self, request: Request) -> SaasUserAuth | None:
        user_auth: UserAuth | None = getattr(request.state, 'user_auth', None)
        if user_auth is None:
            return None
        return cast(SaasUserAuth, user_auth)

    def _check_tos(self, request: Request):
        v2_cookie = request.cookies.get(OAUTH_V2_COOKIE_NAME)
        keycloak_auth_cookie = read_chunked_cookie(request, KEYCLOAK_AUTH_COOKIE_NAME)
        auth_header = request.headers.get('Authorization')
        mcp_auth_header = request.headers.get('X-Session-API-Key')
        api_auth_header = request.headers.get('X-Access-Token')
        api_key_cookie = request.cookies.get('api_key')
        # Only lets the request past this check; the route authenticates it.
        callback_key_header = request.headers.get(CALLBACK_KEY_HEADER)
        accepted_tos: bool | None = False
        if (
            v2_cookie is None
            and keycloak_auth_cookie is None
            and (auth_header is None or not auth_header.startswith('Bearer '))
            and mcp_auth_header is None
            and api_auth_header is None
            and api_key_cookie is None
            and callback_key_header is None
        ):
            raise NoCredentialsError

        if v2_cookie or keycloak_auth_cookie:
            try:
                decoded = (
                    decode_oauth_v2_cookie(v2_cookie)
                    if v2_cookie
                    else decode_keycloak_auth_cookie(cast(str, keycloak_auth_cookie))
                )
                accepted_tos = decoded.get('accepted_tos')
            except (jwt.InvalidTokenError, ValueError):
                logger.warning('Invalid JWT signature detected')
                raise AuthError('Invalid authentication token')
            except Exception as e:
                logger.warning(f'JWT decode error: {str(e)}')
                raise AuthError('Invalid authentication token') from e
        else:
            # Don't fail an API call if the TOS has not been accepted.
            # The user will accept the TOS the next time they login.
            accepted_tos = True

        # Reject only an explicit False (shown the TOS, declined). Users who
        # have not re-logged in since the last TOS change (accepted_tos is
        # None) are not logged out.
        if accepted_tos is False and request.url.path != '/api/accept_tos':
            logger.warning('User has not accepted the terms of service')
            raise TosNotAcceptedError

    def _should_attach(self, request: Request) -> bool:
        if request.method == 'OPTIONS':
            return False
        path = request.url.path

        ignore_paths = (
            '/api/options/config',
            '/api/keycloak/callback',
            '/api/billing/success',
            '/api/billing/cancel',
            '/api/billing/customer-setup-success',
            '/api/billing/stripe-webhook',
            '/api/email/resend',
            # Quota-increase verification is opened from the user's work
            # email client, often without an app session; the signed JWS
            # token in the query string is the credential.
            '/api/quota/verify',
            '/api/organizations/members/invite/accept',
            '/oauth/device/authorize',
            '/oauth/device/token',
            '/api/v1/web-client/config',
            # Integrated IDP status is unauthenticated (the frontend reads it to
            # decide whether to show the integrated login path). Only
            # available on self-hosted with no real IDP configured.
            '/api/idp/status',
            # OAuth providers redirect the user's browser here after an MCP
            # server install consent; the cross-site navigation carries no
            # session cookie and the route validates its single-use state.
            '/api/v1/mcp/oauth/callback',
        )
        if path in ignore_paths:
            return False

        # Shared conversations and events: authentication is optional there
        # (see server/sharing), so the middleware never blocks them.
        if path.startswith('/api/shared-conversations') or path.startswith(
            '/api/shared-events'
        ):
            return False

        # Webhooks access is controlled using separate API keys
        if path.startswith('/api/v1/webhooks/'):
            return False

        # Service API uses its own authentication (X-Service-API-Key header)
        if path.startswith('/api/service/'):
            return False

        is_mcp = path.startswith('/mcp')
        is_api_route = path.startswith('/api')
        return is_api_route or is_mcp

    async def _logout(self, request: Request):
        # Log out of keycloak - this prevents issues where you did not log in with the idp you believe you used.
        #
        # IMPORTANT: only terminate the Keycloak session when the request
        # carried a legacy ``keycloak_auth`` *cookie* (browser session). For
        # bearer-token (API key) requests, ``user_auth.refresh_token`` is the
        # user's stored *offline_token* loaded from ``OfflineTokenStore``.
        # Calling ``token_manager.logout`` with that value asks Keycloak to
        # revoke the offline session, which permanently breaks every API key
        # minted for the user until they re-authenticate through the browser
        # (``/keycloak/callback`` rewrites the offline_token). A single
        # transient Keycloak hiccup that surfaces as ``BearerTokenError`` must
        # not be allowed to cause this damage. OAuth v2 cookie sessions
        # (``openhands_auth``) have no Keycloak session to terminate — their
        # IDP session is managed by the IDP directly — so they are skipped too.
        try:
            user_auth = cast(SaasUserAuth, await get_user_auth(request))
            if (
                user_auth
                and user_auth.refresh_token
                and user_auth.auth_type == AuthType.COOKIE
                and not getattr(user_auth, 'oauth_v2_cookie', False)
            ):
                await token_manager.logout(user_auth.refresh_token.get_secret_value())
        except Exception:
            logger.debug('Error logging out')


_CREDENTIALLESS_PATH_PREFIXES = (
    # RFC 8628 device authorization endpoints — unauthenticated by design,
    # called cross-origin from clients that are exchanging device codes for
    # API keys.
    '/oauth/device/authorize',
    '/oauth/device/token',
)


class _OriginStrippingApp:
    """Hide Origin from inner middleware after outer CORS classifies the request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        inner_scope = dict(scope)
        inner_scope['headers'] = tuple(
            (name, value)
            for name, value in scope['headers']
            if name.lower() != b'origin'
        )
        await self.app(inner_scope, receive, send)


class ApiKeyAwareCORSMiddleware:
    """CORS dispatcher that loosens the policy for credential-less requests.

    Requests that authenticate via API key (``Authorization: Bearer …``,
    ``X-Session-API-Key``, or ``X-Access-Token``) or that target a known
    unauthenticated cross-origin endpoint (RFC 8628 device flow) get
    ``Access-Control-Allow-Origin: *`` with credentials disabled — the
    wildcard is safe because the browser cannot attach cookies when
    credentials are off, so the only way to authenticate is the explicit
    key (or no auth, for public endpoints).

    Cookie/session requests keep the strict origin allowlist with
    credentials enabled.
    """

    def __init__(self, app: ASGIApp, allow_origins: list[str]) -> None:
        self._permissive = CORSMiddleware(
            _OriginStrippingApp(app),
            allow_origins=['*'],
            allow_credentials=False,
            allow_methods=['*'],
            allow_headers=['*'],
        )
        self._strict = CORSMiddleware(
            app,
            allow_origins=allow_origins,
            allow_credentials=True,
            allow_methods=['*'],
            allow_headers=['*'],
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'http' and self._is_credentialless(scope):
            await self._permissive(scope, receive, send)
        else:
            await self._strict(scope, receive, send)

    @staticmethod
    def _is_credentialless(scope: Scope) -> bool:
        path = scope.get('path', '')
        if any(path.startswith(prefix) for prefix in _CREDENTIALLESS_PATH_PREFIXES):
            return True
        if scope['method'] == 'OPTIONS':
            # Preflight: the auth header hasn't been sent yet, so look at the
            # headers the browser is asking permission to send. Parse the
            # comma-separated list into a set so we match whole header names
            # only — otherwise something like ``x-my-authorization-token``
            # would substring-match ``authorization``.
            for name, value in scope['headers']:
                if name == b'access-control-request-headers':
                    requested_headers = {
                        h.strip() for h in value.decode('latin-1').lower().split(',')
                    }
                    return bool(
                        requested_headers
                        & {'authorization', 'x-session-api-key', 'x-access-token'}
                    )
            return False
        for name, value in scope['headers']:
            if name == b'authorization' and value[:7].lower() == b'bearer ':
                return True
            if name in (b'x-session-api-key', b'x-access-token'):
                return True
        return False


_SAFE_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS', 'TRACE'})
# A browser's own statement that this is not a request from another site.
_SAME_ORIGIN_FETCH_SITES = frozenset({'same-origin', 'none'})
_CROSS_SITE_FETCH_SITES = frozenset({'same-site', 'cross-site'})

# Pre-session callbacks that must stay reachable while the browser still holds
# a session cookie, and that do not act on that cookie. The SAML ACS validates
# a signed assertion and an encrypted ``RelayState`` instead
# (``server/routes/saml.py``); an IdP on the app's own site posts from
# ``sso.example.com`` to ``openhands.example.com`` with
# ``Sec-Fetch-Site: same-site``, and a user who opens the SSO link, or finishes
# signing in from a second tab, still has a cookie in the browser -- so without
# this the guard would refuse a legitimate sign-in.
_PRE_SESSION_WRITE_PATHS = (re.compile(r'^/saml/[^/]+/acs/?$'),)

# ``enforce`` refuses the write, ``report`` only logs it, ``off`` does nothing.
CROSS_ORIGIN_WRITE_GUARD_ENV = 'CROSS_ORIGIN_WRITE_GUARD'
CROSS_ORIGIN_WRITE_GUARD_MODES = ('enforce', 'report', 'off')

CROSS_ORIGIN_WRITE_ERROR = (
    'Cross-origin write rejected: this request carried a session cookie and '
    'came from an origin this deployment does not serve. An operator can see '
    'the Origin, Host and Sec-Fetch-Site values of the rejected request in the '
    'server log.'
)


def _origin_key(origin: str) -> tuple[str, str, int] | None:
    """``(scheme, host, port)`` of an ``Origin`` header, or None if opaque.

    ``Origin: null``, and anything else without a scheme and host, has no key.
    """
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in ('http', 'https') or not host:
        return None
    return (scheme, host.lower(), port or (443 if scheme == 'https' else 80))


def _host_of(authority: str | None) -> str | None:
    """The hostname of a ``Host`` header, without its port."""
    if not authority:
        return None
    try:
        return (urlsplit(f'//{authority}').hostname or '').lower() or None
    except ValueError:
        return None


def credentialed_cors_origins() -> list[str]:
    """Origins this deployment already answers for a cookie-carrying request.

    That is the set the cross-origin write guard allows, and deliberately the
    same set CORS already has to accept for the browser to read a
    cookie-authenticated response: ``PERMITTED_CORS_ORIGINS`` (the list
    ``ApiKeyAwareCORSMiddleware`` uses with credentials enabled) plus
    ``AppServerConfig.permitted_cors_origins`` (``OH_PERMITTED_CORS_ORIGINS_N``,
    which the inner CORS layer accepts). A front-end that works today is in one
    of them, so enforcing by default cannot lock it out.
    """
    origins = list(PERMITTED_CORS_ORIGINS)
    try:
        origins.extend(get_global_config().permitted_cors_origins)
    except Exception:  # pragma: no cover - a broken config fails elsewhere first
        logger.exception('cross_origin_write_guard:config_unreadable')
    return list(dict.fromkeys(origin.strip() for origin in origins if origin.strip()))


def cross_origin_write_guard_mode(explicit: str | None = None) -> str:
    """The configured mode. Call it where the app is assembled, not in ``__init__``.

    Starlette builds the middleware stack lazily, on the first ASGI call, and
    uvicorn treats an exception during the lifespan event as "lifespan not
    supported" -- so a ``ValueError`` from ``__init__`` alone would leave the
    process running and answering 500s. ``saas_server.py`` calls this while it
    imports and passes the result in, which makes a typo stop the process.
    """
    mode = explicit if explicit is not None else os.getenv(CROSS_ORIGIN_WRITE_GUARD_ENV)
    # Empty means unset, as for ``PERMITTED_CORS_ORIGINS``: a chart template
    # that renders the variable empty should not fail a deployment.
    mode = (mode or '').strip().lower() or 'enforce'
    if mode not in CROSS_ORIGIN_WRITE_GUARD_MODES:
        # Loud on a typo: silently falling back to a default is how a guard
        # ends up switched off for a whole deployment.
        raise ValueError(
            f'{CROSS_ORIGIN_WRITE_GUARD_ENV} must be one of '
            f'{CROSS_ORIGIN_WRITE_GUARD_MODES}, got {mode!r}'
        )
    return mode


@dataclass(frozen=True)
class _WriteDecision:
    allowed: bool
    reason: str


class CrossOriginWriteGuardMiddleware:
    """Refuse a cookie-authenticated write from an origin this deployment does not serve.

    Cookie authentication is ambient: the browser attaches the session cookie
    to any request it is told to send. This deployment serves user-controlled
    code from a sibling subdomain of the API (``work-1-<id>.staging-runtime.
    all-hands.dev`` next to ``staging.all-hands.dev``), which is *same-site*,
    so ``SameSite=Lax`` -- and ``SameSite=Strict`` -- still send the cookie on
    a request from the sandbox page. CORS does not stop the write either: a
    ``<form>`` POST, a ``multipart/form-data`` upload and a ``text/plain``
    ``fetch`` are simple requests, which are sent without a preflight; CORS
    only decides whether the page may read the reply.

    So the refusal happens here, before the handler runs, for every unsafe
    method on every route. Two conditions gate the check:

    1. The method is unsafe -- ``GET``/``HEAD``/``OPTIONS``/``TRACE`` pass, so
       reads are untouched and a preflight still reaches the CORS middleware
       to be answered.
    2. The request carries one of the app's session cookies (see
       ``server.auth.session_cookies``) -- presence, not validity. A request
       with no session cookie has no borrowed authority to abuse, so the CLI,
       the SDK, API-key callers, webhooks and the runtime manager are
       unaffected without a second allowlist.

    Then the origin decides. ``Sec-Fetch-Site: same-origin``/``none`` passes,
    a configured origin passes, and everything else -- a sandbox origin,
    ``Origin: null``, ``Sec-Fetch-Site: same-site`` or ``cross-site`` -- is
    refused with a 403 and a log line carrying the inputs of the decision.
    A host-only match (the ``Origin`` host equals the request's ``Host``) is a
    fallback for a request with no ``Sec-Fetch-Site`` at all, so a
    TLS-terminating proxy that rewrites ``Host`` does not make every write look
    cross-origin; it never overrides what the browser said, because a cookie is
    not scoped by port and another port on this host is another origin.

    The SAML ACS callback in ``_PRE_SESSION_WRITE_PATHS`` passes regardless:
    it acts on a signed assertion, not on the cookie, and it has to be reachable
    while a session cookie is still in the browser.

    Reads are out of scope: a page can still make the victim's browser ``GET``
    a resource and leak the reply through a side channel.
    """

    def __init__(
        self,
        app: ASGIApp,
        allow_origins: Iterable[str] | None = None,
        mode: str | None = None,
    ) -> None:
        self.app = app
        origins = (
            credentialed_cors_origins()
            if allow_origins is None
            else list(allow_origins)
        )
        keys = {key for key in (_origin_key(origin) for origin in origins) if key}
        self._allowed_origins = frozenset(keys)
        # Values with no scheme+host -- notably ``null`` -- match literally, and
        # only when an operator allowlisted them on purpose.
        self._allowed_opaque_origins = frozenset(
            origin.strip().lower() for origin in origins if _origin_key(origin) is None
        )
        self._mode = cross_origin_write_guard_mode(mode)
        logger.info(
            'cross_origin_write_guard:configured',
            extra={
                'mode': self._mode,
                'allowed_origins': sorted(origin for origin in origins),
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http' or self._mode == 'off':
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        decision = self._decide(request)
        if decision.allowed:
            logger.debug(
                'cross_origin_write_allowed',
                extra={'reason': decision.reason, 'mode': self._mode},
            )
            await self.app(scope, receive, send)
            return

        # Never the cookie value: it is a bearer credential.
        logger.warning(
            'cross_origin_write_rejected',
            extra={
                'reason': decision.reason,
                'mode': self._mode,
                'method': request.method,
                'path': scope.get('path'),
                'origin': request.headers.get('origin'),
                'host': request.headers.get('host'),
                'sec_fetch_site': request.headers.get('sec-fetch-site'),
            },
        )
        if self._mode == 'report':
            await self.app(scope, receive, send)
            return

        # Refused before the handler and before any middleware inside this one,
        # so nothing is written on a rejection.
        response = JSONResponse(
            {'error': CROSS_ORIGIN_WRITE_ERROR}, status.HTTP_403_FORBIDDEN
        )
        await response(scope, receive, send)

    def _decide(self, request: Request) -> _WriteDecision:
        if request.method.upper() in _SAFE_METHODS:
            return _WriteDecision(True, 'safe_method')
        if not has_session_cookie(request.cookies):
            return _WriteDecision(True, 'no_session_cookie')
        path = request.url.path
        if any(pattern.search(path) for pattern in _PRE_SESSION_WRITE_PATHS):
            return _WriteDecision(True, 'pre_session_callback')

        origin = request.headers.get('origin')
        fetch_site = (request.headers.get('sec-fetch-site') or '').strip().lower()
        if origin is None and not fetch_site:
            # No browser statement of origin at all: a non-browser client that
            # happens to hold a session cookie, not a page borrowing one.
            return _WriteDecision(True, 'non_browser')
        if fetch_site in _SAME_ORIGIN_FETCH_SITES:
            # ``Sec-Fetch-*`` is a forbidden header name in ``fetch``: page
            # JavaScript cannot set it, so this is the browser's own word.
            return _WriteDecision(True, 'same_origin')
        if origin is not None:
            key = _origin_key(origin)
            if key is None:
                if origin.strip().lower() in self._allowed_opaque_origins:
                    return _WriteDecision(True, 'allowlisted_origin')
            elif key in self._allowed_origins:
                return _WriteDecision(True, 'allowlisted_origin')
            elif not fetch_site and key[1] == _host_of(request.headers.get('host')):
                # Fallback only: the browser said nothing, and a proxy may have
                # rewritten ``Host``. Cookies are not scoped by port, so a
                # browser's own ``same-site`` word outranks this comparison.
                return _WriteDecision(True, 'host_match')
        if fetch_site in _CROSS_SITE_FETCH_SITES:
            return _WriteDecision(False, f'{fetch_site.replace("-", "_")}_request')
        if origin is None:
            return _WriteDecision(False, 'unrecognised_sec_fetch_site')
        if _origin_key(origin) is None:
            return _WriteDecision(False, 'opaque_origin')
        return _WriteDecision(False, 'untrusted_origin')


class PostHogSessionMiddleware:
    """Extract the PostHog session ID from the incoming request header.

    Stores the value on ``request.state.posthog_session_id`` so that
    subsequent event-capture call sites can link server-side events to the
    corresponding frontend session-replay recording.

    When the ``X-POSTHOG-SESSION-ID`` header is absent the attribute is set
    to ``None`` — never raises, never blocks.
    """

    async def __call__(self, request: Request, call_next: Callable):
        request.state.posthog_session_id = request.headers.get('X-POSTHOG-SESSION-ID')
        return await call_next(request)


class RequestIdMiddleware:
    """Give every HTTP request an ID for its log lines and audit events.

    The ID is always created here and never read from a request header: a
    client could otherwise choose the ID stored on its own audit events.

    It is not cleared when the request ends. The server handles each request
    in its own task, and the line that reports an unhandled error is written
    after this middleware returns.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'http':
            request_id_var.set(uuid4().hex)
        await self.app(scope, receive, send)
