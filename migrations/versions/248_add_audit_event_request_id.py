"""Add audit_event.request_id: the ID of the request that made the change.

The application log lines of a request carry the same ID, so an audit event
can be matched to them. Events recorded before this migration stay NULL: the
table rejects every UPDATE.

Revision ID: 248
Revises: 247
Create Date: 2026-12-13
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '248'
down_revision: str | None = '247'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('audit_event', sa.Column('request_id', sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column('audit_event', 'request_id')
