"""Seed the Azure DevOps login IDP.

Before OAuth v2, the login page showed a "Connect Azure DevOps Account" button
that went through Keycloak's ``azure_devops`` identity provider
(``kc_idp_hint=azure_devops``). Migration 189 seeds that kind of row for
GitHub, GitLab and Bitbucket Cloud, and migration 224 for Bitbucket Data
Center, but none seeds one for Azure DevOps. An install that signs in with
Azure DevOps lost its login button when it turned on OAuth v2.

This adds the missing row, built like migration 224's: it reuses the Keycloak
client, appends ``kc_idp_hint=azure_devops`` to ``authorization_url`` and sets
``legacy_keycloak_git_provider_id`` to the Azure DevOps git provider row, so
the callback stores the real Azure DevOps token against it.

The row is seeded only when the database has an Azure DevOps git provider row,
``KEYCLOAK_CLIENT_ID`` is set, and no login IDP already routes to Azure
DevOps. Nothing is seeded without a Keycloak client to route through, so an
install whose migration environment lacks it relies on the startup
reconciliation (``server.services.login_idp_reconcile``) or has to add the row
by hand.

Revision ID: 232
Revises: 231
Create Date: 2026-12-07
"""

from __future__ import annotations

import json
import os
from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '232'
down_revision: str | None = '231'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OAUTH_KIND = 'OAuthProviderDetails'
_ENTERPRISE_SSO_PROVIDER_TYPE = 'enterprise_sso'
_PROVIDER_TYPE = 'azure_devops'
_TITLE = 'Log in with Azure DevOps'
# Same blue as the legacy Azure DevOps button in login-content.tsx.
_COLOR = '#0078D4'
# Rendered by the frontend as a standalone ``data:image/svg+xml`` <img> (see
# migration 189), so the fill is white rather than ``currentColor``.
_ICON = (
    '<svg height="24" viewBox="0 0 24 24" width="24" '
    'xmlns="http://www.w3.org/2000/svg"><path fill="#FFFFFF" d="m22 18-5 '
    '4-8-3v3l-4.19-5.75 12.91 1.05v-10.96l4.28-.69zm-17.19-1.75v-7.29l12.91-'
    '2.62-7.12-4.34v2.84l-6.63 1.92-1.97 2.62v5.69z"/></svg>'
)


def _resolve_keycloak_realm_base_url() -> str:
    """Externally reachable Keycloak realm base URL.

    Duplicated from migration 224 (each migration re-derives this instead of
    importing a sibling). ``KEYCLOAK_SERVER_URL`` is the in-cluster address and
    is only used as a last resort, after the URLs browsers can reach.
    """
    auth_url = os.getenv('AUTH_URL', '').strip().rstrip('/')
    if not auth_url:
        auth_web_host = os.getenv('AUTH_WEB_HOST', '').strip()
        if not auth_web_host:
            web_host = os.getenv('WEB_HOST', '').strip()
            if web_host:
                auth_web_host = f'auth.{web_host}'
        if auth_web_host:
            auth_url = f'https://{auth_web_host}'

    if not auth_url:
        auth_url = os.getenv('KEYCLOAK_SERVER_URL_EXT', '')
    if not auth_url:
        auth_url = os.getenv('KEYCLOAK_SERVER_URL', '')

    kc_realm = os.getenv('KEYCLOAK_REALM_NAME', '').strip()
    if not auth_url or not kc_realm:
        return ''
    return f'{auth_url}/realms/{kc_realm}'


def _keycloak_details_from_env(git_provider_id: int) -> dict | None:
    """Keycloak client details, or ``None`` when there is no Keycloak client."""
    kc_client_id = os.getenv('KEYCLOAK_CLIENT_ID', '').strip()
    if not kc_client_id:
        return None

    from storage.encrypt_utils import encrypt_value

    kc_client_secret = os.getenv('KEYCLOAK_CLIENT_SECRET', '').strip()
    kc_base = _resolve_keycloak_realm_base_url()
    authorization_url = (
        f'{kc_base}/protocol/openid-connect/auth?kc_idp_hint={_PROVIDER_TYPE}'
        if kc_base
        else None
    )
    return {
        'kind': _OAUTH_KIND,
        'provider_type': _ENTERPRISE_SSO_PROVIDER_TYPE,
        'client_id': kc_client_id,
        'client_secret': encrypt_value(kc_client_secret) if kc_client_secret else None,
        'authorization_url': authorization_url,
        'token_url': (f'{kc_base}/protocol/openid-connect/token' if kc_base else None),
        'userinfo_url': (
            f'{kc_base}/protocol/openid-connect/userinfo' if kc_base else None
        ),
        'scopes': ['openid', 'email', 'profile'],
        'permitted_drift_seconds': 60,
        'legacy_keycloak_git_provider_id': git_provider_id,
    }


def _git_provider_id(bind) -> int | None:
    """Id of the lowest-``id`` Azure DevOps git provider row, if any."""
    return bind.execute(
        sa.text(
            """
            SELECT id FROM auth_providers
            WHERE kind = :kind AND is_idp = false
              AND details ->> 'provider_type' = :provider_type
            ORDER BY id
            LIMIT 1
            """
        ),
        {'kind': _OAUTH_KIND, 'provider_type': _PROVIDER_TYPE},
    ).scalar_one_or_none()


def _has_login_row(bind, git_provider_id: int) -> bool:
    return (
        bind.execute(
            sa.text(
                """
                SELECT 1 FROM auth_providers
                WHERE kind = :kind AND is_idp = true
                  AND (details ->> 'provider_type' = :provider_type
                       OR (details ->> 'legacy_keycloak_git_provider_id')::integer
                          = :git_provider_id
                       OR details ->> 'authorization_url' ~ :hint_regex)
                LIMIT 1
                """
            ),
            {
                'kind': _OAUTH_KIND,
                'provider_type': _PROVIDER_TYPE,
                'git_provider_id': git_provider_id,
                'hint_regex': f'kc_idp_hint={_PROVIDER_TYPE}($|&)',
            },
        ).scalar_one_or_none()
        is not None
    )


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        raise RuntimeError(f'Unsupported database dialect: {bind.dialect.name}')

    git_provider_id = _git_provider_id(bind)
    if git_provider_id is None:
        return
    details = _keycloak_details_from_env(git_provider_id)
    if details is None or _has_login_row(bind, git_provider_id):
        return

    # ``enabled`` is set explicitly: migration 196 made it default to
    # ``false``, so an insert that omitted it would be hidden from the login
    # page.
    bind.execute(
        sa.text(
            """
            INSERT INTO auth_providers
                (kind, title, is_idp, icon, color, allow_registration, enabled,
                 details, created_at, updated_at)
            VALUES
                (:kind, :title, true, :icon, :color, true, true, :details,
                 CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """
        ),
        {
            'kind': _OAUTH_KIND,
            'title': _TITLE,
            'icon': _ICON,
            'color': _COLOR,
            'details': json.dumps(details),
        },
    )


def downgrade() -> None:
    op.get_bind().execute(
        sa.text(
            """
            DELETE FROM auth_providers
            WHERE kind = :kind AND is_idp = true AND title = :title
              AND details ->> 'authorization_url' ~ :hint_regex
            """
        ),
        {
            'kind': _OAUTH_KIND,
            'title': _TITLE,
            'hint_regex': f'kc_idp_hint={_PROVIDER_TYPE}($|&)',
        },
    )
