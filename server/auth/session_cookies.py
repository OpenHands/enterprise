"""The cookies that carry a browser session.

Two of them exist, both set by the login flows and read by
``SaasUserAuth``/``SetAuthCookieMiddleware``:

- ``openhands_auth`` -- the small signed JWT every current login writes.
- ``keycloak_auth`` -- the legacy chunked cookie, still read for sessions that
  predate the JWT. Its siblings are ``keycloak_auth_1`` ... ``keycloak_auth_7``
  (see ``server.auth.cookie_chunking``); chunk 0 always keeps the bare name, so
  asking for the bare name is enough to see that one was written.

The cross-origin write guard in ``server.middleware`` decides on the
*presence* of one of these, so a rename that missed it would leave the guard
silently not guarding. Every writer and reader imports the names from here for
that reason.
"""

from __future__ import annotations

from collections.abc import Mapping

OAUTH_V2_COOKIE_NAME = 'openhands_auth'
KEYCLOAK_AUTH_COOKIE_NAME = 'keycloak_auth'

SESSION_COOKIE_NAMES = (OAUTH_V2_COOKIE_NAME, KEYCLOAK_AUTH_COOKIE_NAME)


def has_session_cookie(cookies: Mapping[str, str]) -> bool:
    """Whether the browser attached one of the app's session cookies.

    Presence, not validity: an expired or tampered cookie still means the
    browser spent an ambient credential on the request, and an invalid one
    fails authentication on its own.
    """
    return any(name in cookies for name in SESSION_COOKIE_NAMES)
