"""Bound ingress retries and compact published receipts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = '235'
down_revision = '234'

_OUTBOX = 'trajectory_ingress_outbox'
_RECEIPTS = 'trajectory_ingress_published_receipts'
_UNPUBLISHED_INDEX = 'ix_trajectory_ingress_outbox_unpublished'
_READY_INDEX = 'ix_trajectory_ingress_outbox_ready'
_PUBLISHED_INDEX = 'ix_trajectory_ingress_outbox_published_at'


def upgrade() -> None:
    op.add_column(
        _OUTBOX,
        sa.Column('parked', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(_OUTBOX, sa.Column('published_at', sa.DateTime(timezone=True)))
    op.execute(f'UPDATE {_OUTBOX} SET published_at = now() WHERE published')
    op.drop_index(_UNPUBLISHED_INDEX, table_name=_OUTBOX)
    op.create_index(
        _READY_INDEX,
        _OUTBOX,
        ['ready_at', 'sequence'],
        postgresql_where=sa.text('NOT published AND NOT parked'),
    )
    op.create_index(
        _PUBLISHED_INDEX,
        _OUTBOX,
        [sa.text('coalesce(published_at, ready_at)'), 'sequence'],
        postgresql_where=sa.text('published'),
    )
    op.create_table(
        _RECEIPTS,
        sa.Column('owner', sa.String(), primary_key=True),
        sa.Column('conversation_id', sa.Uuid(), primary_key=True),
        sa.Column('reference', sa.Uuid(), primary_key=True),
        sa.Column('receipts', JSONB(), nullable=False),
    )


def downgrade() -> None:
    op.execute(f'LOCK TABLE {_OUTBOX}, {_RECEIPTS} IN ACCESS EXCLUSIVE MODE')
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM {_OUTBOX} AS queued
                JOIN {_RECEIPTS} AS archived USING (owner, conversation_id, reference)
                WHERE archived.receipts ? queued.phase
                  AND archived.receipts -> queued.phase <> CAST(queued.evidence AS jsonb)
            ) THEN
                RAISE EXCEPTION 'Cannot restore conflicting trajectory receipts';
            END IF;
        END $$
        """)
    op.execute(
        f"""
        INSERT INTO {_OUTBOX} (
            owner, conversation_id, reference, phase, evidence, published, failures
        )
        SELECT owner, conversation_id, reference, phase.key, phase.value, true, 0
        FROM {_RECEIPTS}, LATERAL jsonb_each(receipts) AS phase
        ON CONFLICT (owner, conversation_id, reference, phase) DO NOTHING
        """
    )
    op.drop_table(_RECEIPTS)
    op.drop_index(_PUBLISHED_INDEX, table_name=_OUTBOX)
    op.drop_index(_READY_INDEX, table_name=_OUTBOX)
    op.create_index(
        _UNPUBLISHED_INDEX,
        _OUTBOX,
        ['sequence'],
        postgresql_where=sa.text('NOT published'),
    )
    op.drop_column(_OUTBOX, 'published_at')
    op.drop_column(_OUTBOX, 'parked')
