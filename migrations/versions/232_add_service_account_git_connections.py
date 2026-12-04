"""Add admin-managed Git connections for service accounts.

Credentials are stored as one EncryptedJSON payload (a String at the database
layer). The composite foreign key guarantees the connection belongs to the
service account's organization and cascades when that membership is removed.

Revision ID: 232
Revises: 231
Create Date: 2026-11-30
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '232'
down_revision: str | None = '231'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'service_account_git_connections',
        sa.Column('org_id', sa.UUID(), primary_key=True),
        sa.Column('service_account_id', sa.UUID(), primary_key=True),
        sa.Column('provider', sa.String(64), nullable=False),
        sa.Column('host', sa.String(2048), nullable=True),
        sa.Column('credentials', sa.String(), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            'updated_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ['org_id', 'service_account_id'],
            ['org_member.org_id', 'org_member.user_id'],
            ondelete='CASCADE',
        ),
        sa.CheckConstraint(
            "provider IN ('github', 'bitbucket_data_center')",
            name='ck_service_account_git_connections_provider',
        ),
    )


def downgrade() -> None:
    op.drop_table('service_account_git_connections')
