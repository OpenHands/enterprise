"""Track queued messages that require owner-initiated retry."""

import sqlalchemy as sa
from alembic import op

revision = '236'
down_revision = '235'


def upgrade() -> None:
    op.add_column(
        'pending_messages',
        sa.Column(
            'owner_retry_only', sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column('pending_messages', 'owner_retry_only')
