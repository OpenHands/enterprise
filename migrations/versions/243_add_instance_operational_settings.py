"""Store Super Admin operational overrides.

Revision ID: 243
Revises: 242
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = '243'
down_revision = '242'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('instance_settings', sa.Column('operational_settings', JSONB()))


def downgrade() -> None:
    op.drop_column('instance_settings', 'operational_settings')
