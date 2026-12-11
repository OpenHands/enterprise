"""Add the sandbox specs an Org Admin allows for their organization (OHE-4441).

NULL, which every existing org gets, means the org has saved no allowlist and
may use every spec it is granted, as before. Nothing is backfilled.

A nullable column without a default is a catalog-only change in PostgreSQL,
so the brief lock on ``org`` does not wait on a table rewrite.

Revision ID: 243
Revises: 242
Create Date: 2026-12-11
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '243'
down_revision: str | None = '242'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'org',
        sa.Column('allowed_sandbox_spec_names', sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('org', 'allowed_sandbox_spec_names')
