"""Add proxy_allowlist: the URLs the app server may connect to for a user.

Where the app server proxies a request to a user-supplied URL, the connection is
limited to URLs that match an enabled row for that feature's purpose (OHE-4336).
The first purpose is ``mcp`` (the MCP connection test, OAuth install flow and
call-tool route). The table starts with the remote servers of the extensions
integration catalog under that purpose, then adds the hosts of the MCP servers
users and organizations have already saved, so the servers in use keep working.
A saved server that cannot be turned into a safe row is skipped and logged. The
imported rows are marked in their description for a review, because the saved
URLs were typed by users.

Revision ID: 238
Revises: 237
Create Date: 2026-12-09
"""

import ipaddress
import json
import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Sequence
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

revision: str = '238'
down_revision: str | None = '237'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger('alembic.runtime.migration')

IMPORT_DESCRIPTION = 'Imported from existing MCP settings (review)'
_DEFAULT_PORTS = {'http': 80, 'https': 443}
_LABEL = re.compile(r'^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$')
_UNSAFE_PATH = re.compile(r'[\x00-\x20\x7f\\]|%(2f|5c)', re.IGNORECASE)

# (table, column, how the column is shaped, SQL that names the row in the log).
# Plain columns hold the server map (optionally under ``mcpServers``); the org
# column holds ``{servers: {name: {managed_by, server}}}``.
_SOURCES = (
    ('org_member', 'mcp_config', 'plain', "org_id::text || '/' || user_id::text"),
    ('user_settings', 'mcp_config', 'plain', 'id::text'),
    ('org', 'mcp_servers', 'org', 'id::text'),
)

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


class _Skip(Exception):
    pass


def _decrypt_json(value: str) -> Any:
    from storage.encrypt_utils import decrypt_value

    return json.loads(decrypt_value(value))


def _saved_servers(table: str, column: str, shape: str, row_name: str) -> Iterator:
    """Yield ``(row, server name, server dict)`` for every saved server."""
    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            f'SELECT {row_name} AS row_name, {column} AS value '  # noqa: S608
            f'FROM {table} WHERE {column} IS NOT NULL'
        )
    ).fetchall()
    for row in rows:
        where = f'{table} {row.row_name}'
        try:
            value = _decrypt_json(row.value)
        except Exception as exc:
            logger.warning(
                'proxy_allowlist import: cannot read %s.%s of %s (%s)',
                table,
                column,
                where,
                type(exc).__name__,
            )
            continue
        if shape == 'org':
            entries = value.get('servers') if isinstance(value, dict) else None
            servers = {
                name: entry.get('server')
                for name, entry in (entries or {}).items()
                if isinstance(entry, dict)
            }
        else:
            servers = value.get('mcpServers', value) if isinstance(value, dict) else {}
        for name, server in (servers or {}).items():
            if isinstance(server, dict):
                yield where, str(name), server


def _import_target(url: object) -> tuple[str, str, int, str]:
    """``(scheme, host, port, path prefix)`` for a saved URL, or raise ``_Skip``."""
    if not isinstance(url, str):
        raise _Skip('its URL is not a string')
    if '${' in url:
        raise _Skip('its URL references a secret, which cannot be read here')
    if re.search(r'[\x00-\x20\x7f\\]', url):
        raise _Skip('its URL has a space, control character or backslash')
    try:
        parts = urlsplit(url)
        port = parts.port
        hostname = parts.hostname
    except ValueError:
        raise _Skip('its URL cannot be parsed') from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not hostname:
        raise _Skip('its URL is not an http(s) URL with a host')
    if '@' in parts.netloc or '%' in hostname:
        raise _Skip('its URL has user info or an encoded host')
    if port == 0:
        raise _Skip('its URL port is not valid')
    host = hostname.lower().rstrip('.')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            host = host.encode('idna').decode('ascii')
        except UnicodeError:
            raise _Skip('its host is not a valid name') from None
        labels = host.split('.')
        if (
            len(host) > 253
            or not all(_LABEL.match(label) for label in labels)
            or labels[-1].isdigit()
        ):
            raise _Skip('its host is not a valid name')
        if host == 'localhost' or host.endswith('.localhost'):
            raise _Skip('its host is the local machine')
    else:
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_unspecified
            or address.is_multicast
            or address.is_reserved
        ):
            raise _Skip('its host is a loopback, link-local or special address')
    if _UNSAFE_PATH.search(parts.path) or any(
        segment in ('.', '..') for segment in parts.path.split('/')
    ):
        raise _Skip('its URL path is not safe to match')
    path = parts.path.rstrip('/') or '/'
    return scheme, host, port or _DEFAULT_PORTS[scheme], path


def _host_matches(pattern: str, host: str) -> bool:
    if not pattern.startswith('*.'):
        return host == pattern
    suffix = pattern[1:]
    label = host[: -len(suffix)]
    return host.endswith(suffix) and bool(label) and '.' not in label


def _covered(rules: set[tuple[str, str, int, str]], target) -> bool:
    scheme, host, port, path = target
    return any(
        rule_scheme == scheme
        and rule_port == port
        and _host_matches(pattern, host)
        and (prefix == '/' or path == prefix or path.startswith(prefix + '/'))
        for rule_scheme, pattern, rule_port, prefix in rules
    )


def _import_saved_servers(table: sa.Table, now: datetime) -> None:
    rules = {('https', host, 443, path) for host, path, _description in _SEED}
    imported: list[dict[str, Any]] = []
    skipped = covered = 0
    for source in _SOURCES:
        for where, name, server in _saved_servers(*source):
            if not server.get('url'):
                continue  # a stdio server runs in the sandbox
            try:
                target = _import_target(server['url'])
            except _Skip as reason:
                skipped += 1
                logger.warning(
                    'proxy_allowlist import: skipped MCP server %r of %s: %s',
                    name,
                    where,
                    reason,
                )
                continue
            if _covered(rules, target):
                covered += 1
                continue
            scheme, host, port, path = target
            rules.add((scheme, host, port, path))
            imported.append(
                {
                    'purpose': 'mcp',
                    'scheme': scheme,
                    'host_pattern': host,
                    'port': port,
                    'path_prefix': path,
                    'description': IMPORT_DESCRIPTION,
                    'enabled': True,
                    'created_by': 'migration',
                    'created_at': now,
                    'updated_at': now,
                }
            )
    if imported:
        op.bulk_insert(table, imported)
    logger.info(
        'proxy_allowlist import: %d rows added, %d servers already covered, %d skipped',
        len(imported),
        covered,
        skipped,
    )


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
    _import_saved_servers(table, now)


def downgrade() -> None:
    op.drop_table('proxy_allowlist')
