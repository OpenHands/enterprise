"""Add the org switch that requires verification confirmation, off for every org.

While on, the org's own confirmation settings are a floor member settings
cannot weaken.

Revision ID: 234
Revises: 233
Create Date: 2026-12-05
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '234'
down_revision: str | None = '233'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'org',
        sa.Column(
            'require_verification_confirmation',
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column('org', 'require_verification_confirmation')
