"""Matching proxied URLs against the allowlist rules, and the service on the
real table (the seeded rows included)."""

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

from server.services import proxy_allowlist as allowlist
from server.services.proxy_allowlist import (
    PURPOSE_MCP,
    AllowlistRule,
    InvalidProxyUrlError,
    ProxyUrlNotAllowedError,
    ensure_proxy_url_allowed,
    host_is_allowlisted,
    invalidate_allowlist_cache,
    normalize_host_pattern,
    normalize_path_prefix,
    normalize_purpose,
    normalize_url,
    rule_matches,
)
from storage.proxy_allowlist_store import ProxyAllowlistStore


def _rule(host: str, path: str = '/', scheme: str = 'https', port: int = 443):
    return AllowlistRule(scheme=scheme, host_pattern=host, port=port, path_prefix=path)


def _matches(rule: AllowlistRule, url: str) -> bool:
    return rule_matches(rule, normalize_url(url))


@pytest.mark.parametrize(
    'url',
    [
        'https://mcp.example.com/mcp',
        'https://mcp.example.com',
        'https://MCP.Example.COM:443/mcp?x=1#frag',
        'https://mcp.example.com./mcp',
        'https://mcp.example.com/mcp/sub/path',
    ],
)
def test_an_exact_host_matches_however_the_url_is_written(url):
    assert _matches(_rule('mcp.example.com'), url)


@pytest.mark.parametrize(
    'url',
    [
        'https://mcp.example.com.evil.test/mcp',
        'https://evil-mcp.example.com/mcp',
        'https://example.com/mcp',
        'https://sub.mcp.example.com/mcp',
        'http://mcp.example.com/mcp',
        'https://mcp.example.com:8443/mcp',
        'https://mcp.example.org/mcp',
    ],
)
def test_other_hosts_schemes_and_ports_do_not_match(url):
    assert not _matches(_rule('mcp.example.com'), url)


@pytest.mark.parametrize(
    'url',
    [
        'https://mcp.example.com@evil.test/mcp',
        'https://user:pass@mcp.example.com/mcp',
        'https://evil.test\\@mcp.example.com/mcp',
        'https://mcp.example.com\\.evil.test/',
        'https://mcp.example.com /mcp',
        'https://mcp.example.com/mc\tp',
        'https://mcp.example.com/mcp\n',
        'https://mcp.example.com%2eevil.test/mcp',
        'https://mcp.example.com/a/../mcp',
        'https://mcp.example.com/a/%2e%2e/mcp',
        'https://mcp.example.com/a%2fb',
        'https://mcp.example.com/a%5Cb',
        'https://mcp.example.com:0/mcp',
        'https://mcp.example.com:99999/mcp',
        'ftp://mcp.example.com/mcp',
        'https:///mcp',
        'mcp.example.com/mcp',
        '//mcp.example.com/mcp',
        'https://[::1/mcp',
        'https://xn--/mcp',
        'http://127.1/mcp',
        'http://2130706433/mcp',
        'http://0x7f.1/mcp',
    ],
)
def test_urls_that_parsers_could_read_differently_are_rejected(url):
    with pytest.raises(InvalidProxyUrlError):
        normalize_url(url)


def test_a_unicode_host_is_compared_in_its_ascii_form():
    assert _matches(_rule('xn--bcher-kva.example'), 'https://bücher.example/mcp')
    assert not _matches(_rule('bucher.example'), 'https://bücher.example/mcp')


def test_a_wildcard_matches_exactly_one_label():
    rule = _rule('*.mcp.example.com')

    assert _matches(rule, 'https://docs.mcp.example.com/mcp')
    assert not _matches(rule, 'https://mcp.example.com/mcp')
    assert not _matches(rule, 'https://a.b.mcp.example.com/mcp')
    assert not _matches(rule, 'https://docs.mcp.example.com.evil.test/mcp')
    assert not _matches(rule, 'https://docsmcp.example.com/mcp')


@pytest.mark.parametrize(
    ('prefix', 'path', 'expected'),
    [
        ('/mcp', '/mcp', True),
        ('/mcp', '/mcp/', True),
        ('/mcp', '/mcp/v1', True),
        ('/mcp', '/mcpx', False),
        ('/mcp', '/other/mcp', False),
        ('/mcp', '/', False),
        ('/api/v4/mcp', '/api/v4/mcp', True),
        ('/api/v4/mcp', '/api/v4/users', False),
        ('/', '/anything', True),
        ('/MCP', '/mcp', False),
    ],
)
def test_a_path_prefix_ends_at_a_slash(prefix, path, expected):
    assert (
        _matches(_rule('mcp.example.com', prefix), f'https://mcp.example.com{path}')
        is expected
    )


def test_the_default_port_of_the_scheme_is_used():
    assert _matches(_rule('mcp.corp', scheme='http', port=80), 'http://mcp.corp/x')
    assert _matches(_rule('mcp.corp', port=8443), 'https://mcp.corp:8443/x')
    assert not _matches(_rule('mcp.corp', port=8443), 'https://mcp.corp/x')


def test_an_ip_literal_matches_only_an_identical_entry():
    assert _matches(
        _rule('10.0.0.5', scheme='http', port=8080), 'http://10.0.0.5:8080/mcp'
    )
    assert not _matches(
        _rule('10.0.0.5', scheme='http', port=8080), 'http://10.0.0.50:8080/mcp'
    )


@pytest.mark.parametrize(
    ('pattern', 'normalized'),
    [
        ('MCP.Example.com', 'mcp.example.com'),
        ('mcp.example.com.', 'mcp.example.com'),
        ('*.MCP.example.com', '*.mcp.example.com'),
        ('10.1.2.3', '10.1.2.3'),
    ],
)
def test_host_patterns_are_normalized(pattern, normalized):
    assert normalize_host_pattern(pattern) == normalized


@pytest.mark.parametrize(
    'pattern',
    [
        '',
        '*',
        '*.com',
        '*.',
        '**.example.com',
        'a.*.example.com',
        'mcp.*',
        'a b.com',
        'mcp_example.com',
        '-a.example.com',
        '*.10.0.0.5',
        'a..example.com',
        'http://x.com',
        '127.1',
        '*.0.0.5',
    ],
)
def test_bad_host_patterns_are_refused(pattern):
    with pytest.raises(InvalidProxyUrlError):
        normalize_host_pattern(pattern)


@pytest.mark.parametrize(
    ('prefix', 'normalized'),
    [('', '/'), ('/', '/'), ('/mcp/', '/mcp'), ('/api/v4/mcp', '/api/v4/mcp')],
)
def test_path_prefixes_are_normalized(prefix, normalized):
    assert normalize_path_prefix(prefix) == normalized


@pytest.mark.parametrize(
    'prefix', ['mcp', '/a/../b', '/a?x=1', '/a#b', '/a\\b', '/a%2fb']
)
def test_bad_path_prefixes_are_refused(prefix):
    with pytest.raises(InvalidProxyUrlError):
        normalize_path_prefix(prefix)


def _migration_seed() -> list[tuple[str, str, str]]:
    path = (
        Path(__file__).parents[4]
        / 'migrations'
        / 'versions'
        / '238_add_proxy_allowlist.py'
    )
    spec = importlib.util.spec_from_file_location('proxy_allowlist_migration', path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._SEED


@pytest.fixture
async def table(async_session_maker, monkeypatch):
    """The table as the migration leaves it. The test template database is
    truncated after migrating, so the migration's rows are inserted here."""
    monkeypatch.delenv('MCP_TEST_ALLOW_LOCAL_TARGETS', raising=False)
    invalidate_allowlist_cache()
    with patch('storage.proxy_allowlist_store.a_session_maker', async_session_maker):
        for host, path, description in _migration_seed():
            await ProxyAllowlistStore.create(
                {
                    'purpose': PURPOSE_MCP,
                    'scheme': 'https',
                    'host_pattern': host,
                    'port': 443,
                    'path_prefix': path,
                    'description': description,
                    'enabled': True,
                },
                created_by='migration',
            )
        yield
    invalidate_allowlist_cache()


@pytest.mark.parametrize(
    'url',
    [
        'https://mcp.atlassian.com/v1/sse',
        'https://mcp.atlassian.com/v2/mcp',
        'https://gitlab.com/api/v4/mcp',
        'https://mcp.linear.app/mcp',
        'https://api.githubcopilot.com/mcp/',
        'https://docs.mcp.cloudflare.com/mcp',
        'https://mcp.sentry.dev/mcp',
    ],
)
async def test_the_servers_of_the_integration_catalog_are_seeded(table, url):
    await ensure_proxy_url_allowed(url, PURPOSE_MCP)


@pytest.mark.parametrize(
    'url',
    [
        'https://gitlab.com/api/v4/user',
        'https://gitlab.com/explore',
        'https://huggingface.co/api/models',
        'https://api.githubcopilot.com/chat',
        'https://mcp.atlassian.com.evil.test/v1/mcp',
        'http://mcp.atlassian.com/v1/mcp',
        'http://169.254.169.254/latest/meta-data',
        'https://10.0.0.5/mcp',
        'https://localhost/mcp',
    ],
)
async def test_other_urls_are_refused(table, url):
    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed(url, PURPOSE_MCP)


async def test_an_invalid_url_is_reported_without_echoing_it(table):
    with pytest.raises(InvalidProxyUrlError) as exc_info:
        await ensure_proxy_url_allowed(
            'https://user:s3cret@mcp.atlassian.com/mcp', PURPOSE_MCP
        )

    assert 's3cret' not in str(exc_info.value)


async def test_an_entry_the_super_admin_adds_takes_effect_after_the_cache_expires(
    table,
):
    url = 'https://mcp.corp.example/mcp'
    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed(url, PURPOSE_MCP)

    await ProxyAllowlistStore.create(
        {
            'purpose': PURPOSE_MCP,
            'scheme': 'https',
            'host_pattern': 'mcp.corp.example',
            'port': 443,
            'path_prefix': '/mcp',
            'description': None,
            'enabled': True,
        },
        created_by='admin',
    )
    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed(url, PURPOSE_MCP)  # still cached

    invalidate_allowlist_cache()
    await ensure_proxy_url_allowed(url, PURPOSE_MCP)


async def test_the_cache_expires(table, monkeypatch):
    await ensure_proxy_url_allowed('https://mcp.linear.app/mcp', PURPOSE_MCP)
    [linear] = [
        entry
        for entry in await ProxyAllowlistStore.list_enabled()
        if entry.host_pattern == 'mcp.linear.app'
    ]
    await ProxyAllowlistStore.delete(linear.id)
    await ensure_proxy_url_allowed(
        'https://mcp.linear.app/mcp', PURPOSE_MCP
    )  # still cached

    real_monotonic = allowlist.time.monotonic()
    monkeypatch.setattr(
        allowlist.time,
        'monotonic',
        lambda: real_monotonic + allowlist.CACHE_TTL_SECONDS + 1,
    )

    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed('https://mcp.linear.app/mcp', PURPOSE_MCP)


async def test_a_disabled_entry_does_not_match(table):
    [linear] = [
        entry
        for entry in await ProxyAllowlistStore.list_enabled()
        if entry.host_pattern == 'mcp.linear.app'
    ]
    await ProxyAllowlistStore.update(linear.id, {'enabled': False}, updated_by='admin')
    invalidate_allowlist_cache()

    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed('https://mcp.linear.app/mcp', PURPOSE_MCP)


async def test_the_development_switch_skips_the_check(table, monkeypatch):
    monkeypatch.setenv('MCP_TEST_ALLOW_LOCAL_TARGETS', 'true')

    await ensure_proxy_url_allowed('http://localhost:3000/mcp', PURPOSE_MCP)


async def test_every_seeded_row_passes_the_validation_an_admin_edit_would(table):
    entries = await ProxyAllowlistStore.list_enabled()

    assert len(entries) > 15
    for entry in entries:
        assert normalize_host_pattern(entry.host_pattern) == entry.host_pattern
        assert normalize_path_prefix(entry.path_prefix) == entry.path_prefix
        assert (entry.scheme, entry.port) == ('https', 443)


async def test_a_host_approved_for_another_purpose_is_not_approved_for_mcp(table):
    url = 'https://proxy.corp.example/x'
    await ProxyAllowlistStore.create(
        {
            'purpose': 'other_feature',
            'scheme': 'https',
            'host_pattern': 'proxy.corp.example',
            'port': 443,
            'path_prefix': '/',
            'description': None,
            'enabled': True,
        },
        created_by='admin',
    )
    invalidate_allowlist_cache()

    await ensure_proxy_url_allowed(url, 'other_feature')
    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed(url, PURPOSE_MCP)


async def test_a_purpose_with_no_rows_allows_nothing(table):
    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed('https://mcp.linear.app/mcp', 'other_feature')


async def test_a_host_is_allowlisted_once_the_snapshot_is_loaded(table):
    assert not host_is_allowlisted('mcp.linear.app', 443, PURPOSE_MCP)  # no snapshot

    await ensure_proxy_url_allowed('https://mcp.linear.app/mcp', PURPOSE_MCP)

    assert host_is_allowlisted('mcp.linear.app', 443, PURPOSE_MCP)
    assert host_is_allowlisted('MCP.Linear.App.', 443, PURPOSE_MCP)
    assert host_is_allowlisted('docs.mcp.cloudflare.com', 443, PURPOSE_MCP)


async def test_only_the_host_and_port_of_a_row_are_allowlisted(table):
    await ensure_proxy_url_allowed('https://mcp.linear.app/mcp', PURPOSE_MCP)

    assert not host_is_allowlisted('mcp.linear.app', 8443, PURPOSE_MCP)
    assert not host_is_allowlisted('evil.mcp.linear.app', 443, PURPOSE_MCP)
    assert not host_is_allowlisted('mcp.linear.app.evil.test', 443, PURPOSE_MCP)
    assert not host_is_allowlisted('mcp.linear.app', 443, 'other_feature')
    assert not host_is_allowlisted('not a host', 443, PURPOSE_MCP)


async def test_a_host_is_not_allowlisted_after_its_row_is_disabled(table):
    await ensure_proxy_url_allowed('https://mcp.linear.app/mcp', PURPOSE_MCP)
    [entry] = [
        e
        for e in await ProxyAllowlistStore.list_enabled()
        if e.host_pattern == 'mcp.linear.app'
    ]
    await ProxyAllowlistStore.update(entry.id, {'enabled': False}, updated_by='admin')
    invalidate_allowlist_cache()

    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed('https://mcp.linear.app/mcp', PURPOSE_MCP)
    assert not host_is_allowlisted('mcp.linear.app', 443, PURPOSE_MCP)


def test_only_known_purposes_are_accepted():
    assert normalize_purpose(' MCP ') == PURPOSE_MCP
    with pytest.raises(InvalidProxyUrlError):
        normalize_purpose('everything')
