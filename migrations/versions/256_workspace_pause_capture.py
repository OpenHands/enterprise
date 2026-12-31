"""Track distinct pause checkpoints alongside delete requests."""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision = '256'
down_revision = '255'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.rename_table('workspace_delete_capture', 'workspace_capture')
    op.add_column('workspace_capture', sa.Column('id', sa.BigInteger(), sa.Identity()))
    op.add_column(
        'workspace_capture', sa.Column('paused_at', sa.DateTime(timezone=True))
    )
    op.drop_constraint(
        'workspace_delete_capture_pkey', 'workspace_capture', type_='primary'
    )
    op.create_primary_key('workspace_capture_pkey', 'workspace_capture', ['id'])
    op.create_index(
        'uq_workspace_capture_delete',
        'workspace_capture',
        ['conversation_id'],
        unique=True,
        postgresql_where=sa.text('paused_at IS NULL'),
    )
    op.create_index(
        'uq_workspace_capture_pause',
        'workspace_capture',
        ['conversation_id', 'runtime_id', 'paused_at'],
        unique=True,
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            'SELECT EXISTS (SELECT 1 FROM workspace_capture WHERE paused_at IS NOT NULL)'
        )
    ):
        raise RuntimeError('Drain the pause capture ledger before downgrading')
    op.drop_index('uq_workspace_capture_pause', table_name='workspace_capture')
    op.drop_index('uq_workspace_capture_delete', table_name='workspace_capture')
    op.drop_constraint('workspace_capture_pkey', 'workspace_capture', type_='primary')
    op.create_primary_key(
        'workspace_delete_capture_pkey', 'workspace_capture', ['conversation_id']
    )
    op.drop_column('workspace_capture', 'paused_at')
    op.drop_column('workspace_capture', 'id')
    op.rename_table('workspace_capture', 'workspace_delete_capture')
