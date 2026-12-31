"""API key access levels (OHE-4326).

A key with an access level may call only the routes listed for that level.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from starlette.routing import Mount

from server.auth.access_levels import (
    ACCESS_LEVELS,
    ROUTE_SCOPES,
    enforce_access_level,
    narrow_permissions,
)

READ_ONLY = {
    'identity:read',
    'org:read',
    'conversations:read',
    'sandboxes:read',
    'settings:read',
    'secrets:read',
    'automation:worklogs:read',
}
RUN_AGENTS = {
    'conversations:start',
    'conversations:write',
    'conversations:inject',
    'conversations:delete',
    'sandboxes:write',
    'sandboxes:delete',
    'git:read',
}
ORG_AUDITOR = READ_ONLY | {'org:conversations:read', 'billing:read'}

# Widening a level is a security change: it must show up here as a reviewed diff.
EXPECTED_LEVEL_SCOPES = {
    'read_only': READ_ONLY,
    'agent_runner': READ_ONLY | RUN_AGENTS | {'sandboxes:connect', 'mcp:invoke'},
    'automation_builder': READ_ONLY | RUN_AGENTS | {'automation:automations:write:own'},
    'org_auditor': ORG_AUDITOR,
    'org_admin': ORG_AUDITOR
    | {
        'org:settings:write',
        'org:llm:write',
        'org:members:write',
        'org:secrets:write',
        'org:mcp_servers:write',
        'org:integrations:write',
        'org:service_accounts:write',
        'org:budgets:write',
        'org:conversations:write',
        'mcp:invoke',
        'automation:automations:write:org',
        'org:llm_gateway:admin',
    },
    'provisioner': {
        'identity:read',
        'instance:read',
        'instance:orgs:write',
        'instance:users:provision',
        'org:members:write',
    },
}


def _request(method: str, path: str) -> Request:
    request = MagicMock(spec=Request)
    request.method = method
    request.scope = {
        'route': APIRoute(path, endpoint=lambda: None, methods=[method]),
    }
    return request


def test_each_level_holds_exactly_its_scopes():
    # Act
    actual = {name: set(level.scopes) for name, level in ACCESS_LEVELS.items()}

    # Assert
    assert actual == EXPECTED_LEVEL_SCOPES


def test_key_reaches_a_route_its_level_allows():
    # Arrange
    request = _request('GET', '/api/v1/app-conversations/search')

    # Act / Assert: no exception
    enforce_access_level(request, 'read_only', key_id=1)


def test_key_is_denied_a_route_outside_its_level():
    # Arrange
    request = _request('POST', '/api/v1/app-conversations')

    # Act
    with pytest.raises(HTTPException) as exc_info:
        enforce_access_level(request, 'read_only', key_id=1)

    # Assert
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == (
        "Access level 'read_only' does not allow conversations:start"
    )


@pytest.mark.parametrize(
    'level, method, route',
    [
        pytest.param(
            'custom:1234',
            'GET',
            APIRoute('/api/v1/users/me', endpoint=lambda: None, methods=['GET']),
            id='unknown level',
        ),
        pytest.param(
            'agent_runner',
            'POST',
            APIRoute('/api/keys', endpoint=lambda: None, methods=['POST']),
            id='route in no level',
        ),
        pytest.param(
            'agent_runner',
            'POST',
            Mount('/mcp', app=MagicMock()),
            id='mounted app',
        ),
        pytest.param('agent_runner', 'GET', None, id='no matched route'),
    ],
)
def test_key_is_denied_when_the_request_cannot_be_classified(level, method, route):
    # Arrange
    request = MagicMock(spec=Request)
    request.method = method
    request.scope = {'route': route}

    # Act
    with pytest.raises(HTTPException) as exc_info:
        enforce_access_level(request, level, key_id=1)

    # Assert
    assert exc_info.value.status_code == 403


@pytest.mark.parametrize(
    'level, expected',
    [
        pytest.param('read_only', ['view_org_settings'], id='read level'),
        pytest.param(
            'automation_builder',
            ['view_org_settings', 'view_automations'],
            id='own automations',
        ),
        pytest.param(
            'org_admin',
            ['view_org_settings', 'view_automations', 'manage_automations'],
            id='org automations',
        ),
    ],
)
def test_automation_permissions_follow_the_level(level, expected):
    # Arrange
    role_permissions = ['view_org_settings', 'view_automations', 'manage_automations']

    # Act
    result = narrow_permissions(level, role_permissions)

    # Assert
    assert result == expected


def test_routes_that_hand_out_credentials_are_in_no_level():
    # Arrange
    credential_routes = {
        ('POST', '/api/keys'),
        ('DELETE', '/api/keys/{key_id}'),
        ('GET', '/api/keys/llm/byor'),
        ('POST', '/api/keys/llm/byor/refresh'),
        ('POST', '/oauth/device/verify-authenticated'),
        ('POST', '/api/accept_tos'),
        ('POST', '/api/email'),
        ('GET', '/api/email/verified'),
    }

    # Act
    granted = credential_routes & set(ROUTE_SCOPES)

    # Assert
    assert not granted


def test_read_only_key_cannot_reach_reads_kept_out_of_the_read_levels():
    # Arrange: reads that are deliberately not part of the read levels. Review
    # what a route returns before moving it into one.
    withheld_reads = [
        ('GET', '/api/organizations/{org_id}/me'),
        ('GET', '/api/v1/app-conversations/start-tasks'),
        ('GET', '/api/v1/app-conversations/start-tasks/search'),
        ('GET', '/api/v1/sandbox-specs'),
        ('GET', '/api/v1/sandbox-specs/search'),
        ('GET', '/api/organizations/{org_id}/sandbox-access'),
        ('GET', '/api/admin/warm-runtimes'),
        ('GET', '/api/organizations/{org_id}/members/invite'),
    ]
    read_only = ACCESS_LEVELS['read_only'].scopes

    # Act
    reachable = [
        route for route in withheld_reads if ROUTE_SCOPES.get(route) in read_only
    ]

    # Assert
    assert not reachable


def test_routes_that_read_the_sandbox_filesystem_need_sandbox_access():
    # Arrange
    conversation = '/api/v1/app-conversations/{conversation_id}'
    filesystem_routes = [
        ('GET', f'{conversation}/file'),
        ('GET', f'{conversation}/files'),
        ('GET', f'{conversation}/git/changes'),
        ('GET', f'{conversation}/git/diff'),
        ('GET', f'{conversation}/plan'),
    ]

    # Act
    scopes = {ROUTE_SCOPES[route] for route in filesystem_routes}

    # Assert
    assert scopes == {'sandboxes:connect'}


# Prints one JSON row per (method, path) of the real SaaS app with every
# optional router enabled: whether the response model carries a sandbox's
# session key or its exposed URLs, and whether the route filters them for the
# caller. It runs in a subprocess because importing ``saas_server`` sets
# process-wide environment and mounts the whole app.
_SCAN_SCRIPT = textwrap.dedent(
    """
    import json
    from fastapi.routing import APIRoute
    from pydantic import TypeAdapter
    from openhands.app_server.user_auth import allows_sandbox_credentials
    import saas_server

    CREDENTIAL_FIELDS = {'session_api_key', 'exposed_urls'}

    def calls(dependant):
        for dep in dependant.dependencies:
            yield dep.call
            yield from calls(dep)

    def property_names(schema):
        if isinstance(schema, dict):
            yield from schema.get('properties', {})
            for value in schema.values():
                yield from property_names(value)
        elif isinstance(schema, list):
            for value in schema:
                yield from property_names(value)

    def returns_sandbox_credentials(route):
        if route.response_model is None:
            return False
        schema = TypeAdapter(route.response_model).json_schema(mode='serialization')
        return bool(CREDENTIAL_FIELDS & set(property_names(schema)))

    rows = [
        {
            'method': method,
            'path': route.path,
            'returns_sandbox_credentials': returns_sandbox_credentials(route),
            'filters_sandbox_credentials': allows_sandbox_credentials
            in set(calls(route.dependant)),
        }
        for route in saas_server.app.router.routes
        if isinstance(route, APIRoute)
        for method in sorted(route.methods or ())
    ]
    print('ROWS=' + json.dumps(rows))
    """
)


@pytest.fixture(scope='module')
def app_routes(tmp_path_factory) -> list[dict]:
    tmp_path: Path = tmp_path_factory.mktemp('saas_app')
    frontend_build = tmp_path / 'frontend'
    frontend_build.mkdir()
    (frontend_build / 'index.html').write_text('<html></html>')
    repo_root = Path(__file__).resolve().parents[4]
    env = os.environ.copy()
    env.update(
        PYTHONPATH=f'{repo_root}:{env.get("PYTHONPATH", "")}',
        OPENHANDS_SUPPRESS_BANNER='1',
        POSTHOG_CLIENT_KEY='test-posthog-key',
        FRONTEND_DIRECTORY=str(frontend_build),
        GITHUB_APP_CLIENT_ID='x',
        GITHUB_APP_PRIVATE_KEY='x',
        GITLAB_APP_CLIENT_ID='x',
        BITBUCKET_APP_CLIENT_ID='x',
        AZURE_DEVOPS_CLIENT_ID='x',
        ENABLE_JIRA='true',
        ENABLE_JIRA_DC='true',
        BITBUCKET_DATA_CENTER_HOST='bitbucket.example.com',
        ENABLE_SUPER_ADMIN='true',
        USER_PROVISIONING_ENABLED='true',
        CUSTOMER_GATEWAY_ENABLED='true',
        CUSTOMER_GATEWAY_RELAY_URL='https://app.example.com/api/customer-gateway/v1',
        CUSTOMER_GATEWAY_TOKEN_URL='https://app.example.com/api/customer-gateway/token',
    )
    result = subprocess.run(
        [sys.executable, '-c', _SCAN_SCRIPT],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    line = next(ln for ln in result.stdout.splitlines() if ln.startswith('ROWS='))
    return json.loads(line.removeprefix('ROWS='))


def test_every_allowlisted_route_is_a_registered_route(app_routes):
    # Arrange
    registered = {(row['method'], row['path']) for row in app_routes}

    # Act
    stale = set(ROUTE_SCOPES) - registered

    # Assert
    assert len(registered) > 300  # the scan found the real app
    assert not stale, (
        'ROUTE_SCOPES lists routes the app does not register; a key with an '
        f'access level can never reach them: {sorted(stale)}'
    )


def test_reachable_routes_that_return_sandbox_credentials_filter_them(app_routes):
    # Arrange: routes a key with a level can reach whose response model
    # carries a sandbox's session key or its exposed URLs
    returning = [
        row
        for row in app_routes
        if (row['method'], row['path']) in ROUTE_SCOPES
        and row['returns_sandbox_credentials']
    ]

    # Act
    unfiltered = sorted(
        (row['method'], row['path'])
        for row in returning
        if not row['filters_sandbox_credentials']
    )

    # Assert
    assert returning  # the scan recognises the sandbox and conversation routes
    assert not unfiltered, (
        'These routes return a sandbox session key to a key whose access level '
        'has no sandbox access. Depend on allows_sandbox_credentials and '
        f'withhold it, as the sandbox router does: {unfiltered}'
    )


def test_org_admins_have_no_sandbox_spec_crud_routes(app_routes):
    # OHE-4441: only Super Admins create, edit or delete sandbox specs. The
    # org-owned spec CRUD of OHE-4265 is gone whatever the instance flag says;
    # Org Admins only read and save which granted specs their org allows.
    registered = {(row['method'], row['path']) for row in app_routes}

    org_spec_routes = {
        route
        for route in registered
        if route[1].startswith('/api/organizations/{org_id}/sandbox-')
        or route[1].startswith('/api/admin/org-sandbox-spec-limits')
    }

    assert org_spec_routes == {
        ('GET', '/api/organizations/{org_id}/sandbox-access'),
        ('PUT', '/api/organizations/{org_id}/sandbox-access'),
    }
