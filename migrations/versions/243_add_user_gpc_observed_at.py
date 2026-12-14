"""Record the first Global Privacy Control signal observed for a user."""

import sqlalchemy as sa
from alembic import op

revision = '243'
down_revision = '242'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'user', sa.Column('gpc_observed_at', sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column('user', 'gpc_observed_at')
