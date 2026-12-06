"""Add proxy delivery to custom secrets and the grants the secret proxy resolves.

A secret with ``delivery = 'proxy'`` never enters a sandbox. The sandbox gets a
placeholder, and the secret proxy swaps it for the value on requests to the
secret's ``proxy_hosts``. Existing secrets stay ``direct``.

Revision ID: 232
Revises: 231
Create Date: 2026-12-04
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '232'
down_revision: str | None = '231'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'custom_secrets',
        sa.Column('delivery', sa.String(), nullable=False, server_default='direct'),
    )
    op.add_column('custom_secrets', sa.Column('proxy_hosts', sa.JSON(), nullable=True))
    op.create_table(
        'secret_proxy_grants',
        sa.Column('id', sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column('placeholder', sa.String(), nullable=False),
        sa.Column(
            'sandbox_id',
            sa.String(),
            sa.ForeignKey('v1_remote_sandbox.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('conversation_id', sa.Uuid(), nullable=False),
        sa.Column(
            'org_id',
            sa.Uuid(),
            sa.ForeignKey('org.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('owner_user_id', sa.String(), nullable=True),
        sa.Column('secret_name', sa.String(), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        'ix_secret_proxy_grants_placeholder',
        'secret_proxy_grants',
        ['placeholder'],
        unique=True,
    )
    op.create_index(
        'ix_secret_proxy_grants_sandbox_id', 'secret_proxy_grants', ['sandbox_id']
    )


def downgrade() -> None:
    op.drop_index('ix_secret_proxy_grants_sandbox_id', 'secret_proxy_grants')
    op.drop_index('ix_secret_proxy_grants_placeholder', 'secret_proxy_grants')
    op.drop_table('secret_proxy_grants')
    op.drop_column('custom_secrets', 'proxy_hosts')
    op.drop_column('custom_secrets', 'delivery')
