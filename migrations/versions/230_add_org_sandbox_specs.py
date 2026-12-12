"""Add the owner of an org-created sandbox spec and the limits for such specs.

Existing specs have no owner, so they stay managed by Super Admins only.

Revision ID: 230
Revises: 229
Create Date: 2026-12-02
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '230'
down_revision: str | None = '229'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'sandbox_spec_access',
        sa.Column(
            'owner_org_id',
            sa.UUID(),
            sa.ForeignKey('org.id', ondelete='SET NULL'),
            nullable=True,
        ),
    )
    op.add_column(
        'instance_settings',
        sa.Column('org_sandbox_spec_limits', sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('instance_settings', 'org_sandbox_spec_limits')
    op.drop_column('sandbox_spec_access', 'owner_org_id')
