"""Track workspace capture and release independently of the web request."""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision = '255'
down_revision = '254'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'workspace_delete_capture',
        sa.Column('conversation_id', sa.UUID(), primary_key=True),
        sa.Column('sandbox_id', sa.String(63), nullable=False),
        sa.Column('sandbox_created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('owner_id', sa.UUID(), sa.ForeignKey('user.id', ondelete='SET NULL')),
        sa.Column('workspace_path', sa.String(128), nullable=False),
        sa.Column('raw_destination', sa.String(512), nullable=False),
        sa.Column('archive_receipt', sa.JSON()),
        sa.Column('runtime_id', sa.String(40)),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('released', sa.Boolean(), nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
    )
    op.create_index(
        'ix_workspace_delete_due', 'workspace_delete_capture', ['next_attempt_at']
    )
    op.create_index(
        'ix_workspace_delete_sandbox', 'workspace_delete_capture', ['sandbox_id']
    )


def downgrade() -> None:
    op.drop_table('workspace_delete_capture')
