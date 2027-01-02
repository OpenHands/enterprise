"""Add the tables of the Cyber flavor.

``cyber_domain`` holds the hostnames an organization has added for
verification, ``cyber_authorization`` each person's confirmation that they may
test one, ``cyber_run`` the security tests, ``cyber_finding`` what they found,
and ``cyber_fix_run`` the agents that fix a finding. All of it belongs to an
organization and goes with it.

Revision ID: 257
Revises: 256
Create Date: 2027-01-02
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '257'
down_revision: str | None = '256'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id() -> sa.Column:
    return sa.Column('id', sa.UUID(), primary_key=True)


def _org() -> sa.Column:
    return sa.Column('org_id', sa.UUID(), nullable=False)


def _time(name: str, *, now: bool = False) -> sa.Column:
    if now:
        return sa.Column(
            name,
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        )
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def _org_fk() -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(['org_id'], ['org.id'], ondelete='CASCADE')


def upgrade() -> None:
    op.create_table(
        'cyber_domain',
        _id(),
        _org(),
        sa.Column('hostname', sa.String(253), nullable=False),
        sa.Column('token', sa.String(64), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='pending'),
        sa.Column('created_by_user_id', sa.UUID(), nullable=True),
        _time('created_at', now=True),
        _time('verified_at'),
        _time('last_checked_at'),
        sa.Column('last_check_result', sa.String(16), nullable=True),
        _time('expires_at'),
        sa.Column('local_test', sa.Boolean(), nullable=False, server_default='false'),
        _org_fk(),
        sa.UniqueConstraint('org_id', 'hostname', name='uq_cyber_domain_org_hostname'),
    )

    op.create_table(
        'cyber_authorization',
        _id(),
        _org(),
        sa.Column('domain_id', sa.UUID(), nullable=True),
        sa.Column('hostname', sa.String(253), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=True),
        sa.Column('text_version', sa.String(32), nullable=False),
        _time('confirmed_at', now=True),
        _org_fk(),
        sa.ForeignKeyConstraint(
            ['domain_id'], ['cyber_domain.id'], ondelete='SET NULL'
        ),
    )
    op.create_index(
        'ix_cyber_authorization_org_hostname_user',
        'cyber_authorization',
        ['org_id', 'hostname', 'user_id'],
    )

    op.create_table(
        'cyber_run',
        _id(),
        _org(),
        sa.Column('domain_id', sa.UUID(), nullable=True),
        sa.Column('hostname', sa.String(253), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=True),
        sa.Column('conversation_id', sa.UUID(), nullable=False),
        sa.Column('authorization_id', sa.UUID(), nullable=True),
        sa.Column('status', sa.String(16), nullable=False, server_default='starting'),
        sa.Column('stop_reason', sa.String(32), nullable=True),
        sa.Column('phase', sa.String(16), nullable=True),
        sa.Column('local_test', sa.Boolean(), nullable=False, server_default='false'),
        sa.Column('sandbox_id', sa.String(255), nullable=True),
        sa.Column('gateway_token_digest', sa.String(64), nullable=True),
        sa.Column('requests_allowed', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('requests_refused', sa.Integer(), nullable=False, server_default='0'),
        _time('created_at', now=True),
        _time('started_at'),
        _time('ended_at'),
        _org_fk(),
        sa.ForeignKeyConstraint(
            ['domain_id'], ['cyber_domain.id'], ondelete='SET NULL'
        ),
        sa.ForeignKeyConstraint(
            ['authorization_id'], ['cyber_authorization.id'], ondelete='SET NULL'
        ),
        sa.UniqueConstraint('conversation_id', name='uq_cyber_run_conversation'),
        sa.UniqueConstraint('gateway_token_digest', name='uq_cyber_run_gateway_token'),
    )
    op.create_index('ix_cyber_run_org_created', 'cyber_run', ['org_id', 'created_at'])

    op.create_table(
        'cyber_finding',
        _id(),
        _org(),
        sa.Column('run_id', sa.UUID(), nullable=False),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('severity', sa.String(16), nullable=False),
        sa.Column('confidence', sa.String(16), nullable=False),
        sa.Column('location', sa.Text(), nullable=False),
        sa.Column('summary', sa.Text(), nullable=False),
        sa.Column('evidence', sa.Text(), nullable=False, server_default=''),
        sa.Column('impact', sa.Text(), nullable=False, server_default=''),
        sa.Column('remediation', sa.Text(), nullable=False, server_default=''),
        sa.Column('confidence_note', sa.Text(), nullable=False, server_default=''),
        sa.Column('status', sa.String(16), nullable=False, server_default='open'),
        _time('created_at', now=True),
        _org_fk(),
        sa.ForeignKeyConstraint(['run_id'], ['cyber_run.id'], ondelete='CASCADE'),
    )
    op.create_index('ix_cyber_finding_run', 'cyber_finding', ['run_id'])
    op.create_index(
        'ix_cyber_finding_org_status', 'cyber_finding', ['org_id', 'status']
    )

    op.create_table(
        'cyber_fix_run',
        _id(),
        _org(),
        sa.Column('finding_id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=True),
        sa.Column('conversation_id', sa.UUID(), nullable=True),
        sa.Column('repository', sa.String(255), nullable=False),
        sa.Column('base_branch', sa.String(255), nullable=True),
        sa.Column('status', sa.String(16), nullable=False, server_default='starting'),
        sa.Column('pull_request_url', sa.Text(), nullable=True),
        sa.Column('pull_request_number', sa.Integer(), nullable=True),
        _time('created_at', now=True),
        _time('updated_at', now=True),
        _org_fk(),
        sa.ForeignKeyConstraint(
            ['finding_id'], ['cyber_finding.id'], ondelete='CASCADE'
        ),
        sa.UniqueConstraint('conversation_id', name='uq_cyber_fix_run_conversation'),
    )
    op.create_index('ix_cyber_fix_run_finding', 'cyber_fix_run', ['finding_id'])


def downgrade() -> None:
    op.drop_table('cyber_fix_run')
    op.drop_table('cyber_finding')
    op.drop_table('cyber_run')
    op.drop_table('cyber_authorization')
    op.drop_table('cyber_domain')
