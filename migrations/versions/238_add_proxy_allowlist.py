"""Add proxy_allowlist: the URLs the app server may connect to for a user.

Where the app server proxies a request to a user-supplied URL, the connection is
limited to URLs that match an enabled row for that feature's purpose (OHE-4336).
The first purpose is ``mcp`` (the MCP connection test, OAuth install flow and
call-tool route). The table starts with the remote servers of the extensions
integration catalog under that purpose; a super admin adds the rest.

Revision ID: 238
Revises: 237
Create Date: 2026-12-09
"""

from datetime import UTC, datetime
from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '238'
down_revision: str | None = '237'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (host_pattern, path_prefix, description). Every entry is https on port 443,
# purpose ``mcp``.
_SEED: list[tuple[str, str, str]] = [
    ('api.githubcopilot.com', '/mcp', 'GitHub'),
    ('api.salesforce.com', '/platform/mcp', 'Salesforce'),
    ('app.tryordinal.com', '/api/mcp', 'Ordinal'),
    ('gitlab.com', '/api/v4/mcp', 'GitLab.com'),
    ('huggingface.co', '/mcp', 'Hugging Face'),
    ('mcp.atlassian.com', '/', 'Atlassian Rovo (Jira, Confluence, Bitbucket)'),
    ('*.mcp.cloudflare.com', '/', 'Cloudflare'),
    ('mcp.datadoghq.com', '/', 'Datadog'),
    ('mcp.deepwiki.com', '/', 'DeepWiki'),
    ('mcp.granola.ai', '/', 'Granola'),
    ('mcp.hubspot.com', '/', 'HubSpot'),
    ('mcp.linear.app', '/', 'Linear'),
    ('mcp.mail.superhuman.com', '/', 'Superhuman Mail'),
    ('mcp.miro.com', '/', 'Miro'),
    ('mcp.monday.com', '/', 'monday.com'),
    ('mcp.paypal.com', '/', 'PayPal'),
    ('mcp.posthog.com', '/', 'PostHog'),
    ('mcp.sentry.dev', '/', 'Sentry'),
    ('mcp.slack.com', '/', 'Slack'),
    ('mcp.stripe.com', '/', 'Stripe'),
    ('mcp.vanta.com', '/', 'Vanta'),
    ('mcp.webflow.com', '/', 'Webflow'),
]


def upgrade() -> None:
    table = op.create_table(
        'proxy_allowlist',
        sa.Column('id', sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column('purpose', sa.String(32), nullable=False),
        sa.Column('scheme', sa.String(5), nullable=False),
        sa.Column('host_pattern', sa.String(253), nullable=False),
        sa.Column('port', sa.Integer(), nullable=False),
        sa.Column('path_prefix', sa.String(), nullable=False),
        sa.Column('description', sa.String(), nullable=True),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('created_by', sa.String(), nullable=True),
        sa.Column('updated_by', sa.String(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            'purpose',
            'scheme',
            'host_pattern',
            'port',
            'path_prefix',
            name='uq_proxy_allowlist_target',
        ),
        sa.CheckConstraint(
            "purpose ~ '^[a-z][a-z0-9_]*$'", name='ck_proxy_allowlist_purpose'
        ),
        sa.CheckConstraint(
            "scheme IN ('http', 'https')", name='ck_proxy_allowlist_scheme'
        ),
        sa.CheckConstraint('port BETWEEN 1 AND 65535', name='ck_proxy_allowlist_port'),
    )
    now = datetime.now(UTC)
    op.bulk_insert(
        table,
        [
            {
                'purpose': 'mcp',
                'scheme': 'https',
                'host_pattern': host,
                'port': 443,
                'path_prefix': path,
                'description': description,
                'enabled': True,
                'created_at': now,
                'updated_at': now,
            }
            for host, path, description in _SEED
        ],
    )


def downgrade() -> None:
    op.drop_table('proxy_allowlist')
