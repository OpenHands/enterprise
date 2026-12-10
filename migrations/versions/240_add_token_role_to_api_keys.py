"""Add token_role column to api_keys table.

``token_role`` holds the access level of an API key (see
``server/auth/access_levels.py``). Existing rows stay NULL, which means full
access, so behaviour is unchanged for every key created before this migration.

Only a build that reads the column enforces a level. The downgrade therefore
expires the keys that have one before it drops the column: without it they
would turn into full-access keys.

Revision ID: 240
Revises: 239
Create Date: 2026-12-05
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '240'
down_revision: str | None = '239'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('api_keys', sa.Column('token_role', sa.String(64), nullable=True))


def downgrade() -> None:
    # ``expires_at`` is stored as naive UTC, and every build rejects a key
    # past it.
    op.execute(
        "UPDATE api_keys SET expires_at = timezone('utc', now()) "
        'WHERE token_role IS NOT NULL '
        "AND (expires_at IS NULL OR expires_at > timezone('utc', now()))"
    )
    op.drop_column('api_keys', 'token_role')
