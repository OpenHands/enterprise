"""Record training-data licensing choices and the opt-in credit grant.

Revision ID: 238
Revises: 237
Create Date: 2026-12-08
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '238'
down_revision: str | None = '237'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'training_license_consent',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            'user_id',
            sa.UUID(),
            sa.ForeignKey('user.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('opted_in', sa.Boolean(), nullable=False),
        sa.Column('source', sa.String(32), nullable=False),
        sa.Column(
            'created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        'ix_training_license_consent_user_id',
        'training_license_consent',
        ['user_id'],
    )
    op.create_table(
        'training_credit_adjustment',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            'user_id',
            sa.UUID(),
            sa.ForeignKey('user.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('previous_cap', sa.Float(), nullable=True),
        sa.Column('target_cap', sa.Float(), nullable=True),
        sa.Column('spend', sa.Float(), nullable=False),
        sa.Column('from_free_tier', sa.Boolean(), nullable=True),
        sa.Column('credits_used', sa.Float(), nullable=True),
        sa.Column(
            'created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.Column('resolved_at', sa.DateTime(), nullable=True),
    )
    op.create_index(
        'ix_training_credit_adjustment_user_id',
        'training_credit_adjustment',
        ['user_id'],
    )
    op.add_column(
        'user',
        sa.Column('training_credits_granted_at', sa.DateTime(), nullable=True),
    )
    op.add_column(
        'user',
        sa.Column('training_credits_spend_at_grant', sa.Float(), nullable=True),
    )
    op.add_column(
        'user',
        sa.Column(
            'training_credits_used', sa.Float(), nullable=False, server_default='0'
        ),
    )
    op.add_column(
        'user',
        sa.Column('training_credits_from_free_tier', sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('user', 'training_credits_from_free_tier')
    op.drop_column('user', 'training_credits_used')
    op.drop_column('user', 'training_credits_spend_at_grant')
    op.drop_column('user', 'training_credits_granted_at')
    op.drop_index(
        'ix_training_credit_adjustment_user_id',
        table_name='training_credit_adjustment',
    )
    op.drop_table('training_credit_adjustment')
    op.drop_index(
        'ix_training_license_consent_user_id', table_name='training_license_consent'
    )
    op.drop_table('training_license_consent')
