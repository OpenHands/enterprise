"""Add llm_profiles to org_member for personal LLM profiles.

Personal LLM profiles belong to one member of one org, next to that member's
personal Agent Profiles (migration 199) that reference them. The column mirrors
``org.llm_profiles``: an EncryptedJSON column (stored as String) holding the
same ``{profiles: {<name>: LLM}, active}`` envelope.

``user.llm_profiles`` is not a substitute: it is user-wide and every settings
save copies the current org's profiles onto it.

Data migration: no backfill. Existing rows read back as ``NULL`` (no personal
LLM profiles).

Revision ID: 231
Revises: 230
Create Date: 2026-12-03
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '231'
down_revision: str | None = '230'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('org_member', sa.Column('llm_profiles', sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column('org_member', 'llm_profiles')
