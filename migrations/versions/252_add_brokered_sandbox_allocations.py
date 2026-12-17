"""Track exact brokered Automation sandbox allocations.

Revision ID: 252
Revises: 251
"""

import sqlalchemy as sa
from alembic import op

revision = '252'
down_revision = '251'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'brokered_sandbox_allocations',
        sa.Column('run_id', sa.Uuid(), primary_key=True),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('org_id', sa.Uuid(), nullable=False),
        sa.Column('sandbox_id', sa.String(), nullable=True, unique=True),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('start_done', sa.Boolean(), nullable=False),
        sa.Column('dispatch_committed', sa.Boolean(), nullable=False),
        sa.Column('runtime_seen', sa.Boolean(), nullable=False),
        sa.Column(
            'started_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )


def downgrade() -> None:
    op.drop_table('brokered_sandbox_allocations')
