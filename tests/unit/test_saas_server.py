import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


def test_static_member_routes_precede_member_detail(tmp_path):
    frontend_build = tmp_path / 'frontend' / 'build'
    frontend_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html></html>')
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.update(
        PYTHONPATH=f'{repo_root}:{env.get("PYTHONPATH", "")}',
        OPENHANDS_SUPPRESS_BANNER='1',
        POSTHOG_CLIENT_KEY='test-posthog-key',
        SERVE_FRONTEND='false',
        FRONTEND_DIRECTORY=str(frontend_build),
    )
    script = textwrap.dedent(
        """
        from starlette.routing import Match
        import saas_server

        prefix = '/api/organizations/11111111-1111-1111-1111-111111111111/members'
        cases = [
            ('GET', '/invite', 'list_pending_invitations'),
            ('POST', '/invite', 'create_invitation'),
            ('GET', '/22222222-2222-2222-2222-222222222222', 'get_org_member'),
        ]
        for method, suffix, expected in cases:
            scope = {
                'type': 'http', 'path': prefix + suffix, 'root_path': '',
                'method': method, 'scheme': 'http', 'headers': [],
                'query_string': b'', 'server': ('testserver', 80),
                'client': ('testclient', 50000),
            }
            route = next(
                route for route in saas_server.app.router.routes
                if route.matches(scope)[0] == Match.FULL
            )
            assert route.name == expected, (method, suffix, route.name)
        """
    )
    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_oauth_callback_route_precedes_spa_mount(tmp_path):
    frontend_build = tmp_path / 'frontend' / 'build'
    frontend_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html></html>')

    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env['FRONTEND_DIRECTORY'] = str(frontend_build)
    env['PYTHONPATH'] = f'{repo_root}:{env.get("PYTHONPATH", "")}'
    env['OPENHANDS_SUPPRESS_BANNER'] = '1'
    env['POSTHOG_CLIENT_KEY'] = 'test-posthog-key'
    env['SERVE_FRONTEND'] = 'true'

    script = textwrap.dedent(
        """
        from starlette.routing import Match

        import saas_server

        scope = {
            'type': 'http',
            'path': '/oauth/keycloak/callback',
            'root_path': '',
            'method': 'GET',
            'scheme': 'http',
            'server': ('testserver', 80),
            'client': ('testclient', 50000),
            'headers': [],
            'query_string': b'',
        }

        for route in saas_server.app.router.routes:
            match, _ = route.matches(scope)
            if match != Match.NONE:
                print(getattr(route, 'name', None))
                break
        else:
            raise SystemExit('no route matched')
        """
    )

    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    matched_route = result.stdout.strip().splitlines()[-1]

    assert matched_route == 'keycloak_callback'


def test_agent_canvas_mounts_before_root_spa(tmp_path):
    """`/canvas` is served from frontend/build/canvas, ahead of the `/` catch-all."""
    frontend_build = tmp_path / 'frontend' / 'build'
    canvas_build = frontend_build / 'canvas'
    canvas_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html>app</html>')
    (canvas_build / 'index.html').write_text('<html>canvas</html>')

    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env['FRONTEND_DIRECTORY'] = str(frontend_build)
    env['PYTHONPATH'] = f'{repo_root}:{env.get("PYTHONPATH", "")}'
    env['OPENHANDS_SUPPRESS_BANNER'] = '1'
    env['POSTHOG_CLIENT_KEY'] = 'test-posthog-key'
    env['SERVE_FRONTEND'] = 'true'

    script = textwrap.dedent(
        """
        from starlette.routing import Match

        import saas_server

        def matched_route(path):
            scope = {
                'type': 'http',
                'path': path,
                'root_path': '',
                'method': 'GET',
                'scheme': 'http',
                'server': ('testserver', 80),
                'client': ('testclient', 50000),
                'headers': [],
                'query_string': b'',
            }
            for route in saas_server.app.router.routes:
                match, _ = route.matches(scope)
                if match != Match.NONE:
                    return getattr(route, 'name', None)
            return None

        print(f'RESULT /canvas/={matched_route("/canvas/")}')
        print(f'RESULT /canvas/conversations={matched_route("/canvas/conversations")}')
        print(f'RESULT /={matched_route("/")}')
        """
    )

    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    matches = {
        line.removeprefix('RESULT ').split('=', 1)[0]: line.split('=', 1)[1]
        for line in result.stdout.splitlines()
        if line.startswith('RESULT ')
    }

    assert matches['/canvas/'] == 'canvas'
    assert matches['/canvas/conversations'] == 'canvas'
    assert matches['/'] == 'dist'


def test_saas_server_starts_when_canvas_bundle_absent(tmp_path):
    """No canvas bundle: app still imports, /canvas falls through to the '/' SPA.

    The ``os.path.isdir`` guard around the /canvas mount is load-bearing:
    ``StaticFiles`` validates its directory at construction time, so mounting a
    missing directory raises ``RuntimeError`` while ``saas_server`` is imported
    and the server never boots. This is the default state for anyone running the
    app without a canvas build, so the fail-soft behaviour must be pinned.
    """
    frontend_build = tmp_path / 'frontend' / 'build'
    frontend_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html>app</html>')
    # Deliberately do NOT create frontend/build/canvas.

    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env['FRONTEND_DIRECTORY'] = str(frontend_build)
    env['PYTHONPATH'] = f'{repo_root}:{env.get("PYTHONPATH", "")}'
    env['OPENHANDS_SUPPRESS_BANNER'] = '1'
    env['POSTHOG_CLIENT_KEY'] = 'test-posthog-key'
    env['SERVE_FRONTEND'] = 'true'

    script = textwrap.dedent(
        """
        from starlette.routing import Match

        import saas_server

        def matched_route(path):
            scope = {
                'type': 'http',
                'path': path,
                'root_path': '',
                'method': 'GET',
                'scheme': 'http',
                'server': ('testserver', 80),
                'client': ('testclient', 50000),
                'headers': [],
                'query_string': b'',
            }
            for route in saas_server.app.router.routes:
                match, _ = route.matches(scope)
                if match != Match.NONE:
                    return getattr(route, 'name', None)
            return None

        print(f'RESULT /canvas/={matched_route("/canvas/")}')
        print(f'RESULT /={matched_route("/")}')
        """
    )

    # check=True is the assertion: if the guard is dropped, importing
    # saas_server raises RuntimeError and this subprocess exits non-zero.
    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    matches = {
        line.removeprefix('RESULT ').split('=', 1)[0]: line.split('=', 1)[1]
        for line in result.stdout.splitlines()
        if line.startswith('RESULT ')
    }

    # With no canvas bundle, /canvas has no dedicated mount and falls through
    # to the '/' catch-all SPA.
    assert matches['/canvas/'] == 'dist'
    assert matches['/'] == 'dist'


@pytest.mark.parametrize(
    ('flag_value', 'organizations_route', 'users_route'),
    [
        ('true', 'list_admin_organizations', 'list_admin_users'),
        ('false', 'dist', 'dist'),
    ],
)
def test_admin_directory_routes_follow_super_admin_flag(
    tmp_path, flag_value, organizations_route, users_route
):
    """The /api/admin directory is served only while ENABLE_SUPER_ADMIN is on.

    With the flag off the paths fall through to the '/' SPA mount. The
    super-admins API and the instance-wide user list are not part of the
    directory and stay mounted.
    """
    frontend_build = tmp_path / 'frontend' / 'build'
    frontend_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html>app</html>')

    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env['FRONTEND_DIRECTORY'] = str(frontend_build)
    env['PYTHONPATH'] = f'{repo_root}:{env.get("PYTHONPATH", "")}'
    env['OPENHANDS_SUPPRESS_BANNER'] = '1'
    env['POSTHOG_CLIENT_KEY'] = 'test-posthog-key'
    env['SERVE_FRONTEND'] = 'false'
    env['ENABLE_SUPER_ADMIN'] = flag_value

    script = textwrap.dedent(
        """
        from starlette.routing import Match

        import saas_server

        def matched_route(path):
            scope = {
                'type': 'http',
                'path': path,
                'root_path': '',
                'method': 'GET',
                'scheme': 'http',
                'server': ('testserver', 80),
                'client': ('testclient', 50000),
                'headers': [],
                'query_string': b'',
            }
            for route in saas_server.app.router.routes:
                match, _ = route.matches(scope)
                if match == Match.FULL:
                    return getattr(route, 'name', None)
            return None

        for path in (
            '/api/admin/organizations',
            '/api/admin/directory/users',
            '/api/admin/users',
            '/api/admin/super-admins',
        ):
            print(f'RESULT {path}={matched_route(path)}')
        """
    )

    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    matches = {
        line.removeprefix('RESULT ').split('=', 1)[0]: line.split('=', 1)[1]
        for line in result.stdout.splitlines()
        if line.startswith('RESULT ')
    }

    assert matches['/api/admin/organizations'] == organizations_route
    assert matches['/api/admin/directory/users'] == users_route
    assert matches['/api/admin/super-admins'] == 'list_super_admins'
    # The instance-wide user list (``super_admins.admin_users_router``) is not
    # part of the directory and stays mounted either way.
    assert matches['/api/admin/users'] == 'list_all_users'


@pytest.mark.parametrize(
    ('oauth_v2_flag', 'expect_mounted'),
    [('true', True), ('1', True), ('false', False)],
)
def test_git_provider_webhook_routes_follow_oauth_v2_flag(
    tmp_path, oauth_v2_flag, expect_mounted
):
    """OAuth v2 git providers come from Auth Providers, not provider env vars.

    The settings page renders their webhook managers from that list, so the
    routes behind them must be served even when no provider env var is set.
    Unmounted, the paths fall through to the '/' SPA mount and return HTML.
    """
    frontend_build = tmp_path / 'frontend' / 'build'
    frontend_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html>app</html>')

    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    for name in (
        'AZURE_DEVOPS_CLIENT_ID',
        'GITLAB_APP_CLIENT_ID',
        'BITBUCKET_DATA_CENTER_HOST',
        'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_OAUTH_V2_LOGIN',
    ):
        env.pop(name, None)
    env['FRONTEND_DIRECTORY'] = str(frontend_build)
    env['PYTHONPATH'] = f'{repo_root}:{env.get("PYTHONPATH", "")}'
    env['OPENHANDS_SUPPRESS_BANNER'] = '1'
    env['POSTHOG_CLIENT_KEY'] = 'test-posthog-key'
    env['SERVE_FRONTEND'] = 'false'
    env['ENABLE_OAUTH_V2_LOGIN'] = oauth_v2_flag

    script = textwrap.dedent(
        """
        from starlette.routing import Match

        import saas_server

        def matched_route(path):
            scope = {
                'type': 'http',
                'path': path,
                'root_path': '',
                'method': 'GET',
                'scheme': 'http',
                'server': ('testserver', 80),
                'client': ('testclient', 50000),
                'headers': [],
                'query_string': b'',
            }
            for route in saas_server.app.router.routes:
                match, _ = route.matches(scope)
                if match == Match.FULL:
                    return getattr(route, 'name', None)
            return None

        for path in (
            '/integration/azure-devops/organizations',
            '/integration/azure-devops/resources',
            '/integration/gitlab/resources',
            '/integration/bitbucket-dc/resources',
        ):
            print(f'RESULT {path}={matched_route(path)}')
        """
    )

    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    matches = {
        line.removeprefix('RESULT ').split('=', 1)[0]: line.split('=', 1)[1]
        for line in result.stdout.splitlines()
        if line.startswith('RESULT ')
    }

    expected = {
        '/integration/azure-devops/organizations': 'get_azure_devops_organizations',
        '/integration/azure-devops/resources': 'get_azure_devops_resources',
        '/integration/gitlab/resources': 'get_gitlab_resources',
        '/integration/bitbucket-dc/resources': 'get_bitbucket_dc_resources',
    }
    if not expect_mounted:
        expected = dict.fromkeys(expected, 'dist')
    assert matches == expected


def test_the_web_listener_never_serves_the_gitlab_relay(tmp_path):
    """OHE-4328: the relay is served only by ``server.gitlab_relay.asgi:app``."""
    frontend_build = tmp_path / 'frontend' / 'build'
    frontend_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html></html>')
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.update(
        PYTHONPATH=f'{repo_root}:{env.get("PYTHONPATH", "")}',
        OPENHANDS_SUPPRESS_BANNER='1',
        POSTHOG_CLIENT_KEY='test-posthog-key',
        SERVE_FRONTEND='false',
        FRONTEND_DIRECTORY=str(frontend_build),
        GITLAB_RELAY_ENABLED='true',
        GITLAB_RELAY_DIRECT_LISTENER='true',
    )
    script = textwrap.dedent(
        """
        from fastapi.routing import APIRoute
        import saas_server

        relay = [
            route.path for route in saas_server.app.router.routes
            if isinstance(route, APIRoute)
            and (
                route.path.startswith('/api/git-relay')
                or route.endpoint.__module__ == 'server.routes.gitlab_relay'
            )
        ]
        assert relay == [], relay
        """
    )
    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_log_line_of_a_rejected_request_carries_a_request_id(tmp_path):
    """OHE-4402: a request has its ID before the sign-in middleware logs."""
    # Arrange
    frontend_build = tmp_path / 'frontend' / 'build'
    frontend_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html></html>')
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.update(
        PYTHONPATH=f'{repo_root}:{env.get("PYTHONPATH", "")}',
        OPENHANDS_SUPPRESS_BANNER='1',
        POSTHOG_CLIENT_KEY='test-posthog-key',
        SERVE_FRONTEND='false',
        FRONTEND_DIRECTORY=str(frontend_build),
        LOG_JSON='1',
        LOG_JSON_FOR_CONSOLE='0',
    )
    script = textwrap.dedent(
        """
        from fastapi.testclient import TestClient
        import saas_server

        # No credentials: the sign-in middleware logs why it rejects the call.
        response = TestClient(saas_server.app).get('/api/organizations')
        assert response.status_code == 401, response.status_code
        """
    )

    # Act
    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )

    # Assert
    assert result.returncode == 0, result.stdout + result.stderr
    (rejection,) = [
        line for line in result.stdout.splitlines() if '"NoCredentialsError"' in line
    ]
    assert json.loads(rejection)['request_id']


def test_the_real_app_refuses_a_sandbox_write_that_carries_a_session_cookie(tmp_path):
    """The guard is in `saas_server`'s chain, inside the request-ID middleware.

    A sandbox subdomain is same-site with the app, so the browser attaches the
    session cookie; the write must be refused before the route runs. The app's
    own origin still logs out, so the guard is not simply refusing everything.
    """
    frontend_build = tmp_path / 'frontend' / 'build'
    frontend_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html></html>')
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.update(
        PYTHONPATH=f'{repo_root}:{env.get("PYTHONPATH", "")}',
        OPENHANDS_SUPPRESS_BANNER='1',
        POSTHOG_CLIENT_KEY='test-posthog-key',
        SERVE_FRONTEND='false',
        FRONTEND_DIRECTORY=str(frontend_build),
        LOG_JSON='1',
        LOG_JSON_FOR_CONSOLE='0',
        WEB_HOST='staging.all-hands.dev',
    )
    script = textwrap.dedent(
        """
        from fastapi.testclient import TestClient
        import saas_server

        client = TestClient(saas_server.app, base_url='https://staging.all-hands.dev')
        sandbox = client.post(
            '/api/logout',
            headers={
                'Cookie': 'openhands_auth=not-a-jwt',
                'Origin': 'https://work-1-abc.staging-runtime.all-hands.dev',
                'Sec-Fetch-Site': 'same-site',
            },
        )
        print(f'RESULT sandbox={sandbox.status_code}')
        print(f'RESULT set_cookie={"set-cookie" in sandbox.headers}')
        same_origin = client.post(
            '/api/logout',
            headers={
                'Cookie': 'openhands_auth=not-a-jwt',
                'Origin': 'https://staging.all-hands.dev',
                'Sec-Fetch-Site': 'same-origin',
            },
        )
        print(f'RESULT same_origin={same_origin.status_code}')
        """
    )

    result = subprocess.run(
        [sys.executable, '-c', script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert 'RESULT sandbox=403' in lines
    assert 'RESULT set_cookie=False' in lines
    assert 'RESULT same_origin=200' in lines
    (rejection,) = [line for line in lines if '"cross_origin_write_rejected"' in line]
    logged = json.loads(rejection)
    assert logged['request_id']
    assert logged['reason'] == 'same_site_request'
    assert logged['origin'] == 'https://work-1-abc.staging-runtime.all-hands.dev'
    assert logged['host'] == 'staging.all-hands.dev'
    assert 'not-a-jwt' not in rejection


def test_a_typo_in_the_cross_origin_write_guard_mode_stops_the_server(tmp_path):
    """The mode is read while ``saas_server`` imports, not on the first request.

    Starlette builds its middleware lazily, so a ``ValueError`` raised from the
    middleware constructor would surface as a 500 on the first request with the
    process still running -- and a failed startup is what an operator needs.
    """
    frontend_build = tmp_path / 'frontend' / 'build'
    frontend_build.mkdir(parents=True)
    (frontend_build / 'index.html').write_text('<html></html>')
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.update(
        PYTHONPATH=f'{repo_root}:{env.get("PYTHONPATH", "")}',
        OPENHANDS_SUPPRESS_BANNER='1',
        POSTHOG_CLIENT_KEY='test-posthog-key',
        SERVE_FRONTEND='false',
        FRONTEND_DIRECTORY=str(frontend_build),
        CROSS_ORIGIN_WRITE_GUARD='enforced',
    )

    result = subprocess.run(
        [sys.executable, '-c', 'import saas_server'],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )

    assert result.returncode != 0, result.stdout
    assert 'CROSS_ORIGIN_WRITE_GUARD' in result.stdout + result.stderr
