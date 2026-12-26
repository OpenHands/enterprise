"""Add durable workspace assignments."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '255'
down_revision: str | None = '254'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'v1_workspace_assignment',
        sa.Column('sandbox_id', sa.Text(), primary_key=True),
        sa.Column('start_id', sa.Uuid(), primary_key=True),
        sa.Column('app_conversation_id', sa.Uuid(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('allocated', sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ['sandbox_id'], ['v1_remote_sandbox.id'], ondelete='CASCADE'
        ),
    )


def downgrade() -> None:
    op.drop_table('v1_workspace_assignment')
