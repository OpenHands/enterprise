"""Record which version of each legal document a user accepted, and when.

Revision ID: 242
Revises: 241
Create Date: 2026-12-11
"""

from importlib import import_module
from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '242'
down_revision: str | None = '241'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Two migrations shipped as 241. A DB stamped by the legal migration
    # already has acceptance records, but may never have run the gateway migration.
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table('gateway_config'):
        import_module('migrations.versions.241_add_gateway_config').upgrade()
    if inspector.has_table('legal_document_acceptance'):
        return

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
