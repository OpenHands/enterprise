"""Store each Agent Canvas App entrypoint once, keyed by its SHA-256.

Organizations that approve the same code now share one stored copy, and the
hash doubles as the bundle's ETag. Existing apps keep their entrypoint.

Revision ID: 231
Revises: 230
Create Date: 2026-12-03
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '231'
down_revision: str | None = '230'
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


def downgrade() -> None:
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
