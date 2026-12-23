"""Record when a member's LLM gateway key was last checked against the gateway.

Revision ID: 255
Revises: 254
Create Date: 2026-12-10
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
        'customer_gateway_member_credential',
        sa.Column('last_validated_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('customer_gateway_member_credential', 'last_validated_at')
