"""Add the Agent Canvas App entrypoint SHA-256 and the Apps' storage table.

Revision ID: 245
Revises: 244
Create Date: 2026-12-09
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '245'
down_revision: str | None = '244'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'org_canvas_app', sa.Column('bundle_sha256', sa.String(), nullable=True)
    )
    op.execute(
        "UPDATE org_canvas_app SET bundle_sha256 = encode(sha256(bundle), 'hex')"
    )
    op.alter_column('org_canvas_app', 'bundle_sha256', nullable=False)

    op.create_table(
        'org_canvas_app_storage',
        sa.Column('id', sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            'org_id',
            sa.UUID(),
            sa.ForeignKey('org.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=True),
        sa.Column('key', sa.String(), nullable=False),
        sa.Column('value', sa.JSON(), nullable=False),
        sa.Column('size', sa.Integer(), nullable=False),
        sa.Column('source', sa.String(), nullable=False),
        sa.Column('repo_path', sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ['org_id', 'user_id'],
            ['org_member.org_id', 'org_member.user_id'],
            ondelete='CASCADE',
        ),
    )
    op.create_index(
        'uq_org_canvas_app_storage_user_key',
        'org_canvas_app_storage',
        ['org_id', 'name', 'user_id', 'key'],
        unique=True,
        postgresql_where=sa.text('user_id IS NOT NULL'),
    )
    op.create_index(
        'uq_org_canvas_app_storage_org_key',
        'org_canvas_app_storage',
        ['org_id', 'name', 'key'],
        unique=True,
        postgresql_where=sa.text('user_id IS NULL'),
    )
    op.create_index(
        'ix_org_canvas_app_storage_org_name',
        'org_canvas_app_storage',
        ['org_id', 'name'],
    )


def downgrade() -> None:
    op.drop_table('org_canvas_app_storage')
    op.drop_column('org_canvas_app', 'bundle_sha256')
