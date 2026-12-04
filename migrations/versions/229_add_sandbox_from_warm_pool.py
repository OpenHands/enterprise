"""Record whether a start task's sandbox came from a warm pool.

Existing rows stay NULL: the provider did not report it when they started.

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
    op.add_column(
        'app_conversation_start_task',
        sa.Column('sandbox_from_warm_pool', sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('app_conversation_start_task', 'sandbox_from_warm_pool')
