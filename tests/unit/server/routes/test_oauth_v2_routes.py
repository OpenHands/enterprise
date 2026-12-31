"""Route tests for the Phase 1 OAuth v2 callback routes (OHE-3294).

These exercise the routes in isolation:

- encrypted-state roundtrip (``_encrypt_state`` / ``_decrypt_state``),
- ``GET /oauth/{provider_id}/login`` redirect + state encoding,
- ``GET /oauth/providers`` list,
- ``GET /oauth/{provider_id}/callback`` login flow with mocked token
  exchange + userinfo, asserting tokens are persisted and the cookie set,
- ``GET /oauth/{provider_id}/callback`` link flow,
- ``DELETE /oauth/{provider_id}`` unlink (authenticated),
- error handling (missing code/state, bad state, unknown provider).

External HTTP (token exchange, userinfo) and stores are mocked so the routes
run without a database or live OAuth provider.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.app_server.integrations.provider import ProviderToken
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.user_auth import get_secrets, get_user_id
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.licensing.limits import UserLimitReachedError
from server.routes import oauth_v2
from storage.auth_provider_details import (
    GroupOrgMapping,
    OAuthProviderDetails,
    SamlProviderDetails,
)


def _make_jwt_service() -> JwtService:
    key = EncryptionKey(
        kid='test', key=SecretStr('test-secret-key-for-testing'), active=True
    )
    return JwtService(keys=[key])


@pytest.fixture
def jwt_svc():
    return _make_jwt_service()


@pytest.fixture
def app(jwt_svc):
    """FastAPI app with the oauth_v2 router and encryption patched."""
    application = FastAPI()
    application.include_router(oauth_v2.oauth_v2_router)
    return application


@pytest.fixture
def client(app):
    return TestClient(app)


@pytest.fixture(autouse=True)
def no_email_match():
    """Login callbacks that assert an email find no existing user to link to."""
    with patch.object(
        oauth_v2.UserStore,
        'count_users_with_email',
        new=AsyncMock(return_value=0),
    ):
        with patch.object(
            oauth_v2.UserStore,
            'get_user_by_email',
            new=AsyncMock(return_value=None),
        ):
            yield


@pytest.fixture(autouse=True)
def record_login():
    """Login callbacks record the sign-in without touching the database."""
    with patch.object(oauth_v2.UserStore, 'record_login', new=AsyncMock()) as mock:
        yield mock


def _override_user_context(app, user_id):
    """Override ``get_user_id`` so the route sees ``user_id`` (or ``None``)."""
    app.dependency_overrides[get_user_id] = lambda: str(user_id) if user_id else None


def _fake_provider(
    *,
    provider_id: int = 1,
    category: str = 'github',
    is_idp: bool = False,
    client_secret: str | None = 'secret',
    userinfo_url: str | None = 'https://example.com/user',
    legacy_keycloak_git_provider_id: int | None = None,
    enabled: bool = True,
    attribute_mapping: dict[str, str] | None = None,
    base_url: str | None = None,
):
    provider = MagicMock()
    provider.id = provider_id
    provider.kind = OAuthProviderDetails.__name__
    provider.title = category.title()
    provider.is_idp = is_idp
    provider.enabled = enabled
    provider.details = OAuthProviderDetails(
        provider_type=ProviderType(category),
        client_id='cid',
        client_secret=SecretStr(client_secret) if client_secret else None,
        authorization_url=(
            f'{base_url}/oauth/authorize' if base_url else 'https://example.com/auth'
        ),
        token_url=(
            f'{base_url}/oauth/token' if base_url else 'https://example.com/token'
        ),
        userinfo_url=userinfo_url,
        scopes=['repo'],
        permitted_drift_seconds=60,
        legacy_keycloak_git_provider_id=legacy_keycloak_git_provider_id,
        attribute_mapping=attribute_mapping or {},
    )
    return provider


def _get_by_id_from(rows: dict):
    """Patch ``AuthProviderStore.get_by_id`` to serve ``rows`` by id."""
    return patch.object(
        oauth_v2.AuthProviderStore,
        'get_by_id',
        new=AsyncMock(side_effect=lambda provider_id: rows.get(provider_id)),
    )


def _fake_saml_provider(*, provider_id: int = 5):
    provider = MagicMock()
    provider.id = provider_id
    provider.kind = SamlProviderDetails.__name__
    provider.title = 'Acme SSO'
    provider.is_idp = True
    provider.enabled = True
    provider.details = SamlProviderDetails()
    return provider


# ── state roundtrip ──────────────────────────────────────────────────────


def test_state_roundtrip(jwt_svc):
    with patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc):
        payload = {'redirect_url': '/foo', 'mode': 'link', 'user_id': 'abc'}
        encrypted = oauth_v2._encrypt_state(payload)
        assert encrypted != json.dumps(payload)
        decrypted = oauth_v2._decrypt_state(encrypted)
        assert decrypted == payload


def test_decrypt_bad_state_raises(jwt_svc, client):
    provider = _fake_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        # Garbage base64/state → 400.
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': '!!!not-valid!!!'},
        )
        assert response.status_code == 400


# ── login redirect ────────────────────────────────────────────────────────


def test_login_redirect_encodes_state(client, jwt_svc):
    provider = _fake_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get(
            '/oauth/1/login',
            params={'redirect_url': '/dashboard', 'mode': 'login'},
            follow_redirects=False,
        )
    assert response.status_code == 307
    location = response.headers['location']
    assert location.startswith('https://example.com/auth')
    assert 'client_id=cid' in location
    assert 'scope=repo' in location
    assert 'state=' in location


def test_login_unknown_provider_404(client, jwt_svc):
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.get('/oauth/9999/login', follow_redirects=False)
    assert response.status_code == 404


def test_login_disabled_provider_404(client, jwt_svc):
    """A provider an admin switched off must not start a login flow, even
    for someone who bookmarked the old ``/login`` URL."""
    provider = _fake_provider(enabled=False)
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get('/oauth/1/login', follow_redirects=False)
    assert response.status_code == 404
    assert response.json()['detail'] == 'Provider 1 is disabled'


def test_callback_disabled_provider_404(client, jwt_svc):
    """Fails closed: a callback for a provider disabled mid-flow is refused
    before any token exchange or user creation happens."""
    provider = _fake_provider(enabled=False)
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )
    assert response.status_code == 404


def test_link_disabled_provider_404(app, client, jwt_svc):
    """A disabled git provider cannot be newly linked, but unlinking an
    existing link still works (``DELETE`` does not check ``enabled``)."""
    provider = _fake_provider(enabled=False)
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        _override_user_context(app, uuid4())
        response = client.post('/oauth/1/link')
    assert response.status_code == 404


def test_login_saml_provider_redirects_to_saml_router(client, jwt_svc):
    provider = _fake_saml_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get(
            '/oauth/5/login',
            params={'redirect_url': '/dashboard'},
            follow_redirects=False,
        )
    assert response.status_code == 302
    location = response.headers['location']
    assert '/saml/5/login' in location
    assert 'redirect_url=%2Fdashboard' in location


def test_callback_saml_provider_404(client, jwt_svc):
    provider = _fake_saml_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get(
            '/oauth/5/callback',
            params={'code': 'c', 'state': 's'},
            follow_redirects=False,
        )
    assert response.status_code == 404


def _fake_unknown_kind_provider(*, provider_id: int = 6):
    provider = MagicMock()
    provider.id = provider_id
    provider.kind = 'FutureProviderDetails'
    provider.details = object()
    return provider


@pytest.mark.parametrize('path', ['login', 'callback'])
def test_unknown_provider_kind_404(client, jwt_svc, path):
    provider = _fake_unknown_kind_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get(
            f'/oauth/6/{path}',
            params={'code': 'c', 'state': 's'},
            follow_redirects=False,
        )
    assert response.status_code == 404


def test_login_missing_auth_url_400(client, jwt_svc):
    provider = _fake_provider()
    provider.details.authorization_url = None
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get('/oauth/1/login', follow_redirects=False)
    assert response.status_code == 400


# ── idp-login / provider-type login redirects (OHE-3379) ────────────────


def test_idp_login_redirects_to_first_idp(client, jwt_svc):
    provider = _fake_provider(provider_id=7, category='enterprise_sso', is_idp=True)
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_first_idp',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get(
            '/oauth/idp-login',
            params={'redirect_url': '/dashboard'},
            follow_redirects=False,
        )
    assert response.status_code == 302
    location = response.headers['location']
    assert location.endswith('/oauth/7/login?redirect_url=%2Fdashboard')


def test_idp_login_no_idp_configured_404(client, jwt_svc):
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_first_idp',
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.get('/oauth/idp-login', follow_redirects=False)
    assert response.status_code == 404


def test_idp_login_forwards_mode_link(client, jwt_svc):
    provider = _fake_provider(provider_id=3, is_idp=True)
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_first_idp',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get(
            '/oauth/idp-login',
            params={'mode': 'link', 'redirect_url': '/settings'},
            follow_redirects=False,
        )
    assert response.status_code == 302
    location = response.headers['location']
    assert location.startswith('https://')
    assert '/oauth/3/login' in location
    assert 'mode=link' in location
    assert 'redirect_url=%2Fsettings' in location


# ── providers list ───────────────────────────────────────────────────────


def test_list_providers(client, jwt_svc):
    provider = _fake_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'list_all',
            new=AsyncMock(return_value=[provider]),
        ),
    ):
        response = client.get('/oauth/providers')
    assert response.status_code == 200
    body = response.json()
    assert body['providers'][0]['id'] == 1
    assert body['providers'][0]['kind'] == OAuthProviderDetails.__name__
    assert body['providers'][0]['title'] == 'Github'
    assert body['providers'][0]['is_idp'] is False


def test_list_git_providers_requires_auth(client, app):
    _override_user_context(app, None)
    response = client.get('/oauth/git-providers')
    assert response.status_code == 401


def test_list_git_providers_reports_connected_from_oauth_tokens(client, app, jwt_svc):
    user_id = uuid4()
    _override_user_context(app, user_id)
    github = _fake_provider(provider_id=1, category='github')
    gitlab = _fake_provider(provider_id=2, category='gitlab')
    bitbucket = _fake_provider(provider_id=3, category='bitbucket')
    for provider in (github, gitlab, bitbucket):
        provider.icon = None
        provider.color = '#000000'

    async def fake_get_raw(store):
        if store.oauth_provider_id == 1:
            return SimpleNamespace(invalidated_at=None)
        if store.oauth_provider_id == 3:
            return SimpleNamespace(invalidated_at=datetime.now(timezone.utc))
        return None

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_git_providers',
            new=AsyncMock(return_value=[github, gitlab, bitbucket]),
        ),
        patch.object(oauth_v2.OAuthTokenStore, 'get_raw', new=fake_get_raw),
    ):
        response = client.get('/oauth/git-providers')

    assert response.status_code == 200
    body = response.json()
    assert [
        (p['id'], p['provider_type'], p['connected'], p['needs_reconnect'])
        for p in body
    ] == [
        (1, 'github', True, False),
        (2, 'gitlab', False, False),
        (3, 'bitbucket', True, True),
    ]
    assert 'client_id' not in body[0]


def test_list_git_providers_empty_when_none_defined(client, app, jwt_svc):
    _override_user_context(app, uuid4())
    with patch.object(
        oauth_v2.AuthProviderStore,
        'get_git_providers',
        new=AsyncMock(return_value=[]),
    ):
        response = client.get('/oauth/git-providers')
    assert response.status_code == 200
    assert response.json() == []


def test_list_git_providers_hides_disabled_unless_already_connected(
    client, app, jwt_svc
):
    """A disabled provider is no longer offered for linking, but a user who
    linked it before it was disabled keeps the card (so they can unlink) and
    keeps the token itself working."""
    _override_user_context(app, uuid4())
    enabled = _fake_provider(provider_id=1, category='github')
    disabled_unlinked = _fake_provider(provider_id=2, category='gitlab')
    disabled_linked = _fake_provider(provider_id=3, category='bitbucket')
    for provider in (enabled, disabled_unlinked, disabled_linked):
        provider.icon = None
        provider.color = '#000000'
    disabled_unlinked.enabled = False
    disabled_linked.enabled = False

    async def fake_get_raw(store):
        if store.oauth_provider_id == 3:
            return SimpleNamespace(invalidated_at=None)
        return None

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_git_providers',
            new=AsyncMock(return_value=[enabled, disabled_unlinked, disabled_linked]),
        ),
        patch.object(oauth_v2.OAuthTokenStore, 'get_raw', new=fake_get_raw),
    ):
        response = client.get('/oauth/git-providers')

    assert response.status_code == 200
    assert [(p['id'], p['connected']) for p in response.json()] == [
        (1, False),
        (3, True),
    ]


# ── POST /oauth/git-providers/{id}/check ─────────────────────────────────


def _override_secrets(app, secrets: Secrets | None):
    app.dependency_overrides[get_secrets] = lambda: secrets


@contextmanager
def _patch_check(provider, result, invalidated_at=None):
    """Patch the provider lookup, the check itself and the re-read row."""
    check = AsyncMock(return_value=result)
    row = SimpleNamespace(invalidated_at=invalidated_at) if result else None
    with (
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        patch.object(oauth_v2, 'check_git_provider_token', new=check),
        patch.object(
            oauth_v2.OAuthTokenStore, 'get_raw', new=AsyncMock(return_value=row)
        ),
    ):
        yield check


def test_check_git_provider_requires_auth(client, app):
    _override_user_context(app, None)
    _override_secrets(app, None)
    response = client.post('/oauth/git-providers/1/check')
    assert response.status_code == 401


@pytest.mark.parametrize(
    ('check_status', 'invalidated_at', 'needs_reconnect'),
    [
        ('valid', None, False),
        ('invalid', datetime.now(timezone.utc), True),
        # An unreachable provider reports whatever was already recorded.
        ('unavailable', datetime.now(timezone.utc), True),
    ],
)
def test_check_git_provider_reports_result(
    client, app, check_status, invalidated_at, needs_reconnect
):
    user_id = uuid4()
    _override_user_context(app, user_id)
    _override_secrets(app, None)
    provider = _fake_provider(provider_id=4, category='github')
    with _patch_check(provider, check_status, invalidated_at) as check:
        response = client.post('/oauth/git-providers/4/check')

    assert response.status_code == 200
    assert response.json() == {
        'id': 4,
        'status': check_status,
        'needs_reconnect': needs_reconnect,
    }
    check.assert_awaited_once_with(user_id, provider, ProviderType.GITHUB, None)


def test_check_git_provider_accepts_git_provider_that_is_also_the_idp(client, app):
    user_id = uuid4()
    _override_user_context(app, user_id)
    _override_secrets(app, None)
    provider = _fake_provider(provider_id=3, category='github', is_idp=True)
    with _patch_check(provider, 'valid') as check:
        response = client.post('/oauth/git-providers/3/check')

    assert response.status_code == 200
    assert response.json() == {'id': 3, 'status': 'valid', 'needs_reconnect': False}
    check.assert_awaited_once_with(user_id, provider, ProviderType.GITHUB, None)


def test_check_git_provider_uses_the_users_stored_host(client, app):
    _override_user_context(app, uuid4())
    _override_secrets(
        app,
        Secrets(
            provider_tokens={
                ProviderType.GITLAB: ProviderToken(host='gitlab.example.com')
            }
        ),
    )
    provider = _fake_provider(provider_id=2, category='gitlab')
    with _patch_check(provider, 'valid') as check:
        response = client.post('/oauth/git-providers/2/check')

    assert response.status_code == 200
    assert check.await_args.args[3] == 'gitlab.example.com'


@pytest.mark.parametrize('stored_host', [None, 'gitlab.example.com'])
def test_check_git_provider_tests_the_token_against_its_own_gitlab(
    client, app, stored_host
):
    """A second GitLab provider's token is not sent to the install-wide host."""
    _override_user_context(app, uuid4())
    _override_secrets(
        app,
        Secrets(provider_tokens={ProviderType.GITLAB: ProviderToken(host=stored_host)}),
    )
    provider = _fake_provider(
        provider_id=2, category='gitlab', base_url='https://gitlab.other.example.org'
    )
    with _patch_check(provider, 'valid') as check:
        response = client.post('/oauth/git-providers/2/check')

    assert response.status_code == 200
    assert check.await_args.args[3] == 'gitlab.other.example.org'


@pytest.mark.parametrize(
    ('stored_host', 'provider_url', 'expected_host'),
    [
        (None, 'https://ghe.example.com', 'ghe.example.com'),
        # The user's stored host is keyed by type, so it may be the other GitHub's.
        ('ghe.example.com', 'https://github.com', 'github.com'),
        ('ghe.example.com', 'https://ghe.other.example.org', 'ghe.other.example.org'),
    ],
    ids=['enterprise', 'cloud-ignores-enterprise-host', 'second-enterprise'],
)
def test_check_git_provider_tests_the_token_against_its_own_github(
    client, app, stored_host, provider_url, expected_host
):
    """A GitHub Enterprise Server token is not sent to ``api.github.com``."""
    _override_user_context(app, uuid4())
    _override_secrets(
        app,
        Secrets(provider_tokens={ProviderType.GITHUB: ProviderToken(host=stored_host)}),
    )
    provider = _fake_provider(provider_id=2, category='github')
    provider.details.authorization_url = f'{provider_url}/login/oauth/authorize'
    provider.details.token_url = f'{provider_url}/login/oauth/access_token'
    with _patch_check(provider, 'valid') as check:
        response = client.post('/oauth/git-providers/2/check')

    assert response.status_code == 200
    assert check.await_args.args[3] == expected_host


def test_check_git_provider_not_linked(client, app):
    _override_user_context(app, uuid4())
    _override_secrets(app, None)
    provider = _fake_provider(provider_id=1, category='github')
    with _patch_check(provider, None):
        response = client.post('/oauth/git-providers/1/check')

    assert response.status_code == 404
    assert response.json()['detail'] == 'Git provider not connected'


@pytest.mark.parametrize(
    'provider',
    [
        _fake_provider(provider_id=7, category='enterprise_sso'),
        _fake_provider(provider_id=7, category='enterprise_sso', is_idp=True),
        _fake_saml_provider(provider_id=7),
    ],
)
def test_check_git_provider_rejects_non_git_rows(client, app, provider):
    _override_user_context(app, uuid4())
    _override_secrets(app, None)
    with _patch_check(provider, 'valid') as check:
        response = client.post('/oauth/git-providers/7/check')

    assert response.status_code == 404
    check.assert_not_awaited()


def test_list_idp_providers_hides_disabled(client, jwt_svc):
    """The unauthenticated login screen must not offer a disabled IDP."""
    enabled = _fake_provider(provider_id=1, category='enterprise_sso', is_idp=True)
    disabled = _fake_provider(provider_id=2, category='enterprise_sso', is_idp=True)
    disabled.enabled = False
    for provider in (enabled, disabled):
        provider.icon = None
        provider.color = '#000000'

    with patch.object(
        oauth_v2.AuthProviderStore,
        'get_idp_providers',
        new=AsyncMock(return_value=[enabled]),
    ) as get_idp_providers:
        response = client.get('/oauth/idp-providers')

    assert response.status_code == 200
    assert [p['id'] for p in response.json()] == [1]
    # Filtering happens in the store, so a disabled row never reaches the
    # public response.
    get_idp_providers.assert_awaited_once_with()


def test_idp_login_skips_disabled_providers(client, jwt_svc):
    """``/oauth/idp-login`` redirects to the enabled IDP, not merely the
    newest one."""
    provider = _fake_provider(provider_id=4, category='enterprise_sso', is_idp=True)
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_first_idp',
            new=AsyncMock(return_value=provider),
        ) as get_first_idp,
    ):
        response = client.get('/oauth/idp-login', follow_redirects=False)

    assert response.status_code == 302
    assert response.headers['location'].endswith('/oauth/4/login')
    get_first_idp.assert_awaited_once_with()


def test_idp_login_404_when_only_disabled_providers(client, jwt_svc):
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_first_idp',
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.get('/oauth/idp-login', follow_redirects=False)

    assert response.status_code == 404


# ── callback login flow ──────────────────���──────────────────────────────


def _patch_httpx(token_response: dict, userinfo: dict):
    """Patch ``httpx.AsyncClient`` so POST (token) and GET (userinfo) return
    canned JSON without hitting the network."""
    post_response = MagicMock()
    post_response.status_code = 200
    post_response.headers = {'content-type': 'application/json'}
    post_response.json.return_value = token_response

    get_response = MagicMock()
    get_response.status_code = 200
    get_response.headers = {'content-type': 'application/json'}
    get_response.json.return_value = userinfo

    client_mock = AsyncMock()
    client_mock.post = AsyncMock(return_value=post_response)
    client_mock.get = AsyncMock(return_value=get_response)

    def _ctor(*args, **kwargs):
        client_mock.__aenter__ = AsyncMock(return_value=client_mock)
        client_mock.__aexit__ = AsyncMock(return_value=False)
        return client_mock

    return patch('server.routes.oauth_v2.httpx.AsyncClient', side_effect=_ctor)


def test_callback_login_persists_tokens_and_sets_cookie(client, jwt_svc, record_login):
    provider = _fake_provider()
    user_id = uuid4()
    token_response = {
        'access_token': 'at-123',
        'refresh_token': 'rt-123',
        'expires_in': 3600,
    }
    userinfo = {'sub': 'ext-sub-1', 'email': 'a@b.com'}

    fake_user = MagicMock()
    fake_user.id = user_id
    fake_user.accepted_tos = datetime.now(timezone.utc)

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'get',
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'link',
            new=AsyncMock(),
        ),
        patch.object(
            oauth_v2.UserStore,
            'create_user',
            new=AsyncMock(return_value=fake_user),
        ) as create_user,
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore,
            'is_user_disabled',
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            oauth_v2.OAuthTokenStore,
            'store_tokens',
            new=AsyncMock(),
        ) as store_tokens,
    ):
        # First build a login state, then call callback.
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    assert response.status_code == 302
    assert response.headers['location'] == '/done'
    # 'ext-sub-1' is not a UUID -- the external sub must never be passed
    # through as the internal User.id (UserStore.create_user requires a
    # real UUID and derives Org.id from it).
    created_user_id = create_user.await_args.args[0]
    UUID(created_user_id)
    assert created_user_id != 'ext-sub-1'
    # Cookie set on login flow.
    assert 'openhands_auth' in response.cookies
    # Token pair persisted.
    store_tokens.assert_awaited_once()
    kwargs = store_tokens.call_args.kwargs
    assert kwargs['access_token'] == 'at-123'
    assert kwargs['refresh_token'] == 'rt-123'
    assert kwargs['access_token_expires_at'] is not None
    record_login.assert_awaited_once_with(str(user_id))


class _FakeTokenStore:
    """Records every ``OAuthTokenStore(...)`` construction + ``store_tokens``
    call, keyed by ``oauth_provider_id`` -- unlike patching ``store_tokens``
    as a single shared ``AsyncMock`` (which can't tell which provider row a
    given call targeted, since ``self`` isn't part of a method replaced at
    the class level), this can distinguish the login IDP row's own token
    store from the git-provider row's.
    """

    instances: list[_FakeTokenStore] = []

    def __init__(self, *, user_id, oauth_provider_id):
        self.user_id = user_id
        self.oauth_provider_id = oauth_provider_id
        self.store_tokens = AsyncMock()
        _FakeTokenStore.instances.append(self)

    @classmethod
    def reset(cls):
        cls.instances = []

    @classmethod
    def calls_for(cls, oauth_provider_id: int) -> list:
        return [
            i.store_tokens.call_args
            for i in cls.instances
            if i.oauth_provider_id == oauth_provider_id and i.store_tokens.await_count
        ]


# ── callback login flow: legacy Keycloak git-provider token fetch ────────────


def test_callback_login_legacy_keycloak_stores_real_git_token(client, jwt_svc):
    """A login via a row with ``legacy_keycloak_git_provider_id`` set also fetches the real
    GitHub token from Keycloak's broker endpoint and stores it under the
    git-provider row for that brand, in addition to the Keycloak
    token pair stored under the login row itself."""
    provider = _fake_provider(
        provider_id=1,
        category='enterprise_sso',
        is_idp=True,
        legacy_keycloak_git_provider_id=42,
    )
    git_provider = _fake_provider(provider_id=42, category='github')
    user_id = uuid4()
    token_response = {
        'access_token': 'kc-at',
        'refresh_token': 'kc-rt',
        'expires_in': 3600,
    }
    userinfo = {'sub': 'ext-sub-1', 'email': 'a@b.com'}
    fake_user = MagicMock()
    fake_user.id = user_id
    fake_user.accepted_tos = datetime.now(timezone.utc)

    _FakeTokenStore.reset()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        _get_by_id_from({1: provider, 42: git_provider}),
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore, 'get', new=AsyncMock(return_value=None)
        ),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()),
        patch.object(
            oauth_v2.UserStore, 'create_user', new=AsyncMock(return_value=fake_user)
        ),
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore, 'is_user_disabled', new=AsyncMock(return_value=False)
        ),
        patch.object(oauth_v2, 'OAuthTokenStore', _FakeTokenStore),
        patch.object(
            oauth_v2.TokenManager,
            'get_idp_tokens_from_keycloak',
            new=AsyncMock(
                return_value={
                    'access_token': 'gh-at',
                    'refresh_token': 'gh-rt',
                    'access_token_expires_at': 0,
                    'refresh_token_expires_at': 0,
                }
            ),
        ) as get_idp_tokens_from_keycloak,
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    assert response.status_code == 302
    get_idp_tokens_from_keycloak.assert_awaited_once_with('kc-at', ProviderType.GITHUB)
    # Keycloak token pair persisted under the login row itself.
    login_calls = _FakeTokenStore.calls_for(1)
    assert len(login_calls) == 1
    assert login_calls[0].kwargs['access_token'] == 'kc-at'
    # The real GitHub token persisted under the GitHub git-provider row.
    git_calls = _FakeTokenStore.calls_for(42)
    assert len(git_calls) == 1
    assert git_calls[0].kwargs['access_token'] == 'gh-at'
    assert git_calls[0].kwargs['refresh_token'] == 'gh-rt'
    assert git_calls[0].kwargs['access_token_expires_at'] is None
    assert git_calls[0].kwargs['refresh_token_expires_at'] is None


def test_callback_login_legacy_keycloak_no_git_provider_row_is_graceful(
    client, jwt_svc
):
    """No git-provider row for the brand (e.g. deleted since
    the login row was seeded) -- login still succeeds, just without a git
    credential being stored."""
    provider = _fake_provider(
        provider_id=1,
        category='enterprise_sso',
        is_idp=True,
        legacy_keycloak_git_provider_id=42,
    )
    user_id = uuid4()
    token_response = {'access_token': 'kc-at', 'refresh_token': 'kc-rt'}
    userinfo = {'sub': 'ext-sub-1'}
    fake_user = MagicMock()
    fake_user.id = user_id
    fake_user.accepted_tos = datetime.now(timezone.utc)

    _FakeTokenStore.reset()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        _get_by_id_from({1: provider}),
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore, 'get', new=AsyncMock(return_value=None)
        ),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()),
        patch.object(
            oauth_v2.UserStore, 'create_user', new=AsyncMock(return_value=fake_user)
        ),
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore, 'is_user_disabled', new=AsyncMock(return_value=False)
        ),
        patch.object(oauth_v2, 'OAuthTokenStore', _FakeTokenStore),
        patch.object(
            oauth_v2.TokenManager,
            'get_idp_tokens_from_keycloak',
            new=AsyncMock(),
        ) as get_idp_tokens_from_keycloak,
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    assert response.status_code == 302
    get_idp_tokens_from_keycloak.assert_not_awaited()
    # Only the login row's own Keycloak token pair was stored.
    assert len(_FakeTokenStore.instances) == 1


def test_callback_login_non_legacy_keycloak_skips_broker_fetch(client, jwt_svc):
    """A login IDP with no ``legacy_keycloak_git_provider_id`` is unaffected -- no
    broker call, no git-provider row lookup."""
    provider = _fake_provider(provider_id=1, category='enterprise_sso', is_idp=True)
    user_id = uuid4()
    token_response = {'access_token': 'at-123', 'refresh_token': 'rt-123'}
    userinfo = {'sub': 'ext-sub-1'}
    fake_user = MagicMock()
    fake_user.id = user_id
    fake_user.accepted_tos = datetime.now(timezone.utc)

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ) as get_by_id,
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore, 'get', new=AsyncMock(return_value=None)
        ),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()),
        patch.object(
            oauth_v2.UserStore, 'create_user', new=AsyncMock(return_value=fake_user)
        ),
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore, 'is_user_disabled', new=AsyncMock(return_value=False)
        ),
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
        patch.object(
            oauth_v2.TokenManager,
            'get_idp_tokens_from_keycloak',
            new=AsyncMock(),
        ) as get_idp_tokens_from_keycloak,
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    assert response.status_code == 302
    get_by_id.assert_awaited_once_with(1)
    get_idp_tokens_from_keycloak.assert_not_awaited()


def test_callback_login_redirects_to_tos_when_not_accepted(
    client, jwt_svc, record_login
):
    """A login for a user who has not accepted the TOS redirects to /accept-tos."""
    provider = _fake_provider()
    user_id = uuid4()
    token_response = {
        'access_token': 'at-123',
        'refresh_token': 'rt-123',
        'expires_in': 3600,
    }
    userinfo = {'sub': 'ext-sub-1', 'email': 'a@b.com'}

    fake_user = MagicMock()
    fake_user.id = user_id
    fake_user.accepted_tos = None  # TOS not yet accepted

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'get',
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'link',
            new=AsyncMock(),
        ),
        patch.object(
            oauth_v2.UserStore,
            'create_user',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore,
            'is_user_disabled',
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            oauth_v2.OAuthTokenStore,
            'store_tokens',
            new=AsyncMock(),
        ),
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    assert response.status_code == 302
    location = response.headers['location']
    assert '/accept-tos' in location
    assert 'redirect_url=%2Fdone' in location
    # Cookie is still set (with accepted_tos=False) so the TOS page can accept.
    assert 'openhands_auth' in response.cookies
    record_login.assert_awaited_once()


def test_callback_login_refuses_a_disabled_user(client, jwt_svc, record_login):
    """A disabled user is sent to the login page: no tokens stored, no cookie."""
    # Arrange
    provider = _fake_provider()
    token_response = {
        'access_token': 'at-123',
        'refresh_token': 'rt-123',
        'expires_in': 3600,
    }
    userinfo = {'sub': 'ext-sub-1', 'email': 'a@b.com'}
    fake_user = MagicMock()
    fake_user.id = uuid4()

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'get',
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'link',
            new=AsyncMock(),
        ),
        patch.object(
            oauth_v2.UserStore,
            'create_user',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore,
            'is_user_disabled',
            new=AsyncMock(return_value=True),
        ),
        patch.object(
            oauth_v2.OAuthTokenStore,
            'store_tokens',
            new=AsyncMock(),
        ) as store_tokens,
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )

        # Act
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    # Assert
    assert response.status_code == 302
    assert response.headers['location'].endswith('/login?account_disabled=true')
    assert 'openhands_auth' not in response.cookies
    store_tokens.assert_not_awaited()
    record_login.assert_not_awaited()


def test_callback_login_fails_when_the_login_cannot_be_recorded(
    client, jwt_svc, record_login
):
    """A failed login write is not swallowed, as in the legacy callback."""
    record_login.side_effect = RuntimeError('database unavailable')
    fake_user = MagicMock()
    fake_user.id = uuid4()
    fake_user.accepted_tos = datetime.now(timezone.utc)

    with pytest.raises(RuntimeError, match='database unavailable'):
        _login_callback(
            client,
            jwt_svc,
            _fake_provider(),
            {'sub': 'ext-sub-1', 'email': 'a@b.com'},
            fake_user,
        )


def test_callback_login_refuses_a_new_user_past_the_license_limit(client, jwt_svc):
    """A new user past the seat limit is sent to the login page to read why."""
    # Arrange
    provider = _fake_provider()
    token_response = {
        'access_token': 'at-123',
        'refresh_token': 'rt-123',
        'expires_in': 3600,
    }
    userinfo = {'sub': 'ext-sub-1', 'email': 'a@b.com'}
    fake_user = MagicMock()
    fake_user.id = uuid4()

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'get',
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'link',
            new=AsyncMock(),
        ),
        patch.object(
            oauth_v2.UserStore,
            'create_user',
            new=AsyncMock(side_effect=UserLimitReachedError(1)),
        ),
        patch.object(
            oauth_v2.UserStore,
            'is_user_disabled',
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            oauth_v2.OAuthTokenStore,
            'store_tokens',
            new=AsyncMock(),
        ) as store_tokens,
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )

        # Act
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    # Assert
    assert response.status_code == 302
    assert response.headers['location'].endswith('/login?user_limit_reached=true')
    assert 'openhands_auth' not in response.cookies
    store_tokens.assert_not_awaited()


def test_callback_login_grants_super_admin_for_configured_email(client, jwt_svc):
    """A login whose email is in SUPER_ADMIN_EMAILS is promoted every time.

    Covers both the new-account case and an email added to
    ``SUPER_ADMIN_EMAILS`` after the account already existed -- the callback
    doesn't distinguish the two, it just self-heals on every login.
    """
    provider = _fake_provider()
    user_id = uuid4()
    token_response = {
        'access_token': 'at-123',
        'refresh_token': 'rt-123',
        'expires_in': 3600,
    }
    userinfo = {'sub': 'ext-sub-1', 'email': 'Admin@Example.com'}

    fake_user = MagicMock()
    fake_user.id = user_id
    fake_user.email = 'Admin@Example.com'
    fake_user.accepted_tos = datetime.now(timezone.utc)

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'get',
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'link',
            new=AsyncMock(),
        ),
        patch.object(
            oauth_v2.UserStore,
            'create_user',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore,
            'is_user_disabled',
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            oauth_v2.UserStore,
            'grant_super_admin',
            new=AsyncMock(return_value=fake_user),
        ) as grant_super_admin,
        patch.object(
            oauth_v2.OAuthTokenStore,
            'store_tokens',
            new=AsyncMock(),
        ),
        # Matched case-insensitively against the configured list.
        patch(
            'storage.user_store.SUPER_ADMIN_EMAILS', frozenset({'admin@example.com'})
        ),
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    assert response.status_code == 302
    grant_super_admin.assert_awaited_once_with(str(user_id))


def test_callback_login_skips_super_admin_grant_when_email_not_configured(
    client, jwt_svc
):
    """A login whose email is not in SUPER_ADMIN_EMAILS is left untouched."""
    provider = _fake_provider()
    user_id = uuid4()
    token_response = {
        'access_token': 'at-123',
        'refresh_token': 'rt-123',
        'expires_in': 3600,
    }
    userinfo = {'sub': 'ext-sub-1', 'email': 'a@b.com'}

    fake_user = MagicMock()
    fake_user.id = user_id
    fake_user.email = 'a@b.com'
    fake_user.accepted_tos = datetime.now(timezone.utc)

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'get',
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'link',
            new=AsyncMock(),
        ),
        patch.object(
            oauth_v2.UserStore,
            'create_user',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore,
            'is_user_disabled',
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            oauth_v2.UserStore,
            'grant_super_admin',
            new=AsyncMock(),
        ) as grant_super_admin,
        patch.object(
            oauth_v2.OAuthTokenStore,
            'store_tokens',
            new=AsyncMock(),
        ),
        patch(
            'storage.user_store.SUPER_ADMIN_EMAILS', frozenset({'admin@example.com'})
        ),
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    assert response.status_code == 302
    grant_super_admin.assert_not_awaited()


def _link_state(user_id, *, nonce: str = 'nonce-1', issued_at: float | None = None):
    return oauth_v2._encrypt_state(
        {
            'redirect_url': '/settings',
            'mode': 'link',
            'user_id': str(user_id),
            'nonce': nonce,
            'issued_at': time.time() if issued_at is None else issued_at,
        }
    )


def _nonce_cookie(nonce: str = 'nonce-1') -> dict[str, str]:
    return {'Cookie': f'{oauth_v2.LINK_NONCE_COOKIE}={nonce}'}


def test_callback_link_flow_with_matching_nonce_cookie(client, jwt_svc, record_login):
    provider = _fake_provider()
    user_id = uuid4()
    token_response = {'access_token': 'at', 'refresh_token': 'rt'}
    userinfo = {'sub': 'ext-2'}

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx(token_response, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'link',
            new=AsyncMock(),
        ) as link,
        patch.object(
            oauth_v2.OAuthTokenStore,
            'store_tokens',
            new=AsyncMock(),
        ) as store_tokens,
        patch.object(
            oauth_v2, 'invalidate_user_id_cache', new=AsyncMock()
        ) as invalidate_cache,
    ):
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': _link_state(user_id)},
            headers=_nonce_cookie(),
            follow_redirects=False,
        )

    assert response.status_code == 302
    # No auth cookie on link flow, and the one-shot nonce cookie is cleared.
    assert 'openhands_auth' not in response.cookies
    cleared = SimpleCookie(response.headers['set-cookie'])[oauth_v2.LINK_NONCE_COOKIE]
    assert cleared.value == ''
    assert cleared['max-age'] == '0'
    assert cleared['path'] == '/oauth'
    link.assert_awaited_once_with(
        oauth_provider_id=provider.id, user_id=user_id, external_subject_id='ext-2'
    )
    invalidate_cache.assert_awaited_once_with(ProviderType.GITHUB, 'ext-2')
    store_tokens.assert_awaited_once()
    # Linking a provider is not a sign-in.
    record_login.assert_not_awaited()


JIRA_DC_MAPPING = {'sub': 'key', 'email': 'emailAddress'}
JIRA_DC_USERINFO = {
    'self': 'https://jira.example.com/rest/api/2/user?username=tofarr',
    'key': 'JIRAUSER10501',
    'name': 'tofarr',
    'emailAddress': 'Tim@Example.com',
    'displayName': "Tim O'Farrell",
}


def _login_callback(
    client, jwt_svc, provider, userinfo, fake_user, *, disabled: bool = False
):
    """Run a login-mode callback; return (response, link mock)."""
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx({'access_token': 'at', 'refresh_token': 'rt'}, userinfo),
        patch.object(
            oauth_v2.AuthProviderUserStore, 'get', new=AsyncMock(return_value=None)
        ),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()) as link,
        patch.object(
            oauth_v2.UserStore, 'create_user', new=AsyncMock(return_value=fake_user)
        ),
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore,
            'is_user_disabled',
            new=AsyncMock(return_value=disabled),
        ),
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )
    return response, link


def test_callback_login_reads_identity_from_mapped_claims(client, jwt_svc):
    provider = _fake_provider(
        category='enterprise_sso', is_idp=True, attribute_mapping=JIRA_DC_MAPPING
    )
    fake_user = MagicMock()
    fake_user.id = uuid4()
    fake_user.accepted_tos = datetime.now(timezone.utc)

    response, link = _login_callback(
        client, jwt_svc, provider, JIRA_DC_USERINFO, fake_user
    )

    assert response.status_code == 302
    link.assert_awaited_once_with(
        oauth_provider_id=provider.id,
        user_id=fake_user.id,
        external_subject_id='JIRAUSER10501',
        external_email='tim@example.com',
    )


def test_callback_login_mapped_subject_missing_400(client, jwt_svc):
    provider = _fake_provider(
        category='enterprise_sso', is_idp=True, attribute_mapping=JIRA_DC_MAPPING
    )

    response, link = _login_callback(
        client, jwt_svc, provider, {'id': 42, 'emailAddress': 'a@b.com'}, None
    )

    assert response.status_code == 400
    assert response.json()['detail'] == 'Provider did not return a subject identifier'
    link.assert_not_awaited()


GROUP_ORG_MAPPINGS = [GroupOrgMapping(group='Platform', org_id=uuid4())]
GROUPS_USERINFO = {
    'sub': '00u1',
    'email': 'user@example.com',
    'groups': ['Everyone', 'Platform'],
}


def _group_mapped_provider():
    provider = _fake_provider(category='enterprise_sso', is_idp=True)
    provider.details.group_org_mappings = GROUP_ORG_MAPPINGS
    return provider


def test_callback_login_adds_the_user_to_the_orgs_mapped_to_their_groups(
    client, jwt_svc
):
    provider = _group_mapped_provider()
    fake_user = MagicMock()
    fake_user.id = uuid4()
    fake_user.accepted_tos = datetime.now(timezone.utc)

    with patch.object(
        oauth_v2, '_add_user_to_mapped_orgs', new=AsyncMock()
    ) as add_to_orgs:
        response, _ = _login_callback(
            client, jwt_svc, provider, GROUPS_USERINFO, fake_user
        )

    assert response.status_code == 302
    add_to_orgs.assert_awaited_once_with(
        GROUP_ORG_MAPPINGS, str(fake_user.id), ['Everyone', 'Platform']
    )


def test_callback_login_records_each_org_joined_through_a_mapped_group(client, jwt_svc):
    fake_user = MagicMock()
    fake_user.id = uuid4()
    fake_user.accepted_tos = datetime.now(timezone.utc)
    platform, operations = uuid4(), uuid4()

    with (
        patch.object(
            oauth_v2,
            '_add_user_to_mapped_orgs',
            new=AsyncMock(return_value=[platform, operations]),
        ),
        patch.object(oauth_v2, 'record_member_joined', new=AsyncMock()) as joined,
    ):
        response, _ = _login_callback(
            client, jwt_svc, _group_mapped_provider(), GROUPS_USERINFO, fake_user
        )

    assert response.status_code == 302
    assert joined.await_args_list == [
        call(ANY, fake_user, platform, 'member'),
        call(ANY, fake_user, operations, 'member'),
    ]


def test_callback_login_does_not_add_a_disabled_user_to_mapped_orgs(client, jwt_svc):
    provider = _group_mapped_provider()
    fake_user = MagicMock()
    fake_user.id = uuid4()

    with patch.object(
        oauth_v2, '_add_user_to_mapped_orgs', new=AsyncMock()
    ) as add_to_orgs:
        _login_callback(
            client, jwt_svc, provider, GROUPS_USERINFO, fake_user, disabled=True
        )

    add_to_orgs.assert_not_awaited()


SIGN_IN_USERINFO = {'sub': 'ext-sub-1', 'email': 'a@b.com'}


def test_callback_login_records_the_sign_in_in_the_audit_log(client, jwt_svc):
    # Arrange
    fake_user = MagicMock()
    fake_user.id = uuid4()
    fake_user.accepted_tos = datetime.now(timezone.utc)

    with patch.object(oauth_v2, 'record_auth_event', new=AsyncMock()) as recorded:
        # Act
        _login_callback(client, jwt_svc, _fake_provider(), SIGN_IN_USERINFO, fake_user)

    # Assert
    recorded.assert_awaited_once_with(
        ANY, 'auth.login.succeeded', fake_user, signing_in=True, provider='Github'
    )


def test_callback_login_records_a_disabled_user_as_a_refused_sign_in(client, jwt_svc):
    # Arrange
    fake_user = MagicMock()
    fake_user.id = uuid4()

    with patch.object(oauth_v2, 'record_sign_in_refused', new=AsyncMock()) as refused:
        # Act
        _login_callback(
            client,
            jwt_svc,
            _fake_provider(),
            SIGN_IN_USERINFO,
            fake_user,
            disabled=True,
        )

    # Assert
    refused.assert_awaited_once_with(
        ANY, 'Github', 'account_disabled', user_id=str(fake_user.id)
    )


@pytest.mark.parametrize(
    ('refusal', 'reason'),
    [
        (UserLimitReachedError(1), 'user_limit_reached'),
        (
            oauth_v2.HTTPException(status_code=403, detail='No new registrations'),
            'No new registrations',
        ),
    ],
)
def test_callback_login_records_an_identity_that_is_not_accepted(
    client, jwt_svc, refusal, reason
):
    # Arrange
    with (
        patch.object(
            oauth_v2, '_resolve_or_create_user', new=AsyncMock(side_effect=refusal)
        ),
        patch.object(oauth_v2, 'record_sign_in_refused', new=AsyncMock()) as refused,
        patch.object(oauth_v2, 'record_auth_event', new=AsyncMock()) as recorded,
    ):
        # Act
        _login_callback(client, jwt_svc, _fake_provider(), SIGN_IN_USERINFO, None)

    # Assert
    refused.assert_awaited_once_with(ANY, 'Github', reason, email='a@b.com')
    recorded.assert_not_awaited()


def test_callback_link_flow_does_not_add_the_user_to_mapped_orgs(client, jwt_svc):
    provider = _group_mapped_provider()

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx({'access_token': 'at'}, GROUPS_USERINFO),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()),
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
        patch.object(oauth_v2, 'invalidate_user_id_cache', new=AsyncMock()),
        patch.object(
            oauth_v2, '_add_user_to_mapped_orgs', new=AsyncMock()
        ) as add_to_orgs,
    ):
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': _link_state(uuid4())},
            headers=_nonce_cookie(),
            follow_redirects=False,
        )

    assert response.status_code == 302
    add_to_orgs.assert_not_awaited()


def test_callback_link_flow_records_no_sign_in_in_the_audit_log(client, jwt_svc):
    # Arrange
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=_fake_provider()),
        ),
        _patch_httpx({'access_token': 'at'}, {'sub': 'ext-2'}),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()),
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
        patch.object(oauth_v2, 'invalidate_user_id_cache', new=AsyncMock()),
        patch.object(oauth_v2, 'record_auth_event', new=AsyncMock()) as recorded,
    ):
        # Act
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': _link_state(uuid4())},
            headers=_nonce_cookie(),
            follow_redirects=False,
        )

    # Assert
    assert response.status_code == 302
    recorded.assert_not_awaited()


def test_callback_link_reads_subject_from_mapped_claim(client, jwt_svc):
    provider = _fake_provider(attribute_mapping=JIRA_DC_MAPPING)
    user_id = uuid4()

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx({'access_token': 'at', 'refresh_token': 'rt'}, JIRA_DC_USERINFO),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()) as link,
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
        patch.object(oauth_v2, 'invalidate_user_id_cache', new=AsyncMock()),
    ):
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': _link_state(user_id)},
            headers=_nonce_cookie(),
            follow_redirects=False,
        )

    assert response.status_code == 302
    link.assert_awaited_once_with(
        oauth_provider_id=provider.id,
        user_id=user_id,
        external_subject_id='JIRAUSER10501',
    )


@pytest.mark.parametrize(
    ('headers', 'issued_at', 'detail'),
    [
        pytest.param(
            {}, None, 'Link flow was not started by this browser', id='no-nonce-cookie'
        ),
        pytest.param(
            _nonce_cookie('someone-else'),
            None,
            'Link flow was not started by this browser',
            id='mismatched-nonce',
        ),
        pytest.param(
            _nonce_cookie(),
            time.time() - oauth_v2.LINK_STATE_TTL_SECONDS - 1,
            'Link flow expired; start it again',
            id='expired-state',
        ),
    ],
)
def test_callback_link_rejects_state_not_bound_to_this_browser(
    client, jwt_svc, headers, issued_at, detail
):
    """A link ``start_url`` sent to another browser must not link that
    browser's provider identity to the user named in the state."""
    provider = _fake_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        patch.object(oauth_v2, '_exchange_code', new=AsyncMock()) as exchange,
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()) as link,
        patch.object(
            oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()
        ) as store_tokens,
    ):
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': _link_state(uuid4(), issued_at=issued_at)},
            headers=headers,
            follow_redirects=False,
        )

    assert response.status_code == 400
    assert response.json()['detail'] == detail
    exchange.assert_not_awaited()
    link.assert_not_awaited()
    store_tokens.assert_not_awaited()


# ── callback: ID token claims when there is no userinfo endpoint ──────────


def _id_token(**overrides) -> str:
    claims = {
        'sub': 'entra-sub',
        'aud': 'cid',
        'exp': int(time.time()) + 300,
        'email': 'User@Example.com',
        **overrides,
    }
    return jwt.encode(claims, 'k' * 32, algorithm='HS256')


def _login_without_userinfo_url(client, jwt_svc, token_response: dict):
    """Run a login callback against a provider with no ``userinfo_url``.

    The userinfo GET is canned with a different subject, so a test can tell
    whether the claims came from the ID token or from that endpoint.
    """
    fake_user = MagicMock()
    fake_user.id = uuid4()
    fake_user.accepted_tos = datetime.now(timezone.utc)
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=_fake_provider(userinfo_url=None)),
        ),
        _patch_httpx(token_response, {'sub': 'userinfo-endpoint-sub'}),
        patch.object(
            oauth_v2.AuthProviderUserStore, 'get', new=AsyncMock(return_value=None)
        ),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()) as link,
        patch.object(
            oauth_v2.UserStore,
            'create_user',
            new=AsyncMock(return_value=fake_user),
        ) as create_user,
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore, 'is_user_disabled', new=AsyncMock(return_value=False)
        ),
        patch.object(
            oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()
        ) as store_tokens,
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )
    return response, create_user, link, store_tokens


def test_callback_login_reads_id_token_when_no_userinfo_url(client, jwt_svc):
    response, create_user, link, store_tokens = _login_without_userinfo_url(
        client,
        jwt_svc,
        {'access_token': 'at', 'refresh_token': 'rt', 'id_token': _id_token()},
    )

    assert response.status_code == 302
    assert create_user.await_args.args[1]['email'] == 'user@example.com'
    assert link.await_args.kwargs['external_subject_id'] == 'entra-sub'
    store_tokens.assert_awaited_once()


@pytest.mark.parametrize(
    'id_token',
    [
        pytest.param(_id_token(aud='another-client'), id='wrong-audience'),
        pytest.param(_id_token(exp=int(time.time()) - 600), id='expired'),
        pytest.param(_id_token(sub=None), id='no-subject'),
        pytest.param('not-a-jwt', id='malformed'),
    ],
)
def test_callback_login_rejects_an_invalid_id_token(client, jwt_svc, id_token):
    response, create_user, _, store_tokens = _login_without_userinfo_url(
        client, jwt_svc, {'access_token': 'at', 'id_token': id_token}
    )

    assert response.status_code == 502
    create_user.assert_not_awaited()
    store_tokens.assert_not_awaited()


def test_callback_login_without_userinfo_url_or_id_token_400(client, jwt_svc):
    response, create_user, _, store_tokens = _login_without_userinfo_url(
        client, jwt_svc, {'access_token': 'at'}
    )

    assert response.status_code == 400
    create_user.assert_not_awaited()
    store_tokens.assert_not_awaited()


def test_callback_link_reads_id_token_when_no_userinfo_url(client, jwt_svc):
    user_id = uuid4()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=_fake_provider(userinfo_url=None)),
        ),
        _patch_httpx(
            {'access_token': 'at', 'id_token': _id_token()},
            {'sub': 'userinfo-endpoint-sub'},
        ),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()) as link,
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
        patch.object(oauth_v2, 'invalidate_user_id_cache', new=AsyncMock()),
    ):
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': _link_state(user_id)},
            headers=_nonce_cookie(),
            follow_redirects=False,
        )

    assert response.status_code == 302
    link.assert_awaited_once_with(
        oauth_provider_id=1, user_id=user_id, external_subject_id='entra-sub'
    )


def test_callback_missing_code_400(client, jwt_svc):
    provider = _fake_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get(
            '/oauth/1/callback', params={'state': 'x'}, follow_redirects=False
        )
    assert response.status_code == 400


def test_callback_error_param_400(client, jwt_svc):
    provider = _fake_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        response = client.get(
            '/oauth/1/callback',
            params={'error': 'access_denied'},
            follow_redirects=False,
        )
    assert response.status_code == 400


# ── callback: GitHub App installation redirect (no state) ──────────────────


@contextmanager
def _callback_env(provider, jwt_svc):
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        patch.object(oauth_v2, '_exchange_code', new=AsyncMock()) as exchange,
    ):
        yield exchange


@pytest.mark.parametrize(
    'params',
    [
        {'code': 'c', 'installation_id': '1', 'setup_action': 'install'},
        {'code': 'c', 'installation_id': '1', 'setup_action': 'update'},
        {'code': 'c', 'setup_action': 'request'},
        {'setup_action': 'install'},
    ],
)
def test_callback_github_app_install_without_state_redirects(client, jwt_svc, params):
    with _callback_env(_fake_provider(), jwt_svc) as exchange:
        response = client.get(
            '/oauth/1/callback', params=params, follow_redirects=False
        )
    assert response.status_code == 302
    assert response.headers['location'] == 'https://testserver/settings/integrations'
    assert 'set-cookie' not in response.headers
    exchange.assert_not_awaited()


def test_callback_github_app_install_ignores_redirect_url_param(client, jwt_svc):
    with _callback_env(_fake_provider(), jwt_svc):
        response = client.get(
            '/oauth/1/callback',
            params={
                'code': 'c',
                'setup_action': 'install',
                'redirect_url': 'https://evil.example.com',
                'redirect_uri': 'https://evil.example.com',
                'next': 'https://evil.example.com',
            },
            follow_redirects=False,
        )
    assert response.status_code == 302
    assert response.headers['location'] == 'https://testserver/settings/integrations'


@pytest.mark.parametrize(
    'params',
    [
        {},
        {'code': 'c'},
        {'installation_id': '1'},
        {'code': 'c', 'installation_id': '1'},
        {'code': 'c', 'setup_action': 'unknown'},
    ],
)
def test_callback_without_state_or_setup_action_400(client, jwt_svc, params):
    with _callback_env(_fake_provider(), jwt_svc) as exchange:
        response = client.get(
            '/oauth/1/callback', params=params, follow_redirects=False
        )
    assert response.status_code == 400
    assert response.json()['detail'] == 'Missing code or state in OAuth callback'
    exchange.assert_not_awaited()


def test_callback_with_state_is_not_short_circuited_by_install_params(client, jwt_svc):
    with _callback_env(_fake_provider(), jwt_svc) as exchange:
        response = client.get(
            '/oauth/1/callback',
            params={
                'code': 'c',
                'state': 'garbage',
                'installation_id': '1',
                'setup_action': 'install',
            },
            follow_redirects=False,
        )
    assert response.status_code == 400
    assert response.json()['detail'] == 'Invalid or tampered OAuth state'
    exchange.assert_not_awaited()


@pytest.mark.parametrize(
    ('provider_factory', 'provider_id'),
    [
        (lambda: _fake_provider(provider_id=1, enabled=False), 1),
        (lambda: _fake_saml_provider(), 5),
    ],
)
def test_callback_install_params_still_404_for_unusable_provider(
    client, jwt_svc, provider_factory, provider_id
):
    with _callback_env(provider_factory(), jwt_svc):
        response = client.get(
            f'/oauth/{provider_id}/callback',
            params={'code': 'c', 'installation_id': '1', 'setup_action': 'install'},
            follow_redirects=False,
        )
    assert response.status_code == 404


def test_callback_install_params_with_error_still_400(client, jwt_svc):
    with _callback_env(_fake_provider(), jwt_svc):
        response = client.get(
            '/oauth/1/callback',
            params={
                'error': 'access_denied',
                'installation_id': '1',
                'setup_action': 'install',
            },
            follow_redirects=False,
        )
    assert response.status_code == 400
    assert 'access_denied' in response.json()['detail']


# ── callback: GitLab repo sync ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ('category', 'is_idp', 'flag', 'expect_sync'),
    [
        ('gitlab', False, 'oauth_v2_login_on', True),
        ('github', False, 'oauth_v2_login_on', False),
        ('gitlab', True, 'oauth_v2_login_on', True),
        ('gitlab', False, 'oauth_v2_login_off', False),
    ],
)
def test_callback_link_schedules_gitlab_repo_sync(
    request, client, jwt_svc, category, is_idp, flag, expect_sync
):
    request.getfixturevalue(flag)
    provider = _fake_provider(category=category, is_idp=is_idp)
    user_id = uuid4()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx({'access_token': 'at', 'refresh_token': 'rt'}, {'id': 42}),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()),
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
        patch.object(oauth_v2, 'schedule_gitlab_repo_sync') as schedule_sync,
    ):
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': _link_state(user_id)},
            headers=_nonce_cookie(),
            follow_redirects=False,
        )

    assert response.status_code == 302
    if expect_sync:
        schedule_sync.assert_called_once_with(str(user_id))
    else:
        schedule_sync.assert_not_called()


def test_callback_legacy_keycloak_gitlab_login_syncs_after_storing_real_token(
    oauth_v2_login_on, client, jwt_svc
):
    """The sync reads the GitLab token fetched from Keycloak, so it must start
    only after that token is stored."""
    provider = _fake_provider(
        provider_id=1,
        category='enterprise_sso',
        is_idp=True,
        legacy_keycloak_git_provider_id=42,
    )
    git_provider = _fake_provider(provider_id=42, category='gitlab')
    fake_user = MagicMock()
    fake_user.id = uuid4()
    fake_user.accepted_tos = datetime.now(timezone.utc)
    stored_git_tokens_at_sync: list[int] = []

    _FakeTokenStore.reset()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        _get_by_id_from({1: provider, 42: git_provider}),
        _patch_httpx(
            {'access_token': 'kc-at', 'refresh_token': 'kc-rt'},
            {'sub': 'ext-sub-1', 'email': 'a@b.com'},
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore, 'get', new=AsyncMock(return_value=None)
        ),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()),
        patch.object(
            oauth_v2.UserStore, 'create_user', new=AsyncMock(return_value=fake_user)
        ),
        patch.object(
            oauth_v2.UserStore,
            'get_user_by_id',
            new=AsyncMock(return_value=fake_user),
        ),
        patch.object(
            oauth_v2.UserStore, 'is_user_disabled', new=AsyncMock(return_value=False)
        ),
        patch.object(oauth_v2, 'OAuthTokenStore', _FakeTokenStore),
        patch.object(
            oauth_v2.TokenManager,
            'get_idp_tokens_from_keycloak',
            new=AsyncMock(
                return_value={'access_token': 'gl-at', 'refresh_token': 'gl-rt'}
            ),
        ),
        patch.object(
            oauth_v2,
            'schedule_gitlab_repo_sync',
            side_effect=lambda _user_id: stored_git_tokens_at_sync.append(
                len(_FakeTokenStore.calls_for(42))
            ),
        ) as schedule_sync,
    ):
        state = oauth_v2._encrypt_state(
            {'redirect_url': '/done', 'mode': 'login', 'nonce': 'n'}
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    assert response.status_code == 302
    schedule_sync.assert_called_once_with(str(fake_user.id))
    assert stored_git_tokens_at_sync == [1]


def test_callback_link_missing_user_id_in_state_400(client, jwt_svc):
    provider = _fake_provider()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_httpx({'access_token': 'at'}, {'sub': 'x'}),
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
    ):
        state = oauth_v2._encrypt_state(
            {
                'redirect_url': '/s',
                'mode': 'link',
                'nonce': 'nonce-1',
                'issued_at': time.time(),
            }
        )
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            headers=_nonce_cookie(),
            follow_redirects=False,
        )
    assert response.status_code == 400
    assert response.json()['detail'] == 'Link flow missing user_id in state'


# ── link (authenticated) ────────────────────────────────────────────────


def _patch_legacy_idp(legacy_idp=None):
    """The Keycloak federated login row ``POST /oauth/{id}/link`` looks up."""
    return patch.object(
        oauth_v2.AuthProviderStore,
        'get_enabled_legacy_keycloak_idp',
        new=AsyncMock(return_value=legacy_idp),
    )


def test_link_requires_auth(app, client, jwt_svc):
    with patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc):
        _override_user_context(app, None)
        response = client.post('/oauth/1/link')
    assert response.status_code == 401


@pytest.mark.parametrize(
    ('category', 'expected_status'),
    [('enterprise_sso', 400), ('github', 200)],
)
def test_link_idp_provider_only_if_git_provider(
    app, client, jwt_svc, category, expected_status
):
    provider = _fake_provider(category=category, is_idp=True)
    user_id = uuid4()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_legacy_idp(),
    ):
        _override_user_context(app, user_id)
        response = client.post('/oauth/1/link')
    assert response.status_code == expected_status


def test_link_unknown_provider_kind_404(app, client, jwt_svc):
    provider = _fake_unknown_kind_provider()
    provider.is_idp = False
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        _override_user_context(app, uuid4())
        response = client.post('/oauth/6/link')
    assert response.status_code == 404


def test_link_returns_start_url(app, client, jwt_svc):
    provider = _fake_provider()
    user_id = uuid4()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_legacy_idp(),
    ):
        _override_user_context(app, user_id)
        response = client.post('/oauth/1/link')
        assert response.status_code == 200
        start_url = urlsplit(response.json()['start_url'])
        query = parse_qs(start_url.query)
        state = oauth_v2._decrypt_state(query['state'][0])

    # The browser goes straight to the provider with a state the callback
    # accepts in link mode: it must carry the signed-in user's id.
    assert f'{start_url.scheme}://{start_url.netloc}{start_url.path}' == (
        'https://example.com/auth'
    )
    assert query['redirect_uri'] == ['https://testserver/oauth/1/callback']
    assert 'prompt' not in query
    assert state['mode'] == 'link'
    assert state['user_id'] == str(user_id)
    assert state['redirect_url'] == 'https://testserver/settings/integrations'
    assert time.time() - state['issued_at'] < 60

    # The state is bound to this browser by a nonce cookie the provider's
    # cross-site redirect back to the callback still carries.
    cookie = SimpleCookie(response.headers['set-cookie'])[oauth_v2.LINK_NONCE_COOKIE]
    assert cookie.value == state['nonce']
    assert len(state['nonce']) >= 32
    assert cookie['httponly'] is True
    assert cookie['secure'] is True
    assert cookie['samesite'].lower() == 'lax'
    assert cookie['path'] == '/oauth'
    assert cookie['max-age'] == str(oauth_v2.LINK_NONCE_COOKIE_MAX_AGE)
    assert oauth_v2.LINK_NONCE_COOKIE_MAX_AGE > oauth_v2.LINK_STATE_TTL_SECONDS


def test_link_start_url_completes_in_the_browser_that_started_it(app, jwt_svc):
    # https, so the jar sends the Secure nonce cookie back; it applies Path too.
    client = TestClient(app, base_url='https://testserver')
    provider = _fake_provider()
    user_id = uuid4()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _patch_legacy_idp(),
        _patch_httpx({'access_token': 'at', 'refresh_token': 'rt'}, {'id': 42}),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()) as link,
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
    ):
        _override_user_context(app, user_id)
        start = client.post('/oauth/1/link')
        state = parse_qs(urlsplit(start.json()['start_url']).query)['state'][0]
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': state},
            follow_redirects=False,
        )

    assert response.status_code == 302
    link.assert_awaited_once_with(
        oauth_provider_id=provider.id, user_id=user_id, external_subject_id='42'
    )


def _legacy_login_provider():
    return _fake_provider(
        provider_id=7,
        category='enterprise_sso',
        is_idp=True,
        legacy_keycloak_git_provider_id=42,
        base_url='https://kc.example.com',
    )


def test_link_uses_keycloak_federated_login_row_when_present(app, client, jwt_svc):
    """The git app only has Keycloak's callback URLs registered, so the link
    flow goes through the login row that federates it via Keycloak."""
    git_provider = _fake_provider(provider_id=42)
    legacy_idp = _legacy_login_provider()
    user_id = uuid4()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=git_provider),
        ),
        _patch_legacy_idp(legacy_idp) as get_legacy_idp,
    ):
        _override_user_context(app, user_id)
        response = client.post('/oauth/42/link')
        start_url = urlsplit(response.json()['start_url'])
        query = parse_qs(start_url.query)
        state = oauth_v2._decrypt_state(query['state'][0])

    assert response.status_code == 200
    get_legacy_idp.assert_awaited_once_with(42)
    assert f'{start_url.scheme}://{start_url.netloc}{start_url.path}' == (
        'https://kc.example.com/oauth/authorize'
    )
    assert query['redirect_uri'] == ['https://testserver/oauth/7/callback']
    assert query['prompt'] == ['login']
    assert state['mode'] == 'link'
    assert state['user_id'] == str(user_id)
    cookie = SimpleCookie(response.headers['set-cookie'])[oauth_v2.LINK_NONCE_COOKIE]
    assert cookie.value == state['nonce']


def _legacy_link_callback(
    client,
    jwt_svc,
    *,
    user_id,
    subject_owner=None,
    own_link=None,
    broker_tokens=None,
):
    """Run a link-mode callback on the Keycloak federated login row (id 7).

    Returns ``(response, link mock, token store class)``.
    """
    _FakeTokenStore.reset()
    git_provider = _fake_provider(provider_id=42, category='github')
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        _get_by_id_from({7: _legacy_login_provider(), 42: git_provider}),
        _patch_httpx(
            {'access_token': 'kc-at', 'refresh_token': 'kc-rt'}, {'sub': 'kc-1'}
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'get',
            new=AsyncMock(return_value=subject_owner),
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'get_by_user',
            new=AsyncMock(return_value=own_link),
        ),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()) as link,
        patch.object(oauth_v2, 'invalidate_user_id_cache', new=AsyncMock()),
        patch.object(oauth_v2, 'OAuthTokenStore', _FakeTokenStore),
        patch.object(
            oauth_v2.TokenManager,
            'get_idp_tokens_from_keycloak',
            new=AsyncMock(return_value=broker_tokens),
        ),
    ):
        response = client.get(
            '/oauth/7/callback',
            params={'code': 'c', 'state': _link_state(user_id)},
            headers=_nonce_cookie(),
            follow_redirects=False,
        )
    return response, link


_BROKER_TOKENS = {
    'access_token': 'gh-at',
    'refresh_token': 'gh-rt',
    'access_token_expires_at': 0,
    'refresh_token_expires_at': 0,
}


@pytest.mark.parametrize('existing', ['none', 'same_subject_and_user'])
def test_callback_link_legacy_keycloak_stores_real_git_token(client, jwt_svc, existing):
    user_id = uuid4()
    link_row = SimpleNamespace(user_id=user_id, external_subject_id='kc-1')
    response, link = _legacy_link_callback(
        client,
        jwt_svc,
        user_id=user_id,
        subject_owner=link_row if existing != 'none' else None,
        own_link=link_row if existing != 'none' else None,
        broker_tokens=_BROKER_TOKENS,
    )

    assert response.status_code == 302
    link.assert_awaited_once_with(
        oauth_provider_id=7, user_id=user_id, external_subject_id='kc-1'
    )
    git_calls = _FakeTokenStore.calls_for(42)
    assert len(git_calls) == 1
    assert git_calls[0].kwargs['access_token'] == 'gh-at'


@pytest.mark.parametrize(
    ('subject_owner_is_other_user', 'own_link_subject'),
    [(True, None), (False, 'kc-other')],
)
def test_callback_link_legacy_keycloak_rejects_other_identity(
    client, jwt_svc, subject_owner_is_other_user, own_link_subject
):
    """``link()`` re-points an existing subject to the linking user, so an
    identity that belongs to someone else, or a second identity for this
    user, must be refused before anything is written."""
    user_id = uuid4()
    response, link = _legacy_link_callback(
        client,
        jwt_svc,
        user_id=user_id,
        subject_owner=(
            SimpleNamespace(user_id=uuid4(), external_subject_id='kc-1')
            if subject_owner_is_other_user
            else None
        ),
        own_link=(
            SimpleNamespace(user_id=user_id, external_subject_id=own_link_subject)
            if own_link_subject
            else None
        ),
        broker_tokens=_BROKER_TOKENS,
    )

    assert response.status_code == 403
    link.assert_not_awaited()
    assert _FakeTokenStore.calls_for(7) == []
    assert _FakeTokenStore.calls_for(42) == []


@pytest.mark.parametrize('broker_tokens', [None, {}])
def test_callback_link_legacy_keycloak_fails_when_git_token_not_stored(
    client, jwt_svc, broker_tokens
):
    """Unlike login, a reconnect that stores no real token must not report
    success: the card would still be marked as needing a reconnect."""
    response, _ = _legacy_link_callback(
        client, jwt_svc, user_id=uuid4(), broker_tokens=broker_tokens
    )

    assert response.status_code == 502
    assert _FakeTokenStore.calls_for(42) == []


# ── unlink ───────────────────────────────────────────────────────────────


def test_unlink_requires_auth(app, client, jwt_svc):
    with patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc):
        _override_user_context(app, None)
        response = client.delete('/oauth/1')
    assert response.status_code == 401


def test_unlink_idp_400(app, client, jwt_svc):
    provider = _fake_provider(is_idp=True)
    user_id = uuid4()
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
    ):
        _override_user_context(app, user_id)
        response = client.delete('/oauth/1')
    assert response.status_code == 400


def test_unlink_git_provider(app, client, jwt_svc):
    provider = _fake_provider()
    user_id = uuid4()
    link_row = MagicMock()
    link_row.external_subject_id = 'ext-1'
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'get_by_user',
            new=AsyncMock(return_value=link_row),
        ),
        patch.object(
            oauth_v2.AuthProviderUserStore,
            'unlink',
            new=AsyncMock(),
        ) as unlink,
        patch.object(
            oauth_v2.OAuthTokenStore,
            'delete_tokens',
            new=AsyncMock(),
        ) as delete_tokens,
        patch.object(
            oauth_v2, 'invalidate_user_id_cache', new=AsyncMock()
        ) as invalidate_cache,
    ):
        _override_user_context(app, user_id)
        response = client.delete('/oauth/1')
    assert response.status_code == 204
    unlink.assert_awaited_once()
    invalidate_cache.assert_awaited_once_with(ProviderType.GITHUB, 'ext-1')
    delete_tokens.assert_awaited_once()


# ── Bitbucket userinfo: two-step lookups ──────────────────────────────────

_REAL_ASYNC_CLIENT = httpx.AsyncClient


@contextmanager
def _provider_http(handler):
    """Route the module's outbound HTTP to ``handler``; yield the requests seen."""
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def _ctor(*args, **kwargs):
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(_record))

    with patch('server.routes.oauth_v2.httpx.AsyncClient', side_effect=_ctor):
        yield seen


BBDC_API = 'https://bb.example.com/rest/api/1.0'
BBDC_TIM = {
    'name': 'tim@example.com',
    'emailAddress': 'Tim@Example.com',
    'id': 42,
    'displayName': 'Tim',
    'active': True,
    'slug': 'tim_example.com',
}
# ``filter`` also matches display names and emails, so other users come back.
BBDC_TIMOTHY = {
    'name': 'tim@example.com.au',
    'emailAddress': 'tim@example.com.au',
    'id': 7,
    'displayName': 'Timothy',
    'active': True,
    'slug': 'tim_example.com.au',
}


def _bbdc_provider(userinfo_url: str = f'{BBDC_API}/users/current'):
    return _fake_provider(category='bitbucket_data_center', userinfo_url=userinfo_url)


def _bbdc_handler(user_pages: list[list[dict]], headers: dict[str, str]):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers['Authorization'] == 'Bearer at'
        if request.url.path.endswith('/application-properties'):
            return httpx.Response(200, json={'version': '9.4.0'}, headers=headers)
        if request.url.path.endswith('/users'):
            start = int(request.url.params.get('start', 0))
            return httpx.Response(
                200,
                json={
                    'values': user_pages[start],
                    'isLastPage': start == len(user_pages) - 1,
                    'nextPageStart': start + 1,
                },
            )
        return httpx.Response(404)

    return handler


async def test_bitbucket_dc_userinfo_matches_user_by_x_auserid():
    handler = _bbdc_handler(
        [[BBDC_TIMOTHY, BBDC_TIM]],
        {'X-AUSERNAME': 'tim%40example.com', 'X-AUSERID': '42'},
    )
    with _provider_http(handler) as seen:
        claims = await oauth_v2._get_userinfo(_bbdc_provider(), {}, 'at')

    assert claims == {'sub': '42', 'email': 'Tim@Example.com', 'email_verified': None}
    assert [str(r.url) for r in seen] == [
        f'{BBDC_API}/application-properties',
        f'{BBDC_API}/users?filter=tim%40example.com&limit=100',
    ]


async def test_bitbucket_dc_userinfo_matches_by_username_without_x_auserid():
    handler = _bbdc_handler(
        [[BBDC_TIMOTHY, BBDC_TIM]], {'X-AUSERNAME': 'Tim%40Example.com'}
    )
    with _provider_http(handler):
        claims = await oauth_v2._get_userinfo(_bbdc_provider(), {}, 'at')

    assert claims['sub'] == '42'


async def test_bitbucket_dc_userinfo_follows_user_pages():
    handler = _bbdc_handler(
        [[BBDC_TIMOTHY], [BBDC_TIM]],
        {'X-AUSERNAME': 'tim%40example.com', 'X-AUSERID': '42'},
    )
    with _provider_http(handler) as seen:
        claims = await oauth_v2._get_userinfo(_bbdc_provider(), {}, 'at')

    assert claims['sub'] == '42'
    assert seen[-1].url.params['start'] == '1'


async def test_bitbucket_dc_userinfo_keeps_server_context_path():
    api = 'https://example.com/bitbucket/rest/api/1.0'
    handler = _bbdc_handler(
        [[BBDC_TIM]], {'X-AUSERNAME': 'tim%40example.com', 'X-AUSERID': '42'}
    )
    with _provider_http(handler) as seen:
        await oauth_v2._get_userinfo(_bbdc_provider(f'{api}/users/current'), {}, 'at')

    assert {r.url.path for r in seen} == {
        '/bitbucket/rest/api/1.0/application-properties',
        '/bitbucket/rest/api/1.0/users',
    }


@pytest.mark.parametrize(
    ('user_pages', 'headers'),
    [
        pytest.param(
            [[BBDC_TIMOTHY]],
            {'X-AUSERNAME': 'tim%40example.com', 'X-AUSERID': '42'},
            id='no-user-with-that-id',
        ),
        pytest.param(
            [[BBDC_TIMOTHY]], {'X-AUSERNAME': 'tim%40example.com'}, id='no-exact-name'
        ),
        pytest.param([[BBDC_TIM]], {}, id='no-x-ausername'),
    ],
)
async def test_bitbucket_dc_userinfo_unidentified_user_502(user_pages, headers):
    with _provider_http(_bbdc_handler(user_pages, headers)):
        with pytest.raises(oauth_v2.HTTPException) as exc_info:
            await oauth_v2._get_userinfo(_bbdc_provider(), {}, 'at')

    assert exc_info.value.status_code == 502


async def test_bitbucket_dc_userinfo_rejected_token_502():
    with _provider_http(lambda request: httpx.Response(401)) as seen:
        with pytest.raises(oauth_v2.HTTPException) as exc_info:
            await oauth_v2._get_userinfo(_bbdc_provider(), {}, 'at')

    assert exc_info.value.status_code == 502
    assert len(seen) == 1


async def test_bitbucket_dc_userinfo_url_outside_rest_api_400():
    with _provider_http(lambda request: httpx.Response(200)) as seen:
        with pytest.raises(oauth_v2.HTTPException) as exc_info:
            await oauth_v2._get_userinfo(
                _bbdc_provider('https://bb.example.com/whoami'), {}, 'at'
            )

    assert exc_info.value.status_code == 400
    assert seen == []


def _bitbucket_handler(emails_status: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers['Authorization'] == 'Bearer at'
        if request.url.path == '/2.0/user':
            return httpx.Response(
                200,
                json={
                    'account_id': '557058:abc',
                    'uuid': '{9339e48a-0000}',
                    'username': 'tim',
                    'display_name': 'Tim',
                },
            )
        if request.url.path == '/2.0/user/emails':
            return httpx.Response(
                emails_status,
                json={
                    'values': [
                        {
                            'email': 'old@example.com',
                            'is_primary': False,
                            'is_confirmed': True,
                        },
                        {
                            'email': 'new@example.com',
                            'is_primary': True,
                            'is_confirmed': False,
                        },
                        {
                            'email': 'tim@example.com',
                            'is_primary': True,
                            'is_confirmed': True,
                        },
                    ]
                },
            )
        return httpx.Response(404)

    return handler


async def test_bitbucket_userinfo_reads_account_id_and_primary_email():
    provider = _fake_provider(
        category='bitbucket', userinfo_url='https://api.bitbucket.org/2.0/user'
    )
    with _provider_http(_bitbucket_handler()) as seen:
        claims = await oauth_v2._get_userinfo(provider, {}, 'at')

    assert claims == {
        'sub': '557058:abc',
        'email': 'tim@example.com',
        'email_verified': True,
    }
    assert [r.url.path for r in seen] == ['/2.0/user', '/2.0/user/emails']


async def test_bitbucket_userinfo_emails_failure_502():
    provider = _fake_provider(
        category='bitbucket', userinfo_url='https://api.bitbucket.org/2.0/user'
    )
    with _provider_http(_bitbucket_handler(emails_status=403)):
        with pytest.raises(oauth_v2.HTTPException) as exc_info:
            await oauth_v2._get_userinfo(provider, {}, 'at')

    assert exc_info.value.status_code == 502


def test_callback_link_bitbucket_dc_stores_numeric_user_id(client, jwt_svc):
    """Webhooks look a mentioner up by their numeric id, so the link must
    carry it rather than fall back to the OpenHands user id."""
    provider = _bbdc_provider()
    user_id = uuid4()
    userinfo = _bbdc_handler(
        [[BBDC_TIM]], {'X-AUSERNAME': 'tim%40example.com', 'X-AUSERID': '42'}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/token':
            return httpx.Response(200, json={'access_token': 'at'})
        return userinfo(request)

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch.object(
            oauth_v2.AuthProviderStore,
            'get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        _provider_http(handler),
        patch.object(oauth_v2.AuthProviderUserStore, 'link', new=AsyncMock()) as link,
        patch.object(oauth_v2.OAuthTokenStore, 'store_tokens', new=AsyncMock()),
        patch.object(
            oauth_v2, 'invalidate_user_id_cache', new=AsyncMock()
        ) as invalidate_cache,
    ):
        response = client.get(
            '/oauth/1/callback',
            params={'code': 'c', 'state': _link_state(user_id)},
            headers=_nonce_cookie(),
            follow_redirects=False,
        )

    assert response.status_code == 302
    link.assert_awaited_once_with(
        oauth_provider_id=provider.id, user_id=user_id, external_subject_id='42'
    )
    invalidate_cache.assert_awaited_once_with(ProviderType.BITBUCKET_DATA_CENTER, '42')
