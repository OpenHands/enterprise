"""Add external agent access: the org setting and the grants table.

``org.external_agents_enabled`` is false for every org, so no org gets the
feature until an Org Admin turns it on. A column with a constant default and
a nullable column are catalog-only changes in PostgreSQL, so the brief lock on
``org`` does not wait on a table rewrite, and an app server still on the
previous release keeps inserting orgs during a deploy.

Orgs that use the endpoint today keep it. When the ``ENABLE_EXTERNAL_MCP``
flag row is on, a team org gets the setting on if an INCLUDE rule names it, or
if the flag has no INCLUDE rules at all. Any EXCLUDE rule that names the org or
every org turns it off. A rule aimed at a user, an email pattern or a
percentage cannot be mapped to an org, so it enables nothing. Personal
workspaces (an org whose id is a user id) are left off: the endpoint does not
read the setting for them, because they have no admin to turn it on.

``external_mcp_grant`` is new. Grants issued before it exist only in Redis;
they are recorded here the next time their tokens are refreshed.

Revision ID: 253
Revises: 252
Create Date: 2026-12-19
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '253'
down_revision: str | None = '252'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'org',
        sa.Column(
            'external_agents_enabled',
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column('org', sa.Column('external_agents_clients', sa.JSON(), nullable=True))
    op.execute(
        sa.text(
            """
            UPDATE org SET external_agents_enabled = true
            WHERE EXISTS (
                SELECT 1 FROM feature_flags f
                WHERE f.key = 'ENABLE_EXTERNAL_MCP' AND f.enabled
            )
            AND NOT EXISTS (SELECT 1 FROM "user" u WHERE u.id = org.id)
            AND NOT EXISTS (
                SELECT 1 FROM feature_flag_rules r
                JOIN feature_flags f ON f.id = r.flag_id
                WHERE f.key = 'ENABLE_EXTERNAL_MCP'
                  AND r.effect = 'exclude'
                  AND (r.org_id IS NULL OR r.org_id = org.id::text)
            )
            AND (
                NOT EXISTS (
                    SELECT 1 FROM feature_flag_rules r
                    JOIN feature_flags f ON f.id = r.flag_id
                    WHERE f.key = 'ENABLE_EXTERNAL_MCP' AND r.effect = 'include'
                )
                OR EXISTS (
                    SELECT 1 FROM feature_flag_rules r
                    JOIN feature_flags f ON f.id = r.flag_id
                    WHERE f.key = 'ENABLE_EXTERNAL_MCP'
                      AND r.effect = 'include'
                      AND r.user_id IS NULL
                      AND r.email_pattern IS NULL
                      AND r.percentage IS NULL
                      AND (r.org_id IS NULL OR r.org_id = org.id::text)
                )
            )
            """
        )
    )
    op.create_table(
        'external_mcp_grant',
        sa.Column('grant_id', sa.String(64), primary_key=True),
        sa.Column(
            'user_id',
            sa.Uuid(),
            sa.ForeignKey('user.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column(
            'org_id',
            sa.Uuid(),
            sa.ForeignKey('org.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('client_id', sa.String(255), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            'last_used_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        'ix_external_mcp_grant_org_created',
        'external_mcp_grant',
        ['org_id', 'created_at'],
    )
    op.create_index('ix_external_mcp_grant_user_id', 'external_mcp_grant', ['user_id'])


def downgrade() -> None:
    op.drop_table('external_mcp_grant')
    op.drop_column('org', 'external_agents_clients')
    op.drop_column('org', 'external_agents_enabled')
