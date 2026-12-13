"""Seed a $17 test campaign and two eligible grants.

Adds a ``cloud_test_17`` campaign ($17) and eligible, ungranted
``promotional_credit_grant`` rows for two placeholder test emails. Lets us
verify end-to-end that the granted amount comes from the campaign row,
not the global default.

This is a data-only migration: the schema was created in 243. Separating
the seed from 243 ensures it runs on databases where 243 was applied
before the seed existed (alembic never re-runs an applied migration).
Safe to re-run: the campaign is inserted only if it does not already
exist, and grants are upserted on the (campaign_id, email) unique
constraint.

Revision ID: 244
Revises: 243
Create Date: 2026-12-11
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '244'
down_revision: str | None = '243'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TEST_CAMPAIGN_NAME = 'cloud_test_17'
_TEST_CAMPAIGN_AMOUNT = 17.0
_TEST_EMAILS = ('preview-test-1@openhands.dev', 'preview-test-2@openhands.dev')


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            f"""
            INSERT INTO promotional_campaign (name, amount_usd, active)
            VALUES ('{_TEST_CAMPAIGN_NAME}', {_TEST_CAMPAIGN_AMOUNT}, true)
            ON CONFLICT (name) DO NOTHING
            """
        )
    )
    row = bind.execute(
        sa.text(
            f"SELECT id FROM promotional_campaign WHERE name = '{_TEST_CAMPAIGN_NAME}'"
        )
    ).fetchone()
    if row is None:
        return
    campaign_id = row[0]
    bind.execute(
        sa.text(
            """
            INSERT INTO promotional_credit_grant
                (campaign_id, email, eligible, status)
            VALUES (:campaign_id, :email, true, 'pending')
            ON CONFLICT (campaign_id, email) DO NOTHING
            """
        ),
        [{'campaign_id': campaign_id, 'email': email} for email in _TEST_EMAILS],
    )


def downgrade() -> None:
    op.execute(
        f"""
        DELETE FROM promotional_credit_grant
        WHERE campaign_id = (
            SELECT id FROM promotional_campaign
            WHERE name = '{_TEST_CAMPAIGN_NAME}'
        )
        """
    )
    op.execute(f"DELETE FROM promotional_campaign WHERE name = '{_TEST_CAMPAIGN_NAME}'")
