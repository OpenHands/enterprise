"""Add conversation_metadata_saas.free_model_counted_at for the daily free-model limit.

Revision ID: 255
Revises: 254
Create Date: 2026-12-17
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '255'
down_revision: str | None = '254'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'conversation_metadata_saas',
        sa.Column('free_model_counted_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        'ix_conversation_metadata_saas_user_id_free_model_counted_at',
        'conversation_metadata_saas',
        ['user_id', 'free_model_counted_at'],
        postgresql_where=sa.text('free_model_counted_at IS NOT NULL'),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(
        'ix_conversation_metadata_saas_user_id_free_model_counted_at',
        table_name='conversation_metadata_saas',
        if_exists=True,
    )
    op.drop_column('conversation_metadata_saas', 'free_model_counted_at')
