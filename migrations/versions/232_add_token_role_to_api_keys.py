"""Add token_role column to api_keys table.

``token_role`` holds the access level of an API key (see
``server/auth/access_levels.py``). Existing rows stay NULL, which means full
access, so behaviour is unchanged for every key created before this migration.

Revision ID: 232
Revises: 231
Create Date: 2026-12-05
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '232'
down_revision: str | None = '231'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('api_keys', sa.Column('token_role', sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column('api_keys', 'token_role')
