"""Let Agent Canvas Apps store data for a member or for their organization.

A key with a ``user_id`` belongs to that member and goes when they leave the
organization; a key without one is shared with the organization. Keys stay
when an app is removed, so there is no foreign key to the app; each key records
the source of the app that stored it, so an app approved again from another
source does not get them.

Revision ID: 236
Revises: 235
Create Date: 2026-12-03
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '236'
down_revision: str | None = '235'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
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


def downgrade() -> None:
    op.drop_table('org_canvas_app_storage')
