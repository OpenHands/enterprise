"""Track pending message sends with an unconfirmed outcome."""

import sqlalchemy as sa
from alembic import op

revision = '232'
down_revision = '230'


def upgrade() -> None:
    op.add_column(
        'pending_messages', sa.Column('delivery_status', sa.String(20), nullable=True)
    )
    # Legacy drains rewrote the task alias before making their first POST.
    op.execute(
        "UPDATE pending_messages SET delivery_status = 'unconfirmed' "
        "WHERE conversation_id NOT LIKE 'task-%'"
    )


def downgrade() -> None:
    op.drop_column('pending_messages', 'delivery_status')
