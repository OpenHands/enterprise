"""Add GitHub App binding to the shared repository relay.

Revision ID: 253
Revises: 252
"""

import sqlalchemy as sa
from alembic import op

revision = '253'
down_revision = '252'
branch_labels = None
depends_on = None

_ACCESS_CHECK = 'ck_v1_remote_sandbox_gitlab_access'
_SANDBOX = 'v1_remote_sandbox'
_LEASE = 'gitlab_relay_leases'


def upgrade() -> None:
    op.add_column(
        _LEASE,
        sa.Column('provider', sa.String(16), server_default='gitlab', nullable=False),
    )
    op.add_column(_LEASE, sa.Column('github_app_id', sa.BigInteger()))
    op.add_column(_LEASE, sa.Column('github_installation_id', sa.BigInteger()))
    op.add_column(
        _LEASE, sa.Column('github_connection_version', sa.DateTime(timezone=True))
    )
    op.drop_constraint(_ACCESS_CHECK, _SANDBOX, type_='check')
    op.create_check_constraint(
        _ACCESS_CHECK,
        _SANDBOX,
        "gitlab_access IN ('direct', 'brokered', 'brokered_github')",
    )


def downgrade() -> None:
    # The previous application cannot enforce the GitHub sandbox's restrictions.
    # Restoring the old constraint refuses downgrade while any such sandbox remains.
    op.drop_constraint(_ACCESS_CHECK, _SANDBOX, type_='check')
    op.create_check_constraint(
        _ACCESS_CHECK, _SANDBOX, "gitlab_access IN ('direct', 'brokered')"
    )
    op.drop_column(_LEASE, 'github_connection_version')
    op.drop_column(_LEASE, 'github_installation_id')
    op.drop_column(_LEASE, 'github_app_id')
    op.drop_column(_LEASE, 'provider')
