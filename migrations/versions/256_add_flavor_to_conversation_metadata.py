"""Add flavor column to conversation_metadata table.

Records the domain flavor a conversation belongs to (for example 'cyber' or
'finance'). NULL means an ordinary conversation, so existing rows are not
changed.

Revision ID: 256
Revises: 255
Create Date: 2027-01-02
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '256'
down_revision: str | None = '255'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'conversation_metadata',
        sa.Column('flavor', sa.String(), nullable=True),
    )
    op.create_index(
        op.f('ix_conversation_metadata_flavor'),
        'conversation_metadata',
        ['flavor'],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f('ix_conversation_metadata_flavor'),
        table_name='conversation_metadata',
    )
    op.drop_column('conversation_metadata', 'flavor')
