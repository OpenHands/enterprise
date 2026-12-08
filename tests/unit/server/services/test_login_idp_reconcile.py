"""Real-DB tests for the startup reconciliation of Keycloak login IDP rows."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from keycloak.exceptions import KeycloakGetError
from sqlalchemy import select

from openhands.app_server.integrations.service_types import ProviderType
from server.auth import constants
from server.services.login_idp_reconcile import reconcile_login_idps
from storage.auth_provider import AuthProvider
from storage.auth_provider_details import OAuthProviderDetails, SamlProviderDetails


@pytest.fixture(autouse=True)
def keycloak_settings(monkeypatch):
    monkeypatch.setattr(
        constants, 'KEYCLOAK_SERVER_URL_EXT', 'https://auth.example.com'
    )
    monkeypatch.setattr(constants, 'KEYCLOAK_REALM_NAME', 'allhands')
    monkeypatch.setattr(constants, 'KEYCLOAK_CLIENT_ID', 'kc-client')
    monkeypatch.setattr(constants, 'KEYCLOAK_CLIENT_SECRET', 'kc-secret')
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', '')
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', '')
    monkeypatch.delenv('ENTERPRISE_SSO_DISPLAY_NAME', raising=False)


class FakeKeycloakAdmin:
    """The realm's identity providers, answering like Keycloak's admin API."""

    def __init__(self) -> None:
        self.identity_providers: dict[str, bool] = {
            'enterprise_sso': True,
            'azure_devops': True,
        }
        self.failure: KeycloakGetError | None = None
        self.looked_up: list[str] = []

    async def a_get_idp(self, idp_alias: str) -> dict:
        self.looked_up.append(idp_alias)
        if self.failure is not None:
            raise self.failure
        if idp_alias not in self.identity_providers:
            raise KeycloakGetError('Identity provider not found', response_code=404)
        return {'alias': idp_alias, 'enabled': self.identity_providers[idp_alias]}


@pytest.fixture(autouse=True)
def keycloak_admin():
    admin = FakeKeycloakAdmin()
    with patch('server.services.login_idp_reconcile.get_keycloak_admin', lambda: admin):
        yield admin


@pytest.fixture(autouse=True)
def reconcile_db(async_session_maker):
    with patch(
        'server.services.login_idp_reconcile.a_session_maker', async_session_maker
    ):
        yield


def _add(session_maker, **fields) -> int:
    with session_maker() as session:
        row = AuthProvider(allow_registration=True, **fields)
        session.add(row)
        session.commit()
        return row.id


def _git_row(session_maker) -> int:
    return _add(
        session_maker,
        title='Azure DevOps',
        is_idp=False,
        details=OAuthProviderDetails(
            provider_type=ProviderType.AZURE_DEVOPS, client_id='az-client'
        ),
    )


def _keycloak_row(session_maker, *, hint: str, enabled: bool = True, **details) -> int:
    return _add(
        session_maker,
        title='Existing',
        is_idp=True,
        enabled=enabled,
        details=OAuthProviderDetails(
            provider_type=ProviderType.ENTERPRISE_SSO,
            client_id='kc-client',
            authorization_url=f'https://kc/auth?kc_idp_hint={hint}',
            **details,
        ),
    )


def _login_rows(session_maker) -> list[AuthProvider]:
    with session_maker() as session:
        return list(
            session.scalars(
                select(AuthProvider)
                .where(AuthProvider.is_idp.is_(True))
                .order_by(AuthProvider.id)
            )
        )


async def test_does_nothing_when_no_login_setting_is_on(session_maker):
    assert await reconcile_login_idps() == []
    assert _login_rows(session_maker) == []


@pytest.mark.parametrize('enable_value', ['true', '1', 'TRUE', 'yes', 'enabled'])
async def test_creates_missing_enterprise_sso_row(
    monkeypatch, session_maker, enable_value
):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', enable_value)
    monkeypatch.setenv('ENTERPRISE_SSO_DISPLAY_NAME', 'Acme SSO')

    assert await reconcile_login_idps() == ['enterprise_sso']

    (row,) = _login_rows(session_maker)
    assert row.title == 'Acme SSO'
    assert row.enabled is True
    assert row.allow_registration is True
    assert row.allow_match_by_email is True
    assert row.icon.startswith('<svg')
    details = row.details
    assert isinstance(details, OAuthProviderDetails)
    assert details.provider_type == ProviderType.ENTERPRISE_SSO
    assert details.legacy_keycloak_git_provider_id is None
    assert details.client_id == 'kc-client'
    assert details.client_secret.get_secret_value() == 'kc-secret'
    assert details.authorization_url == (
        'https://auth.example.com/realms/allhands/protocol/openid-connect/auth'
        '?kc_idp_hint=enterprise_sso'
    )
    assert details.token_url.endswith('/protocol/openid-connect/token')
    assert details.userinfo_url.endswith('/protocol/openid-connect/userinfo')


async def test_enterprise_sso_row_defaults_its_title(monkeypatch, session_maker):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')

    await reconcile_login_idps()

    (row,) = _login_rows(session_maker)
    assert row.title == 'Company SSO'


@pytest.mark.parametrize('enable_value', ['false', 'FALSE', '0', 'no', 'off', ' '])
async def test_enterprise_sso_is_not_created_when_disabled(
    monkeypatch, session_maker, enable_value
):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', enable_value)

    assert await reconcile_login_idps() == []
    assert _login_rows(session_maker) == []


async def test_a_second_run_creates_nothing(monkeypatch, session_maker):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    _git_row(session_maker)

    assert await reconcile_login_idps() == ['enterprise_sso', 'azure_devops']
    assert await reconcile_login_idps() == []

    assert len(_login_rows(session_maker)) == 2


async def test_enterprise_sso_keeps_a_disabled_existing_row(monkeypatch, session_maker):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')
    existing = _keycloak_row(session_maker, hint='enterprise_sso', enabled=False)

    assert await reconcile_login_idps() == []

    (row,) = _login_rows(session_maker)
    assert (row.id, row.enabled, row.title) == (existing, False, 'Existing')


async def test_enterprise_sso_is_skipped_when_a_saml_login_row_exists(
    monkeypatch, session_maker
):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')
    existing = _add(
        session_maker,
        title='Our SAML',
        is_idp=True,
        enabled=True,
        details=SamlProviderDetails(),
    )

    assert await reconcile_login_idps() == []

    assert [r.id for r in _login_rows(session_maker)] == [existing]


async def test_enterprise_sso_ignores_other_keycloak_login_rows(
    monkeypatch, session_maker
):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')
    _keycloak_row(session_maker, hint='github')

    assert await reconcile_login_idps() == ['enterprise_sso']

    assert len(_login_rows(session_maker)) == 2


async def test_creates_missing_azure_devops_row_for_the_git_provider(
    monkeypatch, session_maker
):
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    git_id = _git_row(session_maker)

    assert await reconcile_login_idps() == ['azure_devops']

    (row,) = _login_rows(session_maker)
    assert row.title == 'Log in with Azure DevOps'
    assert row.enabled is True
    assert row.color == '#0078D4'
    details = row.details
    assert isinstance(details, OAuthProviderDetails)
    assert details.provider_type == ProviderType.ENTERPRISE_SSO
    assert details.legacy_keycloak_git_provider_id == git_id
    assert details.client_id == 'kc-client'
    assert details.client_secret.get_secret_value() == 'kc-secret'
    assert details.authorization_url == (
        'https://auth.example.com/realms/allhands/protocol/openid-connect/auth'
        '?kc_idp_hint=azure_devops'
    )


async def test_azure_devops_points_at_the_lowest_id_git_provider(
    monkeypatch, session_maker
):
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    first = _git_row(session_maker)
    _git_row(session_maker)

    await reconcile_login_idps()

    (row,) = _login_rows(session_maker)
    assert row.details.legacy_keycloak_git_provider_id == first


async def test_azure_devops_is_skipped_without_a_git_provider_row(
    monkeypatch, session_maker
):
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')

    assert await reconcile_login_idps() == []
    assert _login_rows(session_maker) == []


async def test_azure_devops_is_not_created_when_the_setting_is_off(session_maker):
    _git_row(session_maker)

    assert await reconcile_login_idps() == []
    assert _login_rows(session_maker) == []


async def test_azure_devops_keeps_a_disabled_existing_row(monkeypatch, session_maker):
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    _git_row(session_maker)
    existing = _keycloak_row(session_maker, hint='azure_devops', enabled=False)

    assert await reconcile_login_idps() == []

    (row,) = _login_rows(session_maker)
    assert (row.id, row.enabled) == (existing, False)


async def test_azure_devops_keeps_a_row_that_names_the_git_provider(
    monkeypatch, session_maker
):
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    git_id = _git_row(session_maker)
    existing = _keycloak_row(
        session_maker, hint='custom', legacy_keycloak_git_provider_id=git_id
    )

    assert await reconcile_login_idps() == []

    assert [r.id for r in _login_rows(session_maker)] == [existing]


async def test_azure_devops_keeps_a_direct_azure_login_row(monkeypatch, session_maker):
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    _git_row(session_maker)
    existing = _add(
        session_maker,
        title='Azure direct',
        is_idp=True,
        enabled=True,
        details=OAuthProviderDetails(
            provider_type=ProviderType.AZURE_DEVOPS, client_id='az-client'
        ),
    )

    assert await reconcile_login_idps() == []

    assert [r.id for r in _login_rows(session_maker)] == [existing]


@pytest.mark.parametrize(
    'name, value',
    [
        ('KEYCLOAK_CLIENT_ID', ''),
        ('KEYCLOAK_REALM_NAME', ''),
        ('KEYCLOAK_SERVER_URL_EXT', 'https:'),
    ],
)
async def test_nothing_is_created_without_a_keycloak_client(
    monkeypatch, session_maker, name, value
):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    _git_row(session_maker)
    monkeypatch.setattr(constants, name, value)

    assert await reconcile_login_idps() == []
    assert _login_rows(session_maker) == []


async def test_concurrent_runs_create_one_row(monkeypatch, session_maker):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    _git_row(session_maker)

    results = await asyncio.gather(*(reconcile_login_idps() for _ in range(4)))

    assert sorted(len(created) for created in results) == [0, 0, 0, 2]
    assert len(_login_rows(session_maker)) == 2


@pytest.mark.parametrize(
    'alias, setting, existing',
    [
        ('enterprise_sso', ('ENABLE_ENTERPRISE_SSO', 'true'), None),
        ('azure_devops', ('AZURE_DEVOPS_CLIENT_ID', 'az-client'), _git_row),
    ],
)
async def test_no_row_when_keycloak_disables_the_identity_provider(
    monkeypatch, session_maker, keycloak_admin, alias, setting, existing
):
    monkeypatch.setattr(constants, *setting)
    if existing:
        existing(session_maker)
    keycloak_admin.identity_providers[alias] = False

    assert await reconcile_login_idps() == []
    assert _login_rows(session_maker) == []

    keycloak_admin.identity_providers[alias] = True
    assert await reconcile_login_idps() == [alias]


@pytest.mark.parametrize(
    'alias, setting, existing',
    [
        ('enterprise_sso', ('ENABLE_ENTERPRISE_SSO', 'true'), None),
        ('azure_devops', ('AZURE_DEVOPS_CLIENT_ID', 'az-client'), _git_row),
    ],
)
async def test_no_row_when_keycloak_has_no_such_identity_provider(
    monkeypatch, session_maker, keycloak_admin, alias, setting, existing
):
    monkeypatch.setattr(constants, *setting)
    if existing:
        existing(session_maker)
    del keycloak_admin.identity_providers[alias]

    assert await reconcile_login_idps() == []
    assert _login_rows(session_maker) == []


async def test_a_disabled_identity_provider_only_blocks_its_own_row(
    monkeypatch, session_maker, keycloak_admin
):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    _git_row(session_maker)
    keycloak_admin.identity_providers['enterprise_sso'] = False

    assert await reconcile_login_idps() == ['azure_devops']


async def test_a_failed_keycloak_lookup_creates_nothing_and_raises(
    monkeypatch, session_maker, keycloak_admin
):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')
    keycloak_admin.failure = KeycloakGetError('boom', response_code=500)

    with pytest.raises(KeycloakGetError):
        await reconcile_login_idps()

    assert _login_rows(session_maker) == []


async def test_keycloak_is_not_asked_when_the_rows_already_exist(
    monkeypatch, session_maker, keycloak_admin
):
    monkeypatch.setattr(constants, 'ENABLE_ENTERPRISE_SSO', 'true')
    monkeypatch.setattr(constants, 'AZURE_DEVOPS_CLIENT_ID', 'az-client')
    _git_row(session_maker)
    await reconcile_login_idps()
    keycloak_admin.looked_up.clear()

    assert await reconcile_login_idps() == []

    assert keycloak_admin.looked_up == []


async def test_keycloak_is_not_asked_when_no_setting_is_on(keycloak_admin):
    await reconcile_login_idps()

    assert keycloak_admin.looked_up == []
