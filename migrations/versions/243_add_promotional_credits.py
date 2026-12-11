"""Add promotional credit campaign and grant tables.

Cloud users who accept the promotional terms receive a one-time credit
allowance on their personal workspace. A ``promotional_campaign`` row defines
a campaign (amount, name), and ``promotional_credit_grant`` records, per
(user email, campaign), whether the user is eligible and whether the grant
has been applied. Eligibility can be seeded by email before a user account
exists; the grant is applied lazily on terms acceptance or next login.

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

_TEST_CAMPAIGN_NAME = 'cloud_test_17'
_TEST_CAMPAIGN_AMOUNT = 17.0
_TEST_EMAILS = ('neubig@gmail.com', 'juan@juan.com.uy')


def upgrade() -> None:
    op.create_table(
        'promotional_campaign',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('name', sa.String(length=128), nullable=False, unique=True),
        sa.Column('amount_usd', sa.Float, nullable=False),
        sa.Column('active', sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column(
            'created_at',
            sa.DateTime,
            nullable=False,
            server_default=sa.func.now(),
        ),
    )

    op.create_table(
        'promotional_credit_grant',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            'campaign_id',
            sa.Integer,
            sa.ForeignKey('promotional_campaign.id', ondelete='CASCADE'),
            nullable=False,
            index=True,
        ),
        sa.Column('email', sa.String(length=255), nullable=False, index=True),
        sa.Column('eligible', sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column(
            'status', sa.String(length=16), nullable=False, server_default='pending'
        ),
        sa.Column('granted_at', sa.DateTime, nullable=True),
        sa.Column('previous_cap', sa.Float, nullable=True),
        sa.Column('target_cap', sa.Float, nullable=True),
        sa.Column('spend_at_grant', sa.Float, nullable=True),
        sa.Column('from_free_tier', sa.Boolean, nullable=True),
        sa.Column(
            'user_id',
            sa.UUID,
            sa.ForeignKey('user.id', ondelete='SET NULL'),
            nullable=True,
            index=True,
        ),
        sa.Column(
            'created_at',
            sa.DateTime,
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            'campaign_id', 'email', name='uq_promotional_grant_campaign_email'
        ),
    )

    # Seed a $17 test campaign + two eligible grants so we can verify
    # end-to-end that the granted amount comes from the campaign row.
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
    if row is not None:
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
    op.drop_table('promotional_credit_grant')
    op.drop_table('promotional_campaign')
