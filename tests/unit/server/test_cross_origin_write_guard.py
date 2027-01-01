"""Writes that arrive from a page this deployment does not serve.

The deployment serves user-controlled sandbox code from a sibling subdomain of
the API (``work-1-<id>.staging-runtime.all-hands.dev`` next to
``staging.all-hands.dev``). The two are *same-site*, so the ``SameSite=Lax``
session cookie -- and ``SameSite=Strict``, which only differs for cross-site
requests -- is attached to a request sent from the sandbox page. CORS does not
stop the write either: a ``<form>`` POST, a ``multipart/form-data`` upload and a
``text/plain`` ``fetch`` are simple requests that are sent without a preflight,
and CORS only decides whether the page may read the reply.

Every test drives real routers through the real middleware over real
PostgreSQL storage: the org secrets, auth and SAML routers, and the app
server's webhook router. Only ``get_user_id`` is overridden -- the convention in
``tests/unit/server/routes/test_audit_events.py`` -- because the guard decides
on the cookie's *presence*, not on what it decodes to, plus the auth provider
store for the SAML routes.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.event_callback.webhook_router import (
    router as app_server_webhook_router,
)
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.user_auth import get_user_id
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth import provider_identity
from server.auth.oauth_v2_refresh import (
    create_oauth_v2_cookie_payload,
    sign_oauth_v2_cookie,
)
from server.auth.saas_user_auth import SaasUserAuth
from server.middleware import (
    ApiKeyAwareCORSMiddleware,
    CrossOriginWriteGuardMiddleware,
    RequestIdMiddleware,
    cross_origin_write_guard_mode,
)
from server.routes import audit_events
from server.routes.auth import api_router as auth_router
from server.routes.auth import oauth_router
from server.routes.org_secrets import org_secrets_router
from server.routes.saml import saml_router
from storage.audit_event import AuditEvent
from storage.auth_provider_details import SamlProviderDetails, generate_sp_keypair
from storage.org_secrets_store import OrgSecretsStore
from storage.stored_custom_secrets import StoredCustomSecrets

USER_ID = str(uuid4())
APP_HOST = 'staging.all-hands.dev'
APP_ORIGIN = f'https://{APP_HOST}'
# Sandboxes, on the sibling subdomain tree this deployment publishes.
SANDBOX_ORIGIN = 'https://work-1-dwtwyaampzdtgoua.staging-runtime.all-hands.dev'
VSCODE_SANDBOX_ORIGIN = (
    'https://vscode-work-1-dwtwyaampzdtgoua.staging-runtime.all-hands.dev'
)
# A customer-hosted front-end, configured as an allowed origin.
FRONTEND_ORIGIN = 'https://console.example.com'
# Where the SAML/OAuth IdP posts its assertion back from. The second shares the
# app's site, so a POST from it carries the session cookie and arrives with
# ``Sec-Fetch-Site: same-site``.
IDP_ORIGIN = 'https://login.example.com'
SAME_SITE_IDP_ORIGIN = 'https://sso.all-hands.dev'
SECRET_NAME = 'CANARY_KEY'
REJECTION_LOG = 'cross_origin_write_rejected'
# PEM fixtures for a SAML provider row: one keygen for the whole module.
SP_PRIVATE_KEY_PEM, SP_CERT_PEM = generate_sp_keypair()


def _session_cookie(user_id: str = USER_ID) -> str:
    """A real ``openhands_auth`` value, signed the way a login signs it."""
    return sign_oauth_v2_cookie(
        create_oauth_v2_cookie_payload(user_id, None, True, None), 3600
    )


def _cookie_header(**overrides: str) -> dict[str, str]:
    values = {'openhands_auth': _session_cookie()} | overrides
    return {'Cookie': '; '.join(f'{name}={value}' for name, value in values.items())}


@pytest.fixture
def surface(monkeypatch, async_session_maker, create_org):
    """The write routes on real storage, plus a client factory."""
    for module in (
        'org_secrets_store',
        'audit_event_store',
        'all_hands',
        'org_store',
        'instance_settings_store',
    ):
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)
    jwt = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test-key'), active=True)]
    )
    monkeypatch.setattr(
        OrgSecretsStore,
        'get_instance',
        AsyncMock(side_effect=lambda org_id: OrgSecretsStore(org_id, jwt)),
    )
    org = create_org()
    role = MagicMock()
    role.name = 'admin'
    role_lookup = AsyncMock(return_value=role)
    monkeypatch.setattr('server.auth.authorization.get_user_org_role', role_lookup)
    monkeypatch.setattr('server.services.audit_service.get_user_org_role', role_lookup)
    monkeypatch.setattr(
        'server.auth.authorization.get_user_super_role', AsyncMock(return_value=None)
    )
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_user_email = AsyncMock(return_value='alice@acme.org')
    user_auth.is_service_account.return_value = False
    monkeypatch.setattr(
        'server.services.audit_service.get_user_auth',
        AsyncMock(return_value=user_auth),
    )
    monkeypatch.setattr(
        audit_events.feature_flag_service, 'resolve', AsyncMock(return_value=True)
    )

    def _client(*, guard: bool = True, mode: str = 'enforce') -> TestClient:
        app = FastAPI()
        app.include_router(org_secrets_router)
        app.include_router(auth_router)
        app.include_router(oauth_router)
        app.include_router(saml_router)
        # Mounted at the path saas_server.py uses for the sandbox callbacks.
        app.include_router(app_server_webhook_router, prefix='/api/v1')
        # As in saas_server.py: CORS first, then the guard, then the request ID
        # outermost so every log line of a rejected request carries one.
        app.add_middleware(
            ApiKeyAwareCORSMiddleware, allow_origins=[APP_ORIGIN, FRONTEND_ORIGIN]
        )
        if guard:
            app.add_middleware(
                CrossOriginWriteGuardMiddleware,
                allow_origins=[APP_ORIGIN, FRONTEND_ORIGIN],
                mode=mode,
            )
        app.add_middleware(RequestIdMiddleware)
        app.dependency_overrides[get_user_id] = lambda: USER_ID
        return TestClient(app, base_url=APP_ORIGIN)

    return SimpleNamespace(
        org_id=org.id,
        base=f'/api/organizations/{org.id}',
        session_maker=async_session_maker,
        client=_client,
    )


def _saml_provider(provider_id: int = 1) -> MagicMock:
    """A configured SAML provider row, as ``get_provider_or_404`` returns one."""
    provider = MagicMock()
    provider.id = provider_id
    provider.kind = SamlProviderDetails.__name__
    provider.title = 'Acme SSO'
    provider.enabled = True
    provider.details = SamlProviderDetails(
        idp_entity_id='https://idp.example.com/entity',
        sso_url='https://idp.example.com/sso',
        idp_x509_cert=SP_CERT_PEM,
        sp_private_key=SecretStr(SP_PRIVATE_KEY_PEM),
        sp_x509_cert=SP_CERT_PEM,
        attribute_mapping={'email': 'mail'},
    )
    return provider


def _create_secret(client: TestClient, surface, **headers):
    return client.post(
        f'{surface.base}/secrets',
        json={'name': SECRET_NAME, 'value': 'canary'},
        headers=headers,
    )


def _logout(client: TestClient, **headers):
    """A body-less POST: still a CORS-simple request, and it ends the session."""
    return client.post('/api/logout', headers=headers)


def _rejections(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage() == REJECTION_LOG]


async def _secret_rows(surface) -> list[StoredCustomSecrets]:
    async with surface.session_maker() as session:
        return list(
            (
                await session.scalars(
                    select(StoredCustomSecrets).where(
                        StoredCustomSecrets.org_id == surface.org_id
                    )
                )
            ).all()
        )


async def _audit_events(surface) -> list[AuditEvent]:
    async with surface.session_maker() as session:
        return list((await session.scalars(select(AuditEvent))).all())


async def test_a_sandbox_page_can_end_the_users_session_without_the_guard(surface):
    """The before-state, against the unguarded app: the write lands.

    The browser will not let the sandbox page read the reply, and it does not
    need to. Signing the victim out is a state change made with the victim's own
    cookie -- and the same request against a route that creates a secret writes
    a row (see ``test_a_sandbox_page_cannot_create_an_org_secret``).
    """
    # Arrange
    client = surface.client(guard=False)

    # Act
    response = _logout(client, Origin=SANDBOX_ORIGIN, **{'Sec-Fetch-Site': 'same-site'})

    # Assert -- the handler ran and cleared the session cookie.
    assert response.status_code == 200, response.text
    assert response.json() == {'message': 'User logged out'}
    set_cookie = response.headers.get('set-cookie', '')
    assert 'openhands_auth=""' in set_cookie and 'Max-Age=0' in set_cookie


async def test_a_sandbox_page_cannot_end_the_users_session(surface, caplog):
    """After the change: refused before the handler, so nothing is cleared."""
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = _logout(
        client,
        Origin=SANDBOX_ORIGIN,
        **{'Sec-Fetch-Site': 'same-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 403, response.text
    assert 'set-cookie' not in {name.lower() for name in response.headers}
    (rejection,) = _rejections(caplog)
    assert rejection.method == 'POST'
    assert rejection.path == '/api/logout'
    assert rejection.origin == SANDBOX_ORIGIN
    assert rejection.host == APP_HOST
    assert rejection.sec_fetch_site == 'same-site'
    assert rejection.reason == 'same_site_request'


async def test_a_sandbox_page_cannot_create_an_org_secret(surface, caplog):
    """The write does not happen: no row, no audit entry, no 201."""
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=SANDBOX_ORIGIN,
        **{'Sec-Fetch-Site': 'same-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 403, response.text
    assert await _secret_rows(surface) == []
    assert await _audit_events(surface) == []
    (rejection,) = _rejections(caplog)
    assert 'openhands_auth' not in str(vars(rejection))


@pytest.mark.parametrize('origin', [SANDBOX_ORIGIN, VSCODE_SANDBOX_ORIGIN])
async def test_the_sandbox_origins_are_never_allowlisted(surface, caplog, origin):
    """A sandbox origin is the untrusted case, not a customer front-end."""
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=origin,
        **{'Sec-Fetch-Site': 'same-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 403, response.text
    assert await _secret_rows(surface) == []
    (rejection,) = _rejections(caplog)
    assert rejection.reason == 'same_site_request'


@pytest.mark.parametrize('fetch_site', ['same-origin', 'none'])
async def test_a_same_origin_write_still_lands(surface, fetch_site):
    """The SPA calls the API from the app's own origin."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=APP_ORIGIN,
        **{'Sec-Fetch-Site': fetch_site, **_cookie_header()},
    )

    # Assert
    assert response.status_code == 201, response.text
    (row,) = await _secret_rows(surface)
    assert row.secret_name == SECRET_NAME


async def test_an_allowlisted_front_end_write_still_lands(surface):
    """A customer-hosted front-end is an allowed origin, and it may be cross-site."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=FRONTEND_ORIGIN,
        **{'Sec-Fetch-Site': 'cross-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 201, response.text


async def test_an_allowlisted_origin_matches_with_its_default_port(surface):
    """``https://host:443`` and ``https://host`` are the same origin."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=f'{FRONTEND_ORIGIN}:443',
        **{'Sec-Fetch-Site': 'cross-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 201, response.text


async def test_an_origin_that_only_looks_like_an_allowed_one_is_refused(surface):
    """Allowlist entries are origins, not suffixes."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=f'{FRONTEND_ORIGIN}.attacker.test',
        **{'Sec-Fetch-Site': 'cross-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 403, response.text


async def test_a_proxy_that_rewrites_host_does_not_make_writes_look_cross_origin(
    surface,
):
    """A TLS-terminating ingress is allowed to set its own ``Host``."""
    # Arrange
    client = surface.client()

    # Act -- public Origin, upstream Host, and the browser's own same-origin claim.
    response = _create_secret(
        client,
        surface,
        Origin=APP_ORIGIN,
        Host='openhands.openhands.svc.cluster.local:8000',
        **{'Sec-Fetch-Site': 'same-origin', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 201, response.text


async def test_a_write_from_another_port_on_the_same_host_is_refused(surface, caplog):
    """A cookie is not scoped by port, so another port is another origin.

    A Docker sandbox by default serves on ``http://localhost:{port}`` next to the
    app on ``http://localhost:9043``. The host matches, but the browser says
    ``Sec-Fetch-Site: same-site`` -- and it sends the cookie -- so the browser's
    word decides and the write is refused.
    """
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = _create_secret(
        client,
        surface,
        Origin='http://localhost:34567',
        Host='localhost:9043',
        **{'Sec-Fetch-Site': 'same-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 403, response.text
    (rejection,) = _rejections(caplog)
    assert rejection.reason == 'same_site_request'


async def test_a_host_match_still_passes_when_the_browser_says_nothing(surface):
    """Only a client with no ``Sec-Fetch-Site`` falls back to the host comparison."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(
        client,
        surface,
        Origin='http://localhost:34567',
        Host='localhost:9043',
        **_cookie_header(),
    )

    # Assert
    assert response.status_code == 201, response.text


async def test_a_write_with_no_session_cookie_passes(surface):
    """CLI, SDK, CI and API-key callers send no cookie, so they are not gated."""
    # Arrange
    client = surface.client()

    # Act -- a non-browser client: no Origin, no Sec-Fetch-Site, no cookie.
    response = _create_secret(client, surface)

    # Assert
    assert response.status_code == 201, response.text


async def test_an_api_key_write_from_a_sandbox_origin_passes(surface):
    """A sandbox that uses its own key, not the user's cookie, is unaffected."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=SANDBOX_ORIGIN,
        Authorization='Bearer sandbox-api-key',
        **{'Sec-Fetch-Site': 'same-site'},
    )

    # Assert
    assert response.status_code == 201, response.text
    assert response.headers.get('access-control-allow-origin') == '*'


async def test_a_session_cookie_with_no_origin_header_passes(surface):
    """Neither ``Origin`` nor ``Sec-Fetch-Site``: a non-browser client."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(client, surface, **_cookie_header())

    # Assert
    assert response.status_code == 201, response.text


async def test_a_signed_webhook_callback_is_unaffected(surface, caplog):
    """GitHub, Jira and Bitbucket callbacks are signed and cookie-less."""
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act -- the app server's real callback route, from a cross-site origin.
    response = client.post(
        f'/api/v1/webhooks/events/{uuid4()}',
        json=[],
        headers={'Origin': 'https://github.com', 'Sec-Fetch-Site': 'cross-site'},
    )

    # Assert -- the route's own credential check answers, not the guard.
    assert response.status_code == 401, response.text
    assert response.json() == {'detail': 'X-Session-API-Key header is required'}
    assert _rejections(caplog) == []


async def test_an_idp_form_post_callback_is_unaffected(surface, caplog, monkeypatch):
    """The SAML ACS receives a cross-site form POST before a session exists."""
    # Arrange
    monkeypatch.setattr(
        provider_identity.AuthProviderStore,
        'get_by_id',
        AsyncMock(return_value=_saml_provider()),
    )
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = client.post(
        '/saml/1/acs',
        data={},
        headers={'Origin': IDP_ORIGIN, 'Sec-Fetch-Site': 'cross-site'},
    )

    # Assert -- the route rejects the missing assertion, not the guard.
    assert response.status_code == 400, response.text
    assert response.json() == {'detail': 'Missing SAMLResponse'}
    assert _rejections(caplog) == []


async def test_a_same_site_idp_post_reaches_the_acs_with_a_session_cookie(
    surface, caplog, monkeypatch
):
    """A user who clicks the SSO link while signed in still gets signed in.

    An IdP on the app's own site posts from ``sso.<domain>`` to
    ``<domain>``: ``Sec-Fetch-Site`` is ``same-site``, so the browser attaches
    the session cookie, and the guard would refuse a legitimate sign-in. The ACS
    acts on the signed assertion and the encrypted ``RelayState``, never on the
    cookie, so it is exempt.
    """
    # Arrange
    monkeypatch.setattr(
        provider_identity.AuthProviderStore,
        'get_by_id',
        AsyncMock(return_value=_saml_provider()),
    )
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = client.post(
        '/saml/1/acs',
        data={},
        headers={
            'Origin': SAME_SITE_IDP_ORIGIN,
            'Sec-Fetch-Site': 'same-site',
            **_cookie_header(),
        },
    )

    # Assert
    assert response.status_code == 400, response.text
    assert response.json() == {'detail': 'Missing SAMLResponse'}
    assert _rejections(caplog) == []


@pytest.mark.parametrize('path', ['/x/saml/1/acs', '/saml/1/acs/extra'])
async def test_only_the_acs_path_itself_is_exempt(surface, caplog, path):
    """The exemption is one route, not everything with ``saml`` in the path."""
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = client.post(
        path,
        data={},
        headers={
            'Origin': SANDBOX_ORIGIN,
            'Sec-Fetch-Site': 'same-site',
            **_cookie_header(),
        },
    )

    # Assert
    assert response.status_code == 403, response.text
    (rejection,) = _rejections(caplog)
    assert rejection.reason == 'same_site_request'


async def test_the_oauth_callback_is_unaffected(surface, caplog):
    """The callback that signs the user back in is a ``GET``."""
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = client.get(
        '/oauth/keycloak/callback?code=x&state=y',
        headers={
            'Origin': IDP_ORIGIN,
            'Sec-Fetch-Site': 'cross-site',
            **_cookie_header(),
        },
    )

    # Assert -- the callback's own handling answers, and it is not a 404 miss.
    assert response.status_code not in (403, 404)
    assert _rejections(caplog) == []


async def test_reads_are_not_this_controls_surface(surface, caplog):
    """A GET from a sandbox origin is out of scope and still answered."""
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = client.get(
        f'{surface.base}/secrets',
        headers={
            'Origin': SANDBOX_ORIGIN,
            'Sec-Fetch-Site': 'same-site',
            **_cookie_header(),
        },
    )

    # Assert
    assert response.status_code == 200, response.text
    assert _rejections(caplog) == []


async def test_a_preflight_is_left_to_the_cors_middleware(surface, caplog):
    """A preflight must reach CORS, which answers it; the guard stays out."""
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = client.options(
        f'{surface.base}/secrets',
        headers={
            'Origin': SANDBOX_ORIGIN,
            'Access-Control-Request-Method': 'POST',
            'Access-Control-Request-Headers': 'content-type',
            **_cookie_header(),
        },
    )

    # Assert -- CORS refuses the preflight (400); the guard does not 403.
    assert response.status_code != 403
    assert _rejections(caplog) == []


async def test_an_opaque_origin_is_rejected(surface):
    """``Origin: null`` is a sandboxed iframe or a ``file://`` page."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(
        client,
        surface,
        Origin='null',
        **{'Sec-Fetch-Site': 'cross-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 403, response.text
    assert await _secret_rows(surface) == []


async def test_an_operator_may_allowlist_an_opaque_origin(surface):
    """``null`` is refused by default, and allowlisting it is a deliberate act."""
    # Arrange
    app = FastAPI()
    app.include_router(org_secrets_router)
    app.add_middleware(
        CrossOriginWriteGuardMiddleware,
        allow_origins=[APP_ORIGIN, 'null'],
        mode='enforce',
    )
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    client = TestClient(app, base_url=APP_ORIGIN)

    # Act
    response = _create_secret(
        client,
        surface,
        Origin='null',
        **{'Sec-Fetch-Site': 'cross-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 201, response.text


async def test_a_same_site_request_without_an_origin_is_rejected(surface, caplog):
    """``Sec-Fetch-Site`` alone is enough to see the borrowed cookie."""
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = _create_secret(
        client, surface, **{'Sec-Fetch-Site': 'same-site', **_cookie_header()}
    )

    # Assert
    assert response.status_code == 403, response.text
    (rejection,) = _rejections(caplog)
    assert rejection.reason == 'same_site_request'


async def test_a_cross_site_request_without_an_origin_is_rejected(surface, caplog):
    # Arrange
    client = surface.client()
    caplog.set_level(logging.WARNING)

    # Act
    response = _create_secret(
        client, surface, **{'Sec-Fetch-Site': 'cross-site', **_cookie_header()}
    )

    # Assert
    assert response.status_code == 403, response.text
    (rejection,) = _rejections(caplog)
    assert rejection.reason == 'cross_site_request'


async def test_a_tampered_session_cookie_still_gates(surface):
    """Presence, not validity: an invalid cookie fails authentication itself."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=SANDBOX_ORIGIN,
        **{'Sec-Fetch-Site': 'same-site', 'Cookie': 'openhands_auth=not-a-jwt'},
    )

    # Assert
    assert response.status_code == 403, response.text


async def test_the_legacy_keycloak_cookie_also_gates(surface):
    """A session that predates the JWT cookie is still a session."""
    # Arrange
    client = surface.client()

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=SANDBOX_ORIGIN,
        **{
            'Sec-Fetch-Site': 'same-site',
            'Cookie': 'keycloak_auth=chunk0; keycloak_auth_1=chunk1',
        },
    )

    # Assert
    assert response.status_code == 403, response.text


async def test_report_mode_logs_the_write_and_lets_it_through(surface, caplog):
    """The staged rollout: decisions are logged, nothing is refused."""
    # Arrange
    client = surface.client(mode='report')
    caplog.set_level(logging.WARNING)

    # Act
    response = _create_secret(
        client,
        surface,
        Origin=SANDBOX_ORIGIN,
        **{'Sec-Fetch-Site': 'same-site', **_cookie_header()},
    )

    # Assert
    assert response.status_code == 201, response.text
    (rejection,) = _rejections(caplog)
    assert rejection.mode == 'report'
    assert rejection.origin == SANDBOX_ORIGIN


def test_a_typo_in_the_configured_mode_fails_loudly(monkeypatch):
    """A guard that quietly switches itself off is the failure to avoid."""
    # Arrange
    monkeypatch.setenv('CROSS_ORIGIN_WRITE_GUARD', 'enforce-ish')

    # Act / Assert
    with pytest.raises(ValueError, match='CROSS_ORIGIN_WRITE_GUARD'):
        CrossOriginWriteGuardMiddleware(FastAPI(), allow_origins=[APP_ORIGIN])


@pytest.mark.parametrize(
    ('configured', 'expected'),
    [
        (None, 'enforce'),
        ('', 'enforce'),
        ('  ', 'enforce'),
        ('enforce', 'enforce'),
        ('REPORT', 'report'),
        (' off ', 'off'),
    ],
)
def test_the_mode_is_read_from_the_environment(monkeypatch, configured, expected):
    """Empty means unset: a chart template may render the variable empty."""
    # Arrange
    if configured is None:
        monkeypatch.delenv('CROSS_ORIGIN_WRITE_GUARD', raising=False)
    else:
        monkeypatch.setenv('CROSS_ORIGIN_WRITE_GUARD', configured)

    # Act / Assert
    assert cross_origin_write_guard_mode() == expected
