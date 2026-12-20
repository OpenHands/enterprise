"""Add instance_settings.resolver_label: the issue label that starts the resolver.

A Super Admin saves it on the Instance Settings page. ``OH_RESOLVER_LABEL``
sets it at boot only while none is saved. NULL is the default.

Revision ID: 253
Revises: 252
Create Date: 2026-12-17
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '253'
down_revision: str | None = '252'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'instance_settings',
        sa.Column('resolver_label', sa.String(255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('instance_settings', 'resolver_label')
