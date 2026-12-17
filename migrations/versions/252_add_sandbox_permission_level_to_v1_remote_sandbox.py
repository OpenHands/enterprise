"""Add sandbox_permission_level to v1_remote_sandbox.

The access level of the credentials a sandbox holds, fixed when the sandbox
starts. NULL is full access, which every existing sandbox has. The column has
no default and no constraint, so app servers still on the previous release keep
inserting rows during a deploy.

Revision ID: 252
Revises: 251
Create Date: 2026-12-16
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '252'
down_revision: str | None = '251'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'v1_remote_sandbox',
        sa.Column('sandbox_permission_level', sa.String(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('v1_remote_sandbox', 'sandbox_permission_level')
