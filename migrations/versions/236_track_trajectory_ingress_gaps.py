"""Track ingress gaps and index published receipt cleanup."""

import sqlalchemy as sa
from alembic import op

revision = '236'
down_revision = '235'

_OUTBOX = 'trajectory_ingress_outbox'
_RECEIPTS = 'trajectory_ingress_published_receipts'
_READY_INDEX = 'ix_trajectory_ingress_outbox_ready'
_GAP_INDEX = 'ix_trajectory_ingress_outbox_gaps'
_CONVERSATION_INDEX = 'ix_trajectory_ingress_published_receipts_conversation'


def _create_ready_index(predicate: str) -> None:
    op.create_index(
        _READY_INDEX,
        _OUTBOX,
        ['ready_at', 'sequence'],
        postgresql_where=sa.text(predicate),
    )


def upgrade() -> None:
    op.add_column(_OUTBOX, sa.Column('parked_reason', sa.String()))
    op.add_column(
        _OUTBOX,
        sa.Column(
            'retry_scheduled', sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.drop_index(_READY_INDEX, table_name=_OUTBOX)
    _create_ready_index('NOT published AND (NOT parked OR retry_scheduled)')
    op.create_index(
        _GAP_INDEX,
        _OUTBOX,
        ['sequence'],
        postgresql_where=sa.text(
            'NOT published AND (parked OR parked_reason IS NOT NULL)'
        ),
    )
    op.create_index(
        _CONVERSATION_INDEX,
        _RECEIPTS,
        [sa.text('CAST(conversation_id AS varchar)')],
    )


def downgrade() -> None:
    op.drop_index(_CONVERSATION_INDEX, table_name=_RECEIPTS)
    op.drop_index(_GAP_INDEX, table_name=_OUTBOX)
    op.drop_index(_READY_INDEX, table_name=_OUTBOX)
    _create_ready_index('NOT published AND NOT parked')
    op.drop_column(_OUTBOX, 'retry_scheduled')
    op.drop_column(_OUTBOX, 'parked_reason')
