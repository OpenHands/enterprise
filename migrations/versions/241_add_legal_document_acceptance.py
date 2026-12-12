"""Record which version of each legal document a user accepted, and when.

Revision ID: 241
Revises: 240
Create Date: 2026-12-11
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '241'
down_revision: str | None = '240'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'legal_document_acceptance',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            'user_id',
            sa.UUID(),
            sa.ForeignKey('user.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('document', sa.String(64), nullable=False),
        sa.Column('version', sa.String(32), nullable=False),
        sa.Column('accepted_at', sa.DateTime(), nullable=False),
    )
    op.create_index(
        'ix_legal_document_acceptance_user_id',
        'legal_document_acceptance',
        ['user_id'],
    )


def downgrade() -> None:
    op.drop_index(
        'ix_legal_document_acceptance_user_id',
        table_name='legal_document_acceptance',
    )
    op.drop_table('legal_document_acceptance')
