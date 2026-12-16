"""Add the last license check to instance_settings.

Revision ID: 249
Revises: 248
Create Date: 2026-12-15
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '249'
down_revision: str | None = '248'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'instance_settings',
        sa.Column('license_last_checked_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        'instance_settings',
        sa.Column('license_last_check_succeeded', sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('instance_settings', 'license_last_check_succeeded')
    op.drop_column('instance_settings', 'license_last_checked_at')
