"""Add ``observability_config`` to ``org`` for a per-organization tracing backend.

An org Admin or Owner can point the org's sandboxes at its own Laminar project
or OTLP endpoint instead of the deployment's. The column is EncryptedJSON
(stored as String), like ``org.mcp_servers``, because it carries the backend's
credentials inline.

Data migration: no backfill. Existing rows read back as ``NULL``, which keeps
the deployment's tracing configuration.

Revision ID: 253
Revises: 252
Create Date: 2026-12-18
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '253'
down_revision: str | None = '252'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('org', sa.Column('observability_config', sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column('org', 'observability_config')
