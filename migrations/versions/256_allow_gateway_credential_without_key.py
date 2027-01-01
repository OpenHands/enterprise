"""Let a member's LLM gateway credential row exist without a key.

Moving an org's gateway to another host clears every member's key instead of
deleting the row, so the member's ``enabled`` flag and ``policy_version`` survive:
a member disabled before the move stays disabled, and inference tokens revoked
before it stay revoked. A row without a key gives the member no gateway access.

Revision ID: 256
Revises: 255
Create Date: 2026-12-31
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '256'
down_revision: str | None = '255'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = 'customer_gateway_member_credential'


def upgrade() -> None:
    op.alter_column(TABLE, 'ciphertext', existing_type=sa.String(), nullable=True)
    op.alter_column(TABLE, 'fingerprint', existing_type=sa.String(16), nullable=True)


def downgrade() -> None:
    # A row without a key gives no access, the same as no row, which is all the
    # earlier schema can express.
    op.execute(f'DELETE FROM {TABLE} WHERE ciphertext IS NULL OR fingerprint IS NULL')
    op.alter_column(TABLE, 'fingerprint', existing_type=sa.String(16), nullable=False)
    op.alter_column(TABLE, 'ciphertext', existing_type=sa.String(), nullable=False)
