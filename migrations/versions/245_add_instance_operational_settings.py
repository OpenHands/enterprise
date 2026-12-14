"""Store Super Admin operational overrides.

Revision ID: 245
Revises: 244
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = '245'
down_revision = '244'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('instance_settings', sa.Column('operational_settings', JSONB()))


def downgrade() -> None:
    op.drop_column('instance_settings', 'operational_settings')
