"""Add the immutable GitLab access mode of a sandbox and the relay leases.

``v1_remote_sandbox.gitlab_access`` records whether a sandbox gets its
owner's GitLab credentials (``direct``, every existing row) or reaches GitLab
only through the relay (``brokered``). A trigger refuses any change of it, so
a sandbox is never promoted or demoted in place (OHE-4328).

``gitlab_relay_leases`` keeps the digest and scope of each relay lease.

Revision ID: 238
Revises: 237
Create Date: 2026-12-05
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '238'
down_revision: str | None = '237'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        raise RuntimeError(f'Unsupported database dialect: {bind.dialect.name}')

    op.add_column(
        'v1_remote_sandbox',
        sa.Column(
            'gitlab_access', sa.String(), nullable=False, server_default='direct'
        ),
    )
    op.create_check_constraint(
        'ck_v1_remote_sandbox_gitlab_access',
        'v1_remote_sandbox',
        "gitlab_access IN ('direct', 'brokered')",
    )
    op.execute(
        """
        CREATE FUNCTION v1_remote_sandbox_gitlab_access_immutable()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.gitlab_access IS DISTINCT FROM OLD.gitlab_access THEN
                RAISE EXCEPTION 'v1_remote_sandbox.gitlab_access is immutable';
            END IF;
            RETURN NEW;
        END
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_v1_remote_sandbox_gitlab_access_immutable
        BEFORE UPDATE OF gitlab_access ON v1_remote_sandbox
        FOR EACH ROW EXECUTE FUNCTION v1_remote_sandbox_gitlab_access_immutable()
        """
    )

    op.create_table(
        'gitlab_relay_leases',
        sa.Column('id', sa.UUID(), primary_key=True),
        sa.Column('lease_digest', sa.String(64), nullable=False, unique=True),
        sa.Column(
            'user_id',
            sa.UUID(),
            sa.ForeignKey('user.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column(
            'org_id',
            sa.UUID(),
            sa.ForeignKey('org.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('conversation_id', sa.UUID(), nullable=False),
        sa.Column(
            'sandbox_id',
            sa.String(),
            sa.ForeignKey('v1_remote_sandbox.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column(
            'git_provider_id',
            sa.Integer(),
            sa.ForeignKey('auth_providers.id', ondelete='CASCADE'),
            nullable=True,
        ),
        sa.Column('gitlab_host', sa.String(255), nullable=False),
        sa.Column('project_id', sa.BigInteger(), nullable=False),
        sa.Column('project_path', sa.String(1024), nullable=False),
        sa.Column('access', sa.String(16), nullable=False),
        sa.Column('pod_uid', sa.String(128), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "access IN ('read', 'read_write')", name='ck_gitlab_relay_leases_access'
        ),
    )
    op.create_index(
        'uq_gitlab_relay_leases_one_active_per_sandbox',
        'gitlab_relay_leases',
        ['sandbox_id'],
        unique=True,
        postgresql_where=sa.text('revoked_at IS NULL'),
    )
    op.create_index(
        'ix_gitlab_relay_leases_user_id', 'gitlab_relay_leases', ['user_id']
    )


def downgrade() -> None:
    op.drop_index('ix_gitlab_relay_leases_user_id', table_name='gitlab_relay_leases')
    op.drop_index(
        'uq_gitlab_relay_leases_one_active_per_sandbox',
        table_name='gitlab_relay_leases',
    )
    op.drop_table('gitlab_relay_leases')
    op.execute(
        'DROP TRIGGER IF EXISTS trg_v1_remote_sandbox_gitlab_access_immutable '
        'ON v1_remote_sandbox'
    )
    op.execute('DROP FUNCTION IF EXISTS v1_remote_sandbox_gitlab_access_immutable()')
    op.drop_constraint(
        'ck_v1_remote_sandbox_gitlab_access', 'v1_remote_sandbox', type_='check'
    )
    op.drop_column('v1_remote_sandbox', 'gitlab_access')
