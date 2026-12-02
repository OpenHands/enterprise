"""Add user credit bump audit table.

Revision ID: 229
Revises: 228
Create Date: 2026-12-02
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '229'
down_revision: str | None = '228'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'user_credit_bump',
        sa.Column('id', sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column('target_user_id', sa.UUID(), nullable=True),
        sa.Column('target_user_email', sa.String(255), nullable=True),
        sa.Column('team_id', sa.String(255), nullable=False),
        sa.Column('requested_by_user_id', sa.String(255), nullable=True),
        sa.Column('budget_increment', sa.Float(), nullable=False),
        sa.Column('previous_budget', sa.Float(), nullable=True),
        sa.Column('new_budget', sa.Float(), nullable=True),
        sa.Column('member_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('resolution_source', sa.String(64), nullable=True),
        sa.Column('status', sa.String(32), nullable=False, server_default='pending'),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['target_user_id'], ['user.id'], ondelete='SET NULL'),
    )
    op.create_index(
        'ix_user_credit_bump_target_user_created',
        'user_credit_bump',
        ['target_user_id', 'created_at'],
    )
    op.create_index(
        'ix_user_credit_bump_target_email_created',
        'user_credit_bump',
        ['target_user_email', 'created_at'],
    )
    op.create_index('ix_user_credit_bump_team_id', 'user_credit_bump', ['team_id'])
    op.create_index('ix_user_credit_bump_status', 'user_credit_bump', ['status'])
    op.create_index(
        'ix_user_credit_bump_requested_by', 'user_credit_bump', ['requested_by_user_id']
    )


def downgrade() -> None:
    op.drop_index('ix_user_credit_bump_requested_by', table_name='user_credit_bump')
    op.drop_index('ix_user_credit_bump_status', table_name='user_credit_bump')
    op.drop_index('ix_user_credit_bump_team_id', table_name='user_credit_bump')
    op.drop_index(
        'ix_user_credit_bump_target_email_created', table_name='user_credit_bump'
    )
    op.drop_index(
        'ix_user_credit_bump_target_user_created', table_name='user_credit_bump'
    )
    op.drop_table('user_credit_bump')
