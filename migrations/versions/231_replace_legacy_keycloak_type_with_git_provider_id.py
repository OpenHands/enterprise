"""Replace ``legacy_keycloak_type`` with ``legacy_keycloak_git_provider_id``.

A legacy Keycloak login IDP row was matched to its git-provider row by brand
(``details.legacy_keycloak_type``) alone, which picks the wrong row once two
git providers share a ``provider_type`` (GitHub Cloud and GitHub Enterprise
Server). This points each such row at a git provider by id instead, and drops
the brand. The id is the lowest-``id`` git-provider row of the brand, the row
the brand-only lookup returned until now.

A row whose brand has no git-provider row (an admin deleted it) gets no id and
so stops being a legacy Keycloak login row.

Downgrade restores ``legacy_keycloak_type`` from the referenced row's
``provider_type``.

Revision ID: 231
Revises: 230
Create Date: 2026-12-04
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '231'
down_revision: str | None = '230'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        raise RuntimeError(f'Unsupported database dialect: {bind.dialect.name}')

    bind.execute(
        sa.text(
            """
            UPDATE auth_providers AS idp
            SET details = (
                    idp.details::jsonb
                    || jsonb_build_object('legacy_keycloak_git_provider_id', git.id)
                )::json,
                updated_at = CURRENT_TIMESTAMP
            FROM (
                SELECT DISTINCT ON (details ->> 'provider_type')
                    id, details ->> 'provider_type' AS provider_type
                FROM auth_providers
                WHERE kind = 'OAuthProviderDetails'
                  AND details ->> 'legacy_keycloak_type' IS NULL
                  AND details ->> 'provider_type' IN (
                      'github', 'gitlab', 'bitbucket', 'bitbucket_data_center',
                      'forgejo', 'azure_devops'
                  )
                ORDER BY details ->> 'provider_type', id
            ) AS git
            WHERE idp.kind = 'OAuthProviderDetails'
              AND idp.details ->> 'legacy_keycloak_type' = git.provider_type
              AND idp.details ->> 'legacy_keycloak_git_provider_id' IS NULL
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE auth_providers
            SET details = (details::jsonb - 'legacy_keycloak_type')::json,
                updated_at = CURRENT_TIMESTAMP
            WHERE kind = 'OAuthProviderDetails'
              AND jsonb_exists(details::jsonb, 'legacy_keycloak_type')
            """
        )
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        raise RuntimeError(f'Unsupported database dialect: {bind.dialect.name}')

    bind.execute(
        sa.text(
            """
            UPDATE auth_providers AS idp
            SET details = (
                    idp.details::jsonb
                    || jsonb_build_object(
                        'legacy_keycloak_type', git.details ->> 'provider_type'
                    )
                )::json,
                updated_at = CURRENT_TIMESTAMP
            FROM auth_providers AS git
            WHERE idp.kind = 'OAuthProviderDetails'
              AND git.id = (idp.details ->> 'legacy_keycloak_git_provider_id')::integer
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE auth_providers
            SET details = (details::jsonb - 'legacy_keycloak_git_provider_id')::json,
                updated_at = CURRENT_TIMESTAMP
            WHERE kind = 'OAuthProviderDetails'
              AND jsonb_exists(details::jsonb, 'legacy_keycloak_git_provider_id')
            """
        )
    )
