"""Persist Cloud trajectory receipts while the archive is unavailable."""

import sqlalchemy as sa
from alembic import op

revision = '231'
down_revision = '230'


def upgrade() -> None:
    op.create_table(
        'trajectory_ingress_outbox',
        sa.Column('sequence', sa.Integer(), primary_key=True),
        sa.Column('owner', sa.String(), nullable=False),
        sa.Column('conversation_id', sa.Uuid(), nullable=False),
        sa.Column('reference', sa.Uuid(), nullable=False),
        sa.Column('phase', sa.String(), nullable=False),
        sa.Column('evidence', sa.JSON(), nullable=False),
        sa.Column('published', sa.Boolean(), nullable=False),
        sa.Column('failures', sa.Integer(), nullable=False),
        sa.Column(
            'ready_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint('owner', 'conversation_id', 'reference', 'phase'),
    )
    op.create_index(
        'ix_trajectory_ingress_outbox_unpublished',
        'trajectory_ingress_outbox',
        ['sequence'],
        postgresql_where=sa.text('NOT published'),
    )


def downgrade() -> None:
    op.drop_table('trajectory_ingress_outbox')
