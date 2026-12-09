"""Store each Agent Canvas App entrypoint once, and let Apps store data.

Entrypoints are keyed by their SHA-256: organizations that approve the same
code share one stored copy, and the hash doubles as the file's ETag.

A storage key with a ``user_id`` belongs to that member and goes when they
leave the organization; a key without one is shared with the organization.
Keys stay when an app is removed, so there is no foreign key to the app; each
key records the source of the app that stored it, so an app approved again
from another source does not get them.

Revision ID: 238
Revises: 237
Create Date: 2026-12-09
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '238'
down_revision: str | None = '237'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'canvas_app_bundle',
        # Lowercase hex SHA-256 of ``content``.
        sa.Column('sha256', sa.String(), primary_key=True),
        sa.Column('content', sa.LargeBinary(), nullable=False),
    )
    op.execute(
        'INSERT INTO canvas_app_bundle (sha256, content) '
        "SELECT DISTINCT encode(sha256(bundle), 'hex'), bundle FROM org_canvas_app"
    )
    op.add_column(
        'org_canvas_app', sa.Column('bundle_sha256', sa.String(), nullable=True)
    )
    op.execute(
        "UPDATE org_canvas_app SET bundle_sha256 = encode(sha256(bundle), 'hex')"
    )
    op.alter_column('org_canvas_app', 'bundle_sha256', nullable=False)
    op.create_foreign_key(
        'org_canvas_app_bundle_sha256_fkey',
        'org_canvas_app',
        'canvas_app_bundle',
        ['bundle_sha256'],
        ['sha256'],
    )
    op.create_index(
        'ix_org_canvas_app_bundle_sha256', 'org_canvas_app', ['bundle_sha256']
    )
    op.drop_column('org_canvas_app', 'bundle')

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

    op.add_column(
        'org_canvas_app', sa.Column('bundle', sa.LargeBinary(), nullable=True)
    )
    op.execute(
        'UPDATE org_canvas_app SET bundle = canvas_app_bundle.content '
        'FROM canvas_app_bundle '
        'WHERE canvas_app_bundle.sha256 = org_canvas_app.bundle_sha256'
    )
    op.alter_column('org_canvas_app', 'bundle', nullable=False)
    op.drop_index('ix_org_canvas_app_bundle_sha256', table_name='org_canvas_app')
    op.drop_column('org_canvas_app', 'bundle_sha256')
    op.drop_table('canvas_app_bundle')
