"""Track protected trajectory enrollment and deletion publication."""

import sqlalchemy as sa
from alembic import op

revision = '239'
down_revision = '238'

_TABLE = 'trajectory_lifecycle_outbox'


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column('owner', sa.String(), primary_key=True),
        sa.Column('conversation_id', sa.Uuid(), primary_key=True),
        sa.Column(
            'ready_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('published_at', sa.DateTime(timezone=True)),
        sa.Column(
            'failures', sa.Integer(), nullable=False, server_default=sa.text('0')
        ),
        sa.Column('blocked', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('reason', sa.String()),
    )


def downgrade() -> None:
    op.execute(f'LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE')
    op.execute(
        f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM {_TABLE}) THEN
                RAISE EXCEPTION 'Cannot drop the trajectory lifecycle outbox with enrollment evidence';
            END IF;
        END $$
        """
    )
    op.drop_table(_TABLE)
