"""The OpenSandbox backend against a real OpenSandbox server.

Runs the proxy and the OpenSandbox server of the shipped Compose files, and
starts a real sandbox through them. OpenSandbox uses its ``docker`` runtime here,
so this covers the backend's calls, signed init and the proxy's routes, but not
microVMs, templates or snapshots.

Needs Docker with the Compose plugin:

    uv run pytest tests/integration/test_opensandbox_compose.py
"""

import os
import socket
import subprocess
import uuid
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from openhands.app_server.config import get_global_config
from openhands.app_server.sandbox.opensandbox_api import OpenSandboxApi
from openhands.app_server.sandbox.opensandbox_sandbox_service import (
    OpenSandboxSandboxService,
)
from openhands.app_server.sandbox.opensandbox_sandbox_spec_service import (
    OpenSandboxRuntime,
    OpenSandboxSandboxSpecInfo,
)
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    SandboxInfo,
    SandboxStatus,
)
from openhands.app_server.user.user_context import UserContext
from tests.unit.conftest import (  # noqa: F401
    async_engine,
    async_session_maker,
    postgres_server,
    postgres_template,
    test_database,
)

ROOT = Path(__file__).parents[2]
API_KEY = 'test-opensandbox-key'
IMAGE = (
    f'ghcr.io/openhands/agent-server:{version("openhands-agent-server")}-python-minimal'
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.fixture(scope='module')
def stack(tmp_path_factory):
    """The ports of the proxy and the OpenSandbox server."""
    proxy_port, server_port = _free_port(), _free_port()
    ports = tmp_path_factory.mktemp('compose') / 'ports.yml'
    ports.write_text(
        'services:\n'
        '  opensandbox-server:\n'
        f"    ports: ['127.0.0.1:{server_port}:8080']\n"
    )
    project = f'osb-test-{uuid.uuid4().hex[:8]}'
    compose = ['docker', 'compose', '--project-name', project]
    for file in ('docker-compose.yml', 'docker-compose.opensandbox.yml', ports):
        compose += ['--file', str(ROOT / file)]
    env = {**os.environ, 'APP_PORT': str(proxy_port), 'OPENSANDBOX_API_KEY': API_KEY}

    def run(*args: str) -> None:
        subprocess.run([*compose, *args], env=env, check=True)

    subprocess.run(['docker', 'pull', '--quiet', IMAGE], check=True)
    try:
        run('up', '--detach', '--wait', '--no-deps', 'opensandbox-server', 'proxy')
        yield SimpleNamespace(proxy_port=proxy_port, server_port=server_port)
    finally:
        run('down', '--volumes')


@pytest.fixture
async def service(stack, async_session_maker):  # noqa: F811
    user_context = AsyncMock(spec=UserContext)
    user_context.get_user_id.return_value = 'user-1'
    user_context.get_agent_profile_sandbox_spec_id.return_value = None
    jwt_injector = get_global_config().jwt
    assert jwt_injector
    async with async_session_maker() as db_session, httpx.AsyncClient() as client:
        yield OpenSandboxSandboxService(
            sandbox_spec_service=PresetSandboxSpecService(
                specs=[
                    OpenSandboxSandboxSpecInfo(
                        id=IMAGE, command=None, working_dir='/workspace/project'
                    )
                ]
            ),
            user_context=user_context,
            httpx_client=client,
            db_session=db_session,
            max_num_sandboxes=10,
            api=OpenSandboxApi(f'localhost:{stack.server_port}', 'http', API_KEY),
            sandbox_url_pattern=(
                f'http://localhost:{stack.proxy_port}'
                '/runtime/sandbox-{sandbox_id}/{port}'
            ),
            runtime=OpenSandboxRuntime.DOCKER,
            timeout_seconds=3600,
            ready_timeout_seconds=60,
            init_timeout_seconds=120,
            init_poll_interval=0.5,
            resume_timeout_seconds=60,
            jwt_service=jwt_injector.get_jwt_service(),
        )


async def _run(sandbox: SandboxInfo, command: str) -> str:
    assert sandbox.exposed_urls and sandbox.session_api_key
    url = next(u.url for u in sandbox.exposed_urls if u.name == AGENT_SERVER)
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(
            f'{url}/api/bash/execute_bash_command',
            json={'command': command},
            headers={'X-Session-API-Key': sandbox.session_api_key},
        )
    response.raise_for_status()
    result = response.json()
    assert result['exit_code'] == 0, result
    return (result['stdout'] or '').strip()


async def test_a_sandbox_through_its_whole_life(service):
    sandbox = await service.start_sandbox()
    try:
        assert sandbox.status == SandboxStatus.RUNNING
        await _run(
            sandbox,
            'echo kept > /tmp/file; '
            '(setsid sh -c "while :; do date +%s > /tmp/tick; sleep 1; done" '
            '>/dev/null 2>&1 &)',
        )
        assert await service.get_idle_time(sandbox) is not None

        assert await service.pause_sandbox(sandbox.id)
        paused = await service.get_sandbox(sandbox.id)
        assert paused and paused.status == SandboxStatus.PAUSED

        assert await service.resume_sandbox(sandbox.id)
        resumed = await service.get_sandbox(sandbox.id)
        assert resumed and resumed.status == SandboxStatus.RUNNING
        # The file and the background process are still there.
        assert await _run(resumed, 'cat /tmp/file') == 'kept'
        age = 'sleep 2; echo $(( $(date +%s) - $(cat /tmp/tick) ))'
        assert int(await _run(resumed, age)) <= 2
    finally:
        assert await service.delete_sandbox(sandbox.id)

    assert await service.get_sandbox(sandbox.id) is None
    assert await service._get_info(sandbox.id) is None
