"""Point each legacy Keycloak login IDP at the git provider it federates.

A row with ``details.legacy_keycloak_type`` set was matched to its git-provider
row by brand alone, which picks the wrong row once two git providers share a
``provider_type`` (GitHub Cloud and GitHub Enterprise Server). This sets
``details.legacy_keycloak_git_provider_id`` to the lowest-``id`` git-provider
row of that brand, the row the brand-only lookup returned until now.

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


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        raise RuntimeError(f'Unsupported database dialect: {bind.dialect.name}')

    bind.execute(
        sa.text(
            """
            UPDATE auth_providers
            SET details = (
                    details::jsonb - 'legacy_keycloak_git_provider_id'
                )::json,
                updated_at = CURRENT_TIMESTAMP
            WHERE kind = 'OAuthProviderDetails'
              AND details ->> 'legacy_keycloak_git_provider_id' IS NOT NULL
            """
        )
    )
