"""The dedicated GitLab relay listener (OHE-4328): ``server.gitlab_relay.asgi:app``.

A separate ASGI app on its own TLS port, reached by brokered sandboxes
directly (``NO_PROXY``, no ingress, mesh, SNAT or forward proxy). It serves
exactly two things:

- ``GET /health``: liveness, ``200 OK``, touching nothing;
- the relay routes under ``/api/git-relay/gitlab/`` with the relay's own
  per-request authorization (``server.routes.gitlab_relay``).

Everything else is 404; there is no OpenAPI, docs, static or websocket
surface. The web/API app (``saas_server:app``) does not include the relay
routes, and the relay refuses any request this app did not admit.

Every HTTP request must arrive over this listener's own TLS (ASGI ``scheme``
``https``, set by the server from the socket, never from a header) and carry
no forwarding header. Run it with proxy headers off, so the ASGI ``client`` is
the direct L4 peer::

    python -m server.gitlab_relay          # fixes proxy_headers=False, needs TLS

or, equivalently::

    uvicorn server.gitlab_relay.asgi:app --no-proxy-headers \\
        --ssl-certfile "$GITLAB_RELAY_TLS_CERT_FILE" \\
        --ssl-keyfile "$GITLAB_RELAY_TLS_KEY_FILE" --port 8443

An app cannot see whether uvicorn's proxy-header middleware wraps it; should
``--no-proxy-headers`` be forgotten, that middleware rewrites ``client`` or
``scheme`` only from ``X-Forwarded-For`` / ``X-Forwarded-Proto``, which this
app refuses before anything else, so the mistake fails closed.

Configuration is the Enterprise server's own (``OPENHANDS_CONFIG_CLS``, the
same database settings and ``a_session_maker``). The lifespan opens nothing
the relay does not use: migrations, analytics, the license check and sandbox
spec preparation stay with the web/API listener. On shutdown it closes the
GitLab client and the database engine. With ``GITLAB_RELAY_ENABLED`` off the
listener starts, ``/health`` answers and every relay request is 404.
"""

from __future__ import annotations

import contextlib
import logging
import os

from dotenv import load_dotenv

load_dotenv()

# The Enterprise configuration, as ``saas_server`` selects it.
if not os.getenv('OPENHANDS_CONFIG_CLS'):
    os.environ['OPENHANDS_CONFIG_CLS'] = 'server.config.SaaSServerConfig'

from fastapi import FastAPI  # noqa: E402
from fastapi.responses import PlainTextResponse  # noqa: E402
from starlette.types import ASGIApp, Receive, Scope, Send  # noqa: E402

from server.gitlab_relay.config import (  # noqa: E402
    is_gitlab_relay_enabled,
    relay_direct_listener_declared,
)
from server.routes import gitlab_relay  # noqa: E402

_logger = logging.getLogger(__name__)

HEALTH_PATH = '/health'

_FORWARDING_HEADERS = frozenset(
    name.encode('latin-1') for name in gitlab_relay.FORWARDING_HEADERS
)


class DirectTLSListenerGuard:
    """Admits a request to the relay only as this listener saw it.

    HTTP over this socket's own TLS and without any forwarding header; a
    websocket is refused. An admitted request is marked for the relay route,
    which refuses any request without the mark.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'lifespan':
            await self.app(scope, receive, send)
            return
        if scope['type'] != 'http':
            # A websocket handshake: close it without accepting.
            await send({'type': 'websocket.close', 'code': 1008})
            return
        if scope.get('scheme') != 'https':
            await _refuse(send, 421, 'plaintext')
            return
        if any(name.lower() in _FORWARDING_HEADERS for name, _ in scope['headers']):
            await _refuse(send, 403, 'forwarded_header')
            return
        await self.app(
            {**scope, gitlab_relay.RELAY_LISTENER_SCOPE_KEY: True}, receive, send
        )


async def _refuse(send: Send, status: int, reason: str) -> None:
    _logger.info('gitlab_relay:listener_refused', extra={'reason': reason})
    await send(
        {
            'type': 'http.response.start',
            'status': status,
            'headers': [(b'content-length', b'0')],
        }
    )
    await send({'type': 'http.response.body', 'body': b''})


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    from openhands.app_server.config import get_global_config

    # Fail at startup, not on the first request, when the configuration does
    # not load.
    config = get_global_config()
    _logger.info(
        'gitlab_relay:listener_started',
        extra={
            'enabled': is_gitlab_relay_enabled(),
            'direct_listener_declared': relay_direct_listener_declared(),
        },
    )
    try:
        yield
    finally:
        try:
            await gitlab_relay.aclose_upstream_client()
        except Exception:
            _logger.exception('gitlab_relay:upstream_close_failed')
        try:
            await config.db_session.close()
        except Exception:
            _logger.exception('gitlab_relay:db_close_failed')


def create_app() -> FastAPI:
    relay_app = FastAPI(
        title='OpenHands GitLab relay',
        lifespan=_lifespan,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )

    @relay_app.get(HEALTH_PATH, include_in_schema=False)
    async def health() -> PlainTextResponse:
        return PlainTextResponse('OK')

    relay_app.include_router(gitlab_relay.router)
    relay_app.add_middleware(DirectTLSListenerGuard)
    return relay_app


app = create_app()
