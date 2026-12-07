"""Keep the Keycloak-backed login IDP rows in step with the environment.

Migrations 218 (Enterprise SSO) and 232 (Azure DevOps) seed these login rows
once, from the environment of the process that ran them. An install whose
migration environment lacked the settings, or that turned the feature on in
the Replicated config afterwards, never got the row, and OAuth v2 login then
hides a sign-in option the legacy login page showed.

``reconcile_login_idps`` runs at startup, where the settings are the ones the
installation currently has, and creates a missing row. It never changes or
re-enables an existing row, so an admin who disabled or edited one keeps that
choice. To stop offering a provider, disable its row: a deleted row comes back
at the next start while its setting is still on.

A row is created only if Keycloak has an enabled identity provider under the
row's alias: a button that leads to a missing or disabled identity provider
cannot sign anyone in.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

from keycloak.exceptions import KeycloakGetError
from pydantic import SecretStr
from sqlalchemy import ColumnElement, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth import constants
from server.auth.keycloak_manager import get_keycloak_admin
from storage.auth_provider import AuthProvider
from storage.auth_provider_details import OAuthProviderDetails, SamlProviderDetails
from storage.database import a_session_maker

# Serializes the check-then-insert when several replicas start together.
_LOGIN_IDP_RECONCILIATION_LOCK_ID = 865115708052677402

_ENTERPRISE_SSO_HINT = ProviderType.ENTERPRISE_SSO.value
_ENTERPRISE_SSO_DEFAULT_TITLE = 'Company SSO'
_ENTERPRISE_SSO_COLOR = '#4F46E5'
_ENTERPRISE_SSO_ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="22" height="22" '
    'viewBox="0 0 24 24" fill="none"><path fill="#FFFFFF" d="M12 1 3 5v6c0 '
    '5.55 3.84 10.74 9 12 5.16-1.26 9-6.45 9-12V5l-9-4zm0 10.99h7c-.53 '
    '4.12-3.28 7.79-7 8.94V12H5V6.3l7-3.11v8.8z"/></svg>'
)

_AZURE_DEVOPS_HINT = ProviderType.AZURE_DEVOPS.value
_AZURE_DEVOPS_TITLE = 'Log in with Azure DevOps'
_AZURE_DEVOPS_COLOR = '#0078D4'
_AZURE_DEVOPS_ICON = (
    '<svg height="24" viewBox="0 0 24 24" width="24" '
    'xmlns="http://www.w3.org/2000/svg"><path fill="#FFFFFF" d="m22 18-5 '
    '4-8-3v3l-4.19-5.75 12.91 1.05v-10.96l4.28-.69zm-17.19-1.75v-7.29l12.91-'
    '2.62-7.12-4.34v2.84l-6.63 1.92-1.97 2.62v5.69z"/></svg>'
)


_DISABLED_VALUES = frozenset({'false', '0', 'no', 'off'})


def _enterprise_sso_enabled() -> bool:
    # The legacy login page showed the button for any non-empty value, so only
    # an explicit "off" counts as disabled.
    value = constants.ENABLE_ENTERPRISE_SSO.strip().lower()
    return bool(value) and value not in _DISABLED_VALUES


def _keycloak_realm_base_url() -> str | None:
    """Browser-reachable Keycloak realm URL, or ``None`` when not configured."""
    base = constants.KEYCLOAK_SERVER_URL_EXT
    if not urlparse(base).netloc or not constants.KEYCLOAK_REALM_NAME:
        return None
    return f'{base}/realms/{constants.KEYCLOAK_REALM_NAME}'


def _keycloak_login_details(
    realm_base_url: str, hint: str, *, legacy_git_provider_id: int | None = None
) -> OAuthProviderDetails:
    client_secret = constants.KEYCLOAK_CLIENT_SECRET.strip()
    return OAuthProviderDetails(
        provider_type=ProviderType.ENTERPRISE_SSO,
        client_id=constants.KEYCLOAK_CLIENT_ID.strip(),
        client_secret=SecretStr(client_secret) if client_secret else None,
        authorization_url=(
            f'{realm_base_url}/protocol/openid-connect/auth?kc_idp_hint={hint}'
        ),
        token_url=f'{realm_base_url}/protocol/openid-connect/token',
        userinfo_url=f'{realm_base_url}/protocol/openid-connect/userinfo',
        scopes=['openid', 'email', 'profile'],
        permitted_drift_seconds=60,
        legacy_keycloak_git_provider_id=legacy_git_provider_id,
    )


async def _keycloak_idp_enabled(alias: str) -> bool:
    """Whether Keycloak has an enabled identity provider ``alias``.

    A failed lookup raises instead of answering, so that an unreachable
    Keycloak never reads as "disabled" or "enabled".
    """
    try:
        identity_provider = await get_keycloak_admin().a_get_idp(alias)
    except KeycloakGetError as exc:
        if exc.response_code != 404:
            raise
        logger.warning(
            'login_idp_reconcile_keycloak_idp_missing', extra={'idp_hint': alias}
        )
        return False
    enabled = identity_provider['enabled']
    if not enabled:
        logger.info(
            'login_idp_reconcile_keycloak_idp_disabled', extra={'idp_hint': alias}
        )
    return enabled


def _routes_to_hint(hint: str) -> ColumnElement[bool]:
    return (
        AuthProvider.details['authorization_url']
        .as_string()
        .regexp_match(f'kc_idp_hint={hint}($|&)')
    )


async def _any_row(session: AsyncSession, *conditions: ColumnElement[bool]) -> bool:
    result = await session.execute(select(AuthProvider.id).where(*conditions).limit(1))
    return result.scalar_one_or_none() is not None


async def _ensure_enterprise_sso_row(
    session: AsyncSession, realm_base_url: str
) -> bool:
    # A SAML row means an admin already set up single sign-on natively, so the
    # Keycloak connector's button would be a second, unwanted one.
    if await _any_row(
        session,
        AuthProvider.is_idp.is_(True),
        or_(
            AuthProvider.kind == SamlProviderDetails.__name__,
            _routes_to_hint(_ENTERPRISE_SSO_HINT),
        ),
    ):
        return False
    if not await _keycloak_idp_enabled(_ENTERPRISE_SSO_HINT):
        return False

    session.add(
        AuthProvider(
            title=os.getenv('ENTERPRISE_SSO_DISPLAY_NAME', '').strip()
            or _ENTERPRISE_SSO_DEFAULT_TITLE,
            is_idp=True,
            icon=_ENTERPRISE_SSO_ICON,
            color=_ENTERPRISE_SSO_COLOR,
            enabled=True,
            allow_registration=True,
            details=_keycloak_login_details(realm_base_url, _ENTERPRISE_SSO_HINT),
        )
    )
    return True


async def _ensure_azure_devops_row(session: AsyncSession, realm_base_url: str) -> bool:
    git_provider_id = (
        await session.execute(
            select(AuthProvider.id)
            .where(
                AuthProvider.kind == OAuthProviderDetails.__name__,
                AuthProvider.is_idp.is_(False),
                AuthProvider.details['provider_type'].as_string() == _AZURE_DEVOPS_HINT,
            )
            .order_by(AuthProvider.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if git_provider_id is None:
        logger.warning('login_idp_reconcile_azure_devops_no_git_provider')
        return False

    if await _any_row(
        session,
        AuthProvider.is_idp.is_(True),
        or_(
            AuthProvider.details['provider_type'].as_string() == _AZURE_DEVOPS_HINT,
            AuthProvider.details['legacy_keycloak_git_provider_id'].as_integer()
            == git_provider_id,
            _routes_to_hint(_AZURE_DEVOPS_HINT),
        ),
    ):
        return False
    if not await _keycloak_idp_enabled(_AZURE_DEVOPS_HINT):
        return False

    session.add(
        AuthProvider(
            title=_AZURE_DEVOPS_TITLE,
            is_idp=True,
            icon=_AZURE_DEVOPS_ICON,
            color=_AZURE_DEVOPS_COLOR,
            enabled=True,
            allow_registration=True,
            details=_keycloak_login_details(
                realm_base_url,
                _AZURE_DEVOPS_HINT,
                legacy_git_provider_id=git_provider_id,
            ),
        )
    )
    return True


async def reconcile_login_idps() -> list[str]:
    """Create the login rows the current settings call for and the database lacks.

    Returns the hints (``enterprise_sso``, ``azure_devops``) of the rows created.
    """
    sso = _enterprise_sso_enabled()
    azure_devops = bool(constants.AZURE_DEVOPS_CLIENT_ID)
    if not (sso or azure_devops):
        return []

    realm_base_url = _keycloak_realm_base_url()
    if not constants.KEYCLOAK_CLIENT_ID.strip() or realm_base_url is None:
        logger.warning('login_idp_reconcile_skipped_no_keycloak_client')
        return []

    created: list[str] = []
    async with a_session_maker() as session:
        async with session.begin():
            await session.execute(
                text('SELECT pg_advisory_xact_lock(:lock_id)'),
                {'lock_id': _LOGIN_IDP_RECONCILIATION_LOCK_ID},
            )
            if sso and await _ensure_enterprise_sso_row(session, realm_base_url):
                created.append(_ENTERPRISE_SSO_HINT)
            if azure_devops and await _ensure_azure_devops_row(session, realm_base_url):
                created.append(_AZURE_DEVOPS_HINT)
    for hint in created:
        logger.info('login_idp_reconcile_created_row', extra={'idp_hint': hint})
    return created
