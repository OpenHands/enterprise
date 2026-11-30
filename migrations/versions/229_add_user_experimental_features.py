"""Add experimental_features to the user table.

Revision ID: 229
Revises: 228
Create Date: 2026-11-30
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '229'
down_revision: str | None = '228'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'user',
        sa.Column(
            'experimental_features',
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )


def downgrade() -> None:
    op.drop_column('user', 'experimental_features')
