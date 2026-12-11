"""Add promotional credit grant columns and adjustment ledger.

Cloud users who accept the promotional terms receive a one-time $100 credit
allowance on their personal workspace. The user table records that a grant has
been applied (so the accept_tos path is idempotent), and a separate ledger
row is written before the LiteLLM cap is changed, so a crash between the DB
write and the LiteLLM write can be reconciled by the budget maintenance job.

Revision ID: 243
Revises: 242
Create Date: 2026-12-11
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '243'
down_revision: str | None = '242'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'promotional_credit_adjustment',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            'user_id',
            sa.UUID,
            sa.ForeignKey('user.id', ondelete='CASCADE'),
            nullable=False,
            index=True,
        ),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('previous_cap', sa.Float, nullable=True),
        sa.Column('target_cap', sa.Float, nullable=True),
        sa.Column('spend', sa.Float, nullable=False, server_default='0'),
        sa.Column('from_free_tier', sa.Boolean, nullable=True),
        sa.Column('credits_used', sa.Float, nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime,
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('resolved_at', sa.DateTime, nullable=True),
    )

    op.add_column(
        'user',
        sa.Column('promotional_credits_granted_at', sa.DateTime, nullable=True),
    )
    op.add_column(
        'user',
        sa.Column('promotional_credits_spend_at_grant', sa.Float, nullable=True),
    )
    op.add_column(
        'user',
        sa.Column(
            'promotional_credits_used',
            sa.Float,
            nullable=False,
            server_default='0',
        ),
    )
    op.add_column(
        'user',
        sa.Column('promotional_credits_from_free_tier', sa.Boolean, nullable=True),
    )


def downgrade() -> None:
    op.drop_column('user', 'promotional_credits_from_free_tier')
    op.drop_column('user', 'promotional_credits_used')
    op.drop_column('user', 'promotional_credits_spend_at_grant')
    op.drop_column('user', 'promotional_credits_granted_at')
    op.drop_table('promotional_credit_adjustment')
