"""Tests for DockerSandboxService.

This module tests the Docker sandbox service implementation, focusing on:
- the sandbox table as the store for ownership and spec identity
- user scoping, including cross user isolation and the admin (no user id) case
- container lifecycle management (start, pause, resume, delete)
- search and retrieval with pagination off the table
- health checking and URL generation
- error handling for Docker API failures
"""

import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
import pytest
from docker.errors import APIError, DockerException, NotFound
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.errors import (
    AuthError,
    SandboxDeleteRetryError,
    SandboxError,
)
from openhands.app_server.sandbox import docker_sandbox_spec_service
from openhands.app_server.sandbox.docker_sandbox_service import (
    CREATED_BY_USER_ID_LABEL,
    MANAGED_LABEL,
    SANDBOX_SPEC_ID_LABEL,
    DockerSandboxService,
    ExposedPort,
    VolumeMount,
)
from openhands.app_server.sandbox.docker_sandbox_spec_service import (
    _connect_to_docker,
    get_docker_client,
)
from openhands.app_server.sandbox.lifecycle.settings import SandboxLifecycleSettings
from openhands.app_server.sandbox.managed_sandbox_service import ProviderOutcome
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    VSCODE,
    SandboxPage,
    SandboxStartedBy,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_service import (
    LLM_API_KEY_REFRESH_BASE_URLS_VARIABLE,
    LLM_API_KEY_REFRESH_HEADERS_VALUE,
    LLM_API_KEY_REFRESH_HEADERS_VARIABLE,
    LLM_API_KEY_REFRESH_URL_VARIABLE,
    WEBHOOK_CALLBACK_VARIABLE,
)
from openhands.app_server.sandbox.sandbox_spec_models import (
    AgentProfileSandboxSpec,
    SandboxSpecInfo,
)
from openhands.app_server.sandbox.sandbox_store import (
    DOCKER_BACKEND,
    LifecycleState,
    StoredSandbox,
    hash_session_api_key,
)
from openhands.app_server.settings.settings_models import (
    SandboxGroupingStrategy,
    Settings,
)
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.specifiy_user_context import ADMIN
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.user.user_models import LOCAL_USER_ID
from openhands.app_server.user_auth.default_user_auth import DefaultUserAuth
from storage.org_observability import (
    OtlpObservabilityBackend,
    dump_org_observability,
)

OWNER_ID = 'user123'
CREATED_AT = datetime(2024, 1, 15, 10, 30, tzinfo=timezone.utc)


def _labels(
    sandbox_spec_id: str = 'spec456', created_by_user_id: str = OWNER_ID
) -> dict[str, str]:
    """Container labels as start_sandbox writes them."""
    return {
        MANAGED_LABEL: 'true',
        SANDBOX_SPEC_ID_LABEL: sandbox_spec_id,
        CREATED_BY_USER_ID_LABEL: created_by_user_id,
    }


def _stored(
    sandbox_id: str,
    created_by_user_id: str = OWNER_ID,
    sandbox_spec_id: str = 'spec456',
    session_api_key: str | None = None,
    created_at: datetime | None = None,
    lifecycle_state: str | None = None,
) -> StoredSandbox:
    """The sandbox table row start_sandbox writes for a container."""
    row = StoredSandbox(
        id=sandbox_id,
        backend=DOCKER_BACKEND,
        created_by_user_id=created_by_user_id,
        sandbox_spec_id=sandbox_spec_id,
        session_api_key_hash=(
            hash_session_api_key(session_api_key) if session_api_key else None
        ),
        created_at=created_at or CREATED_AT,
    )
    if lifecycle_state is not None:
        row.lifecycle_state = lifecycle_state
    return row


async def _row_exists(db_session, sandbox_id: str) -> bool:
    """Whether the sandbox's row is still in the database."""
    await db_session.flush()
    result = await db_session.execute(
        select(StoredSandbox.id).where(StoredSandbox.id == sandbox_id)
    )
    return result.scalar_one_or_none() is not None


def _user_context(user_id: str | None = OWNER_ID) -> AsyncMock:
    """Mock UserContext resolving to the given user."""
    context = AsyncMock(spec=UserContext)
    context.get_user_id.return_value = user_id
    context.get_agent_profile_sandbox_spec_id.return_value = None
    return context


@pytest.fixture
def mock_user_context():
    """UserContext for OWNER_ID."""
    return _user_context()


@pytest.fixture
async def db_session(async_session_maker):
    """A session on this test's own postgres database."""
    async with async_session_maker() as session:
        yield session


@pytest.fixture
def store(db_session):
    """Add the rows standing for the containers a test sets up."""

    async def _store(*sandboxes: StoredSandbox) -> None:
        for sandbox in sandboxes:
            db_session.add(sandbox)
        await db_session.flush()

    return _store


@pytest.fixture
def mock_docker_client():
    """Mock Docker client for testing."""
    mock_client = MagicMock()
    mock_client.containers.list.return_value = []
    return mock_client


@pytest.fixture
def mock_sandbox_spec_service():
    """Mock SandboxSpecService for testing."""
    mock_service = AsyncMock()
    mock_spec = MagicMock()
    mock_spec.id = 'test-image:latest'
    mock_spec.initial_env = {'TEST_VAR': 'test_value'}
    mock_spec.working_dir = '/workspace'
    mock_service.get_default_sandbox_spec.return_value = mock_spec
    mock_service.get_sandbox_spec.return_value = mock_spec
    return mock_service


@pytest.fixture
def mock_httpx_client():
    """Mock httpx AsyncClient for testing."""
    client = AsyncMock(spec=httpx.AsyncClient)
    # Configure the mock response
    mock_response = AsyncMock()
    mock_response.raise_for_status = MagicMock()
    client.get.return_value = mock_response
    return client


@pytest.fixture
def service(
    mock_sandbox_spec_service,
    mock_httpx_client,
    mock_docker_client,
    mock_user_context,
    db_session,
):
    """Create DockerSandboxService instance for testing."""
    return DockerSandboxService(
        sandbox_spec_service=mock_sandbox_spec_service,
        user_context=mock_user_context,
        db_session=db_session,
        container_name_prefix='oh-test-',
        host_port=3000,
        container_url_pattern='http://localhost:{port}',
        mounts=[
            VolumeMount(host_path='/tmp/test', container_path='/workspace', mode='rw')
        ],
        exposed_ports=[
            ExposedPort(
                name=AGENT_SERVER, description='Agent server', container_port=8000
            ),
            ExposedPort(name=VSCODE, description='VSCode server', container_port=8001),
        ],
        health_check_path='/health',
        httpx_client=mock_httpx_client,
        max_num_sandboxes=3,
        docker_client=mock_docker_client,
    )


@pytest.fixture
def service_on_mocked_session(
    mock_sandbox_spec_service,
    mock_httpx_client,
    mock_docker_client,
    mock_user_context,
):
    """``service`` on a mocked AsyncSession instead of a test database, for a
    test that only needs the start path to add and flush its row."""
    db_session = MagicMock(spec=AsyncSession)
    db_session.scalar.return_value = None  # No instance operational override.
    db_session.flush = AsyncMock()
    return DockerSandboxService(
        sandbox_spec_service=mock_sandbox_spec_service,
        user_context=mock_user_context,
        db_session=db_session,
        container_name_prefix='oh-test-',
        host_port=3000,
        container_url_pattern='http://localhost:{port}',
        mounts=[
            VolumeMount(host_path='/tmp/test', container_path='/workspace', mode='rw')
        ],
        exposed_ports=[
            ExposedPort(
                name=AGENT_SERVER, description='Agent server', container_port=8000
            ),
            ExposedPort(name=VSCODE, description='VSCode server', container_port=8001),
        ],
        health_check_path='/health',
        httpx_client=mock_httpx_client,
        max_num_sandboxes=3,
        docker_client=mock_docker_client,
    )


@pytest.fixture
def mock_running_container():
    """Create a mock running Docker container."""
    container = MagicMock()
    container.name = 'oh-test-abc123'
    container.status = 'running'
    container.labels = _labels('spec456')
    container.attrs = {
        'Created': '2024-01-15T10:30:00.000000000Z',
        'Config': {
            'Env': ['OH_SESSION_API_KEYS_0=session_key_123', 'OTHER_VAR=other_value'],
            'WorkingDir': '/workspace',
        },
        'NetworkSettings': {
            'Ports': {
                '8000/tcp': [{'HostPort': '12345'}],
                '8001/tcp': [{'HostPort': '12346'}],
            }
        },
    }
    return container


@pytest.fixture
def mock_paused_container():
    """Create a mock paused Docker container."""
    container = MagicMock()
    container.name = 'oh-test-def456'
    container.status = 'paused'
    container.labels = _labels('spec456')
    container.attrs = {
        'Created': '2024-01-15T10:30:00.000000000Z',
        'Config': {'Env': []},
        'NetworkSettings': {'Ports': {}},
    }
    return container


@pytest.fixture
def mock_exited_container():
    """Create a mock exited Docker container."""
    container = MagicMock()
    container.name = 'oh-test-ghi789'
    container.status = 'exited'
    container.labels = _labels('spec456', OWNER_ID)
    container.attrs = {
        'Created': '2024-01-15T10:30:00.000000000Z',
        'Config': {'Env': []},
        'NetworkSettings': {'Ports': {}},
    }
    return container


class TestDockerSandboxService:
    """Test cases for DockerSandboxService."""

    async def test_search_sandboxes_success(
        self, service, store, mock_running_container, mock_paused_container
    ):
        """Test successful search for sandboxes."""
        # Setup
        await store(
            _stored('oh-test-abc123', session_api_key='session_key_123'),
            _stored('oh-test-def456'),
        )
        service.docker_client.containers.list.return_value = [
            mock_running_container,
            mock_paused_container,
        ]
        service.httpx_client.get.return_value.raise_for_status.return_value = None

        # Execute
        result = await service.search_sandboxes()

        # Verify
        assert isinstance(result, SandboxPage)
        assert len(result.items) == 2
        assert result.next_page_id is None

        # Verify running container
        running_sandbox = next(
            s for s in result.items if s.status == SandboxStatus.RUNNING
        )
        assert running_sandbox.id == 'oh-test-abc123'
        assert running_sandbox.created_by_user_id == OWNER_ID
        assert running_sandbox.sandbox_spec_id == 'spec456'
        assert running_sandbox.session_api_key == 'session_key_123'
        assert len(running_sandbox.exposed_urls) == 2

        # Verify paused container
        paused_sandbox = next(
            s for s in result.items if s.status == SandboxStatus.PAUSED
        )
        assert paused_sandbox.id == 'oh-test-def456'
        assert paused_sandbox.session_api_key is None
        assert paused_sandbox.exposed_urls is None

    async def test_search_sandboxes_pagination(self, service, store):
        """Test pagination functionality."""
        # Setup - create multiple containers
        await store(
            *[
                _stored(
                    f'oh-test-container{i}',
                    session_api_key=f'session_key_{i}',
                    created_at=CREATED_AT + timedelta(days=i),
                )
                for i in range(5)
            ]
        )
        containers = []
        for i in range(5):
            container = MagicMock()
            container.name = f'oh-test-container{i}'
            container.status = 'running'
            container.labels = _labels('spec456')
            container.attrs = {
                'Created': f'2024-01-{15 + i:02d}T10:30:00.000000000Z',
                'Config': {
                    'Env': [
                        f'OH_SESSION_API_KEYS_0=session_key_{i}',
                        f'OTHER_VAR=value_{i}',
                    ]
                },
                'NetworkSettings': {'Ports': {}},
            }
            containers.append(container)

        service.docker_client.containers.list.return_value = containers
        service.httpx_client.get.return_value.raise_for_status.return_value = None

        # Execute - first page
        result = await service.search_sandboxes(limit=3)

        # Verify first page
        assert len(result.items) == 3
        assert result.next_page_id == '3'

        # Execute - second page
        result = await service.search_sandboxes(page_id='3', limit=3)

        # Verify second page
        assert len(result.items) == 2
        assert result.next_page_id is None

    async def test_search_sandboxes_invalid_page_id(
        self, service, store, mock_running_container
    ):
        """Test handling of invalid page ID."""
        # Setup
        await store(_stored('oh-test-abc123'))
        service.docker_client.containers.list.return_value = [mock_running_container]
        service.httpx_client.get.return_value.raise_for_status.return_value = None

        # Execute
        result = await service.search_sandboxes(page_id='invalid')

        # Verify - should start from beginning
        assert len(result.items) == 1

    async def test_search_sandboxes_docker_api_error(self, service, store):
        """Test that a daemon failure is reported, not read as an empty host.

        An empty page hides the sandbox limit from `pause_old_sandboxes`, and
        a page of MISSING archives every live conversation for the length of
        the outage.
        """
        # Setup
        await store(_stored('oh-test-abc123'))
        service.docker_client.containers.list.side_effect = APIError(
            'Docker daemon error'
        )

        # Execute / Verify
        with pytest.raises(SandboxError, match='Could not list containers'):
            await service.search_sandboxes()

    async def test_get_sandbox_reads_spec_id_from_the_row(self, service, store):
        """Test that the spec id comes from the row, not the container.

        When an image is rebuilt under the same tag the old container's image
        loses its tags, so nothing on the container names the spec the sandbox
        was started from. The row does.
        """
        await store(_stored('oh-test-tagless', sandbox_spec_id='locally-built:dev'))
        tagless_container = MagicMock()
        tagless_container.name = 'oh-test-tagless'
        tagless_container.status = 'paused'
        tagless_container.image.tags = []
        tagless_container.image.id = 'sha256:abc123def456'
        tagless_container.labels = _labels('locally-built:dev')
        tagless_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {'Env': []},
            'NetworkSettings': {'Ports': {}},
        }
        service.docker_client.containers.get.return_value = tagless_container

        # Execute
        result = await service.get_sandbox('oh-test-tagless')

        # Verify
        assert result is not None
        assert result.sandbox_spec_id == 'locally-built:dev'

    async def test_search_sandboxes_lists_managed_containers_once(self, service, store):
        """Test that search lists managed containers once, skipping removed ones."""
        # Setup
        await store(_stored('oh-test-abc123'), _stored('oh-test-def456'))
        service.docker_client.containers.list.return_value = []

        # Execute
        await service.search_sandboxes()

        # Verify
        service.docker_client.containers.list.assert_called_once_with(
            all=True,
            filters={'label': f'{MANAGED_LABEL}=true'},
            ignore_removed=True,
        )

    async def test_search_sandboxes_reports_a_rowless_container_nowhere(
        self, service, mock_running_container
    ):
        """Test that a container with no row is invisible."""
        # Setup
        service.docker_client.containers.list.return_value = [mock_running_container]

        # Execute
        result = await service.search_sandboxes()

        # Verify
        assert result.items == []

    async def test_get_sandbox_skips_container_without_a_row(self, service):
        """Test that a container the app has no record of is invisible."""
        # Setup
        unmanaged_container = MagicMock()
        unmanaged_container.name = 'oh-test-unmanaged'
        unmanaged_container.status = 'running'
        unmanaged_container.labels = {}
        service.docker_client.containers.get.return_value = unmanaged_container

        # Execute
        result = await service.get_sandbox('oh-test-unmanaged')

        # Verify
        assert result is None

    async def test_get_sandbox_without_a_container_is_missing(self, service, store):
        """Test that a row whose container is gone reports MISSING."""
        # Setup
        await store(_stored('oh-test-reaped', created_by_user_id=OWNER_ID))
        service.docker_client.containers.get.side_effect = NotFound('gone')

        # Execute
        result = await service.get_sandbox('oh-test-reaped')

        # Verify
        assert result is not None
        assert result.status == SandboxStatus.MISSING
        assert result.created_by_user_id == OWNER_ID
        assert result.session_api_key is None
        assert result.exposed_urls is None

    async def test_get_sandbox_success(self, service, store, mock_running_container):
        """Test successful retrieval of specific sandbox."""
        # Setup
        await store(_stored('oh-test-abc123', session_api_key='session_key_123'))
        service.docker_client.containers.get.return_value = mock_running_container
        service.httpx_client.get.return_value.raise_for_status.return_value = None

        # Execute
        result = await service.get_sandbox('oh-test-abc123')

        # Verify
        assert result is not None
        assert result.id == 'oh-test-abc123'
        assert result.status == SandboxStatus.RUNNING

        # Verify Docker client was called correctly
        service.docker_client.containers.get.assert_called_once_with('oh-test-abc123')

    async def test_get_sandbox_not_found(self, service):
        """Test handling when sandbox is not found."""
        # Setup - no row for this id
        service.docker_client.containers.get.side_effect = NotFound(
            'Container not found'
        )

        # Execute
        result = await service.get_sandbox('oh-test-nonexistent')

        # Verify
        assert result is None

    async def test_get_sandbox_wrong_owner(
        self, service, store, mock_running_container
    ):
        """Test handling when the sandbox belongs to another user."""
        # Setup
        await store(_stored('oh-test-abc123', created_by_user_id='user-b'))
        service.user_context.get_user_id.return_value = 'user-a'
        service.docker_client.containers.get.return_value = mock_running_container

        # Execute
        result = await service.get_sandbox('oh-test-abc123')

        # Verify
        assert result is None

    async def test_get_sandbox_api_error(self, service, store):
        """Test that a daemon failure is reported rather than read as MISSING."""
        # Setup
        await store(_stored('oh-test-abc123'))
        service.docker_client.containers.get.side_effect = APIError(
            'Docker daemon error'
        )

        # Execute / Verify
        with pytest.raises(SandboxError, match='Could not read container'):
            await service.get_sandbox('oh-test-abc123')

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_success(self, mock_urandom, mock_encodebytes, service):
        """Test successful sandbox startup."""
        # Setup
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=test_session_key', 'TEST_VAR=test_value']
            },
            'NetworkSettings': {'Ports': {}},
        }

        service.docker_client.containers.run.return_value = mock_container

        with (
            patch.object(service, '_find_unused_port', side_effect=[12345, 12346]),
            patch.object(
                service, 'pause_old_sandboxes', return_value=[]
            ) as mock_cleanup,
        ):
            # Execute
            result = await service.start_sandbox()

        # Verify
        assert result is not None
        assert result.id == 'oh-test-test_container_id'

        # Verify cleanup was called with the correct limit
        mock_cleanup.assert_called_once_with(2)

        # Verify container was created with correct parameters
        service.docker_client.containers.run.assert_called_once()
        call_args = service.docker_client.containers.run.call_args

        assert call_args[1]['image'] == 'test-image:latest'
        assert call_args[1]['name'] == 'oh-test-test_container_id'
        assert 'OH_SESSION_API_KEYS_0' in call_args[1]['environment']
        assert (
            call_args[1]['environment']['OH_SESSION_API_KEYS_0'] == 'test_session_key'
        )
        assert call_args[1]['ports'] == {8000: 12345, 8001: 12346}
        assert call_args[1]['working_dir'] == '/workspace'
        assert call_args[1]['detach'] is True
        assert call_args[1]['network'] is None
        assert 'OH_VSCODE_BASE_PATH' not in call_args[1]['environment']

    async def test_start_sandbox_sets_vscode_base_path_for_path_urls(self, service):
        """A URL pattern with a path gives VS Code its own path as base path."""
        service.container_url_pattern = 'http://localhost:3100/runtime/{port}'
        service.docker_client.containers.run.return_value = MagicMock(
            status='running',
            attrs={'Config': {'Env': []}, 'NetworkSettings': {'Ports': {}}},
        )

        with (
            patch.object(service, '_find_unused_port', side_effect=[12345, 12346]),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            await service.start_sandbox()

        environment = service.docker_client.containers.run.call_args[1]['environment']
        # VS Code is container port 8001, published as 12346.
        assert environment['OH_VSCODE_BASE_PATH'] == '/runtime/12346'

    async def test_start_sandbox_attaches_to_network(self, service):
        """On a network, the container joins it and publishes no ports."""
        service.network = 'openhands_default'
        service.container_url_pattern = (
            'http://localhost:3100/runtime/{sandbox_id}/{port}'
        )
        service.docker_client.containers.run.return_value = MagicMock(
            status='running',
            attrs={'Config': {'Env': []}, 'NetworkSettings': {'Ports': {}}},
        )

        with (
            patch.object(service, '_find_unused_port') as find_unused_port,
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            await service.start_sandbox(sandbox_id='abc')

        find_unused_port.assert_not_called()
        call_args = service.docker_client.containers.run.call_args
        assert call_args[1]['network'] == 'openhands_default'
        assert call_args[1]['network_mode'] is None
        assert call_args[1]['ports'] is None
        environment = call_args[1]['environment']
        assert environment[AGENT_SERVER] == '8000'
        assert environment['OH_VSCODE_BASE_PATH'] == '/runtime/oh-test-abc/8001'

    @pytest.mark.parametrize(
        'network_mode',
        [
            pytest.param('openhands_default', id='docker'),
            # Podman reports 'bridge' for a container on a user-defined network.
            pytest.param('bridge', id='podman'),
        ],
    )
    async def test_to_sandbox_info_on_network(
        self, service, mock_running_container, network_mode
    ):
        """On the network, URLs name the container and use its own ports."""
        service.network = 'openhands_default'
        service.container_url_pattern = (
            'http://localhost:3100/runtime/{sandbox_id}/{port}'
        )
        mock_running_container.attrs['HostConfig'] = {'NetworkMode': network_mode}
        mock_running_container.attrs['NetworkSettings'] = {
            'Ports': {},
            'Networks': {'openhands_default': {}},
        }

        result = await service._to_sandbox_info(
            _stored('oh-test-abc123'), mock_running_container
        )

        urls = {url.name: url.url for url in result.exposed_urls}
        assert urls[AGENT_SERVER] == 'http://localhost:3100/runtime/oh-test-abc123/8000'
        assert urls[VSCODE] == (
            'http://localhost:3100/runtime/oh-test-abc123/8001'
            '/?tkn=session_key_123&folder=/workspace'
        )

    async def test_start_sandbox_with_spec_id(self, service, mock_sandbox_spec_service):
        """Test starting sandbox with specific spec ID."""
        # Setup
        mock_container = MagicMock()
        mock_container.name = 'oh-test-abc123'
        mock_container.status = 'running'
        mock_container.labels = _labels('spec456')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': [
                    'OH_SESSION_API_KEYS_0=test_session_key',
                    'OTHER_VAR=test_value',
                ]
            },
            'NetworkSettings': {'Ports': {}},
        }
        service.docker_client.containers.run.return_value = mock_container

        with (
            patch.object(service, '_find_unused_port', return_value=12345),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            # Execute
            await service.start_sandbox(sandbox_spec_id='custom-spec')

        # Verify
        mock_sandbox_spec_service.get_sandbox_spec.assert_called_once_with(
            'custom-spec'
        )

    async def test_start_sandbox_spec_not_found(
        self, service, mock_sandbox_spec_service
    ):
        """Test starting sandbox with non-existent spec ID."""
        # Setup
        mock_sandbox_spec_service.get_sandbox_spec.return_value = None

        # Execute & Verify
        with (
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
            pytest.raises(SandboxError, match=r"Sandbox spec '.*' is not available"),
        ):
            await service.start_sandbox(sandbox_spec_id='nonexistent')

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_with_sandbox_id(
        self, mock_urandom, mock_encodebytes, service
    ):
        """Test starting sandbox with a specified sandbox_id."""
        # Setup - only need urandom for session key
        mock_urandom.return_value = b'session_key'
        mock_encodebytes.return_value = 'test_session_key'

        mock_container = MagicMock()
        mock_container.name = 'oh-test-custom_sandbox_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=test_session_key', 'TEST_VAR=test_value']
            },
            'NetworkSettings': {'Ports': {}},
        }

        service.docker_client.containers.run.return_value = mock_container

        with (
            patch.object(service, '_find_unused_port', side_effect=[12345, 12346]),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            # Execute with custom sandbox_id
            result = await service.start_sandbox(sandbox_id='custom_sandbox_id')

        # Verify
        assert result is not None
        assert result.id == 'oh-test-custom_sandbox_id'

        # Verify container was created with the custom sandbox ID in the name
        call_args = service.docker_client.containers.run.call_args
        assert call_args[1]['name'] == 'oh-test-custom_sandbox_id'

    async def test_start_sandbox_docker_error(self, service):
        """Test handling of Docker errors during sandbox startup."""
        # Setup
        service.docker_client.containers.run.side_effect = APIError(
            'Failed to create container'
        )

        with (
            patch.object(service, '_find_unused_port', return_value=12345),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
            pytest.raises(SandboxError, match='Failed to start container'),
        ):
            await service.start_sandbox()

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_with_extra_hosts(
        self,
        mock_urandom,
        mock_encodebytes,
        mock_sandbox_spec_service,
        mock_user_context,
        mock_httpx_client,
        mock_docker_client,
        db_session,
    ):
        """Test that extra_hosts are passed to container creation."""
        # Setup
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=test_session_key', 'TEST_VAR=test_value']
            },
            'NetworkSettings': {'Ports': {}},
        }
        mock_docker_client.containers.run.return_value = mock_container

        # Create service with extra_hosts
        service_with_extra_hosts = DockerSandboxService(
            sandbox_spec_service=mock_sandbox_spec_service,
            user_context=mock_user_context,
            db_session=db_session,
            container_name_prefix='oh-test-',
            host_port=3000,
            container_url_pattern='http://localhost:{port}',
            mounts=[],
            exposed_ports=[
                ExposedPort(
                    name=AGENT_SERVER, description='Agent server', container_port=8000
                ),
            ],
            health_check_path='/health',
            httpx_client=mock_httpx_client,
            max_num_sandboxes=3,
            extra_hosts={
                'host.docker.internal': 'host-gateway',
                'custom.host': '192.168.1.100',
            },
            docker_client=mock_docker_client,
        )

        with (
            patch.object(
                service_with_extra_hosts, '_find_unused_port', return_value=12345
            ),
            patch.object(
                service_with_extra_hosts, 'pause_old_sandboxes', return_value=[]
            ),
        ):
            # Execute
            await service_with_extra_hosts.start_sandbox()

        # Verify extra_hosts was passed to container creation
        mock_docker_client.containers.run.assert_called_once()
        call_args = mock_docker_client.containers.run.call_args
        assert call_args[1]['extra_hosts'] == {
            'host.docker.internal': 'host-gateway',
            'custom.host': '192.168.1.100',
        }

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_without_extra_hosts(
        self,
        mock_urandom,
        mock_encodebytes,
        mock_sandbox_spec_service,
        mock_user_context,
        mock_httpx_client,
        mock_docker_client,
        db_session,
    ):
        """Test that extra_hosts is None when not configured."""
        # Setup
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=test_session_key', 'TEST_VAR=test_value']
            },
            'NetworkSettings': {'Ports': {}},
        }
        mock_docker_client.containers.run.return_value = mock_container

        # Create service without extra_hosts (empty dict)
        service_without_extra_hosts = DockerSandboxService(
            sandbox_spec_service=mock_sandbox_spec_service,
            user_context=mock_user_context,
            db_session=db_session,
            container_name_prefix='oh-test-',
            host_port=3000,
            container_url_pattern='http://localhost:{port}',
            mounts=[],
            exposed_ports=[
                ExposedPort(
                    name=AGENT_SERVER, description='Agent server', container_port=8000
                ),
            ],
            health_check_path='/health',
            httpx_client=mock_httpx_client,
            max_num_sandboxes=3,
            extra_hosts={},
            docker_client=mock_docker_client,
        )

        with (
            patch.object(
                service_without_extra_hosts, '_find_unused_port', return_value=12345
            ),
            patch.object(
                service_without_extra_hosts, 'pause_old_sandboxes', return_value=[]
            ),
        ):
            # Execute
            await service_without_extra_hosts.start_sandbox()

        # Verify extra_hosts is None when empty dict is provided
        mock_docker_client.containers.run.assert_called_once()
        call_args = mock_docker_client.containers.run.call_args
        assert call_args[1]['extra_hosts'] is None

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_with_cors_origins(
        self,
        mock_urandom,
        mock_encodebytes,
        mock_sandbox_spec_service,
        mock_user_context,
        mock_httpx_client,
        mock_docker_client,
        db_session,
    ):
        """Test that CORS origins are set when web_url is configured."""
        # Setup
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=test_session_key', 'TEST_VAR=test_value']
            },
            'NetworkSettings': {'Ports': {}},
        }
        mock_docker_client.containers.run.return_value = mock_container

        # Create service with web_url configured for CORS
        service_with_cors = DockerSandboxService(
            sandbox_spec_service=mock_sandbox_spec_service,
            user_context=mock_user_context,
            db_session=db_session,
            container_name_prefix='oh-test-',
            host_port=3000,
            container_url_pattern='http://192.168.1.100:{port}',
            mounts=[],
            exposed_ports=[
                ExposedPort(
                    name=AGENT_SERVER, description='Agent server', container_port=8000
                ),
            ],
            health_check_path='/health',
            httpx_client=mock_httpx_client,
            max_num_sandboxes=3,
            web_url='http://192.168.1.100:3000',
            docker_client=mock_docker_client,
        )

        with (
            patch.object(service_with_cors, '_find_unused_port', return_value=12345),
            patch.object(service_with_cors, 'pause_old_sandboxes', return_value=[]),
        ):
            # Execute
            await service_with_cors.start_sandbox()

        # Verify CORS origins environment variable was set
        mock_docker_client.containers.run.assert_called_once()
        call_args = mock_docker_client.containers.run.call_args
        env_vars = call_args[1]['environment']
        assert 'OH_ALLOW_CORS_ORIGINS_0' in env_vars
        assert env_vars['OH_ALLOW_CORS_ORIGINS_0'] == 'http://192.168.1.100:3000'

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_without_cors_origins(
        self,
        mock_urandom,
        mock_encodebytes,
        mock_sandbox_spec_service,
        mock_user_context,
        mock_httpx_client,
        mock_docker_client,
        db_session,
    ):
        """Test that CORS origins are not set when web_url is None."""
        # Setup
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=test_session_key', 'TEST_VAR=test_value']
            },
            'NetworkSettings': {'Ports': {}},
        }
        mock_docker_client.containers.run.return_value = mock_container

        # Create service without web_url (local development mode)
        service_without_cors = DockerSandboxService(
            sandbox_spec_service=mock_sandbox_spec_service,
            user_context=mock_user_context,
            db_session=db_session,
            container_name_prefix='oh-test-',
            host_port=3000,
            container_url_pattern='http://localhost:{port}',
            mounts=[],
            exposed_ports=[
                ExposedPort(
                    name=AGENT_SERVER, description='Agent server', container_port=8000
                ),
            ],
            health_check_path='/health',
            httpx_client=mock_httpx_client,
            max_num_sandboxes=3,
            web_url=None,  # No web_url configured
            docker_client=mock_docker_client,
        )

        with (
            patch.object(service_without_cors, '_find_unused_port', return_value=12345),
            patch.object(service_without_cors, 'pause_old_sandboxes', return_value=[]),
        ):
            # Execute
            await service_without_cors.start_sandbox()

        # Verify CORS origins environment variable was NOT set
        mock_docker_client.containers.run.assert_called_once()
        call_args = mock_docker_client.containers.run.call_args
        env_vars = call_args[1]['environment']
        assert 'OH_ALLOW_CORS_ORIGINS_0' not in env_vars

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_injects_refresh_contract(
        self,
        mock_urandom,
        mock_encodebytes,
        service,
        mock_docker_client,
    ):
        """The docker path injects the managed-key refresh contract (#5189).

        The URL points at ``host.docker.internal`` (reachable from inside the
        container), the header references the session key, and the base-urls
        allow-list carries the configured managed proxy URL.
        """
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.image.tags = ['test-image:latest']
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {'Env': ['OH_SESSION_API_KEYS_0=test_session_key']},
            'NetworkSettings': {'Ports': {}},
        }
        mock_docker_client.containers.run.return_value = mock_container

        with (
            patch.object(service, '_find_unused_port', return_value=12345),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
            patch('server.constants.LITE_LLM_API_URL', 'https://llm-proxy.example'),
        ):
            await service.start_sandbox()

        env_vars = mock_docker_client.containers.run.call_args[1]['environment']
        assert (
            env_vars[LLM_API_KEY_REFRESH_URL_VARIABLE]
            == 'http://host.docker.internal:3000/api/keys/llm/managed/current'
        )
        assert (
            env_vars[LLM_API_KEY_REFRESH_HEADERS_VARIABLE]
            == LLM_API_KEY_REFRESH_HEADERS_VALUE
        )
        assert (
            env_vars[LLM_API_KEY_REFRESH_BASE_URLS_VARIABLE]
            == 'https://llm-proxy.example'
        )

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_skips_base_urls_without_managed_url(
        self,
        mock_urandom,
        mock_encodebytes,
        service,
        mock_docker_client,
    ):
        """With no managed proxy URL the base-urls var is absent, not empty.

        The URL/headers still go out, but an empty allow-list is a different
        contract than "no allow-list" to the in-sandbox consumer.
        """
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.image.tags = ['test-image:latest']
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {'Env': ['OH_SESSION_API_KEYS_0=test_session_key']},
            'NetworkSettings': {'Ports': {}},
        }
        mock_docker_client.containers.run.return_value = mock_container

        with (
            patch.object(service, '_find_unused_port', return_value=12345),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
            patch('server.constants.LITE_LLM_API_URL', ''),
        ):
            await service.start_sandbox()

        env_vars = mock_docker_client.containers.run.call_args[1]['environment']
        assert (
            env_vars[LLM_API_KEY_REFRESH_URL_VARIABLE]
            == 'http://host.docker.internal:3000/api/keys/llm/managed/current'
        )
        assert LLM_API_KEY_REFRESH_BASE_URLS_VARIABLE not in env_vars

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_calls_back_through_sandbox_web_url(
        self,
        mock_urandom,
        mock_encodebytes,
        service,
        mock_docker_client,
    ):
        """With sandbox_web_url set, the sandbox calls the app at that URL."""
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']
        service.sandbox_web_url = 'http://proxy/'

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.image.tags = ['test-image:latest']
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {'Env': ['OH_SESSION_API_KEYS_0=test_session_key']},
            'NetworkSettings': {'Ports': {}},
        }
        mock_docker_client.containers.run.return_value = mock_container

        with (
            patch.object(service, '_find_unused_port', return_value=12345),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            await service.start_sandbox()

        env_vars = mock_docker_client.containers.run.call_args[1]['environment']
        assert env_vars[WEBHOOK_CALLBACK_VARIABLE] == 'http://proxy/api/v1/webhooks'
        assert (
            env_vars[LLM_API_KEY_REFRESH_URL_VARIABLE]
            == 'http://proxy/api/keys/llm/managed/current'
        )

    @pytest.mark.parametrize(
        ('idle_seconds', 'expected'),
        [(600, '600'), (0, None)],
    )
    async def test_start_sandbox_caps_terminal_commands_below_the_idle_pause(
        self, service, idle_seconds, expected
    ):
        """One long terminal command must not look like an idle sandbox."""
        service.lifecycle = SandboxLifecycleSettings(idle_seconds=idle_seconds)
        service.docker_client.containers.run.return_value = MagicMock(
            status='running', attrs={'Config': {'Env': []}, 'NetworkSettings': {}}
        )

        await service.start_sandbox()

        env_vars = service.docker_client.containers.run.call_args[1]['environment']
        assert env_vars.get('OH_RUNTIME_IDLE_TIMEOUT_SECONDS') == expected

    async def test_resume_sandbox_from_paused(self, service, store):
        """Test resuming a paused sandbox."""
        # Setup
        await store(_stored('oh-test-abc123'))
        mock_container = MagicMock()
        mock_container.status = 'paused'
        mock_container.labels = _labels()
        service.docker_client.containers.get.return_value = mock_container

        with patch.object(
            service, 'pause_old_sandboxes', return_value=[]
        ) as mock_cleanup:
            # Execute
            result = await service.resume_sandbox('oh-test-abc123')

        # Verify
        assert result is True
        mock_container.unpause.assert_called_once()
        mock_container.start.assert_not_called()
        # Verify cleanup was called with the correct limit
        mock_cleanup.assert_called_once_with(2, exclude_id='oh-test-abc123')

    async def test_resume_sandbox_from_exited(self, service, store):
        """Test resuming an exited sandbox."""
        # Setup
        await store(_stored('oh-test-abc123'))
        mock_container = MagicMock()
        mock_container.status = 'exited'
        mock_container.labels = _labels()
        service.docker_client.containers.get.return_value = mock_container

        with patch.object(
            service, 'pause_old_sandboxes', return_value=[]
        ) as mock_cleanup:
            # Execute
            result = await service.resume_sandbox('oh-test-abc123')

        # Verify
        assert result is True
        mock_container.start.assert_called_once()
        mock_container.unpause.assert_not_called()
        # Verify cleanup was called with the correct limit
        mock_cleanup.assert_called_once_with(2, exclude_id='oh-test-abc123')

    async def test_resume_moves_a_stopped_container_to_a_recreated_network(
        self, service, store
    ):
        """``docker compose down`` then ``up`` replaces the sandbox network."""
        await store(_stored('oh-test-abc123'))
        service.network = 'enterprise_default'
        network = service.docker_client.networks.get.return_value
        network.id = 'new-network-id'
        order = MagicMock()
        order.attach_mock(network.disconnect, 'disconnect')
        order.attach_mock(network.connect, 'connect')
        container = MagicMock()
        container.status = 'exited'
        container.labels = _labels()
        container.attrs = {
            'NetworkSettings': {
                'Networks': {'enterprise_default': {'NetworkID': 'old-network-id'}}
            }
        }
        order.attach_mock(container.start, 'start')
        service.docker_client.containers.get.return_value = container

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            assert await service.resume_sandbox('oh-test-abc123') is True

        service.docker_client.networks.get.assert_called_once_with('enterprise_default')
        assert order.mock_calls == [
            call.disconnect(container, force=True),
            call.connect(container),
            call.start(),
        ]

    async def test_resume_keeps_a_container_on_its_current_network(
        self, service, store
    ):
        await store(_stored('oh-test-abc123'))
        service.network = 'enterprise_default'
        network = service.docker_client.networks.get.return_value
        network.id = 'network-id'
        container = MagicMock()
        container.status = 'exited'
        container.labels = _labels()
        container.attrs = {
            'NetworkSettings': {
                'Networks': {'enterprise_default': {'NetworkID': 'network-id'}}
            }
        }
        service.docker_client.containers.get.return_value = container

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            assert await service.resume_sandbox('oh-test-abc123') is True

        network.disconnect.assert_not_called()
        network.connect.assert_not_called()
        container.start.assert_called_once()

    async def test_resume_connects_a_container_missing_from_the_network(
        self, service, store
    ):
        await store(_stored('oh-test-abc123'))
        service.network = 'enterprise_default'
        network = service.docker_client.networks.get.return_value
        container = MagicMock()
        container.status = 'exited'
        container.labels = _labels()
        container.attrs = {'NetworkSettings': {'Networks': {}}}
        service.docker_client.containers.get.return_value = container

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            assert await service.resume_sandbox('oh-test-abc123') is True

        network.disconnect.assert_not_called()
        network.connect.assert_called_once_with(container)

    @pytest.mark.parametrize(
        'network, use_host_network',
        [(None, False), ('enterprise_default', True)],
        ids=['no-network', 'host-network'],
    )
    async def test_resume_leaves_networks_alone_without_a_user_network(
        self, service, store, network, use_host_network
    ):
        await store(_stored('oh-test-abc123'))
        service.network = network
        service.use_host_network = use_host_network
        container = MagicMock()
        container.status = 'exited'
        container.labels = _labels()
        container.attrs = {'NetworkSettings': {'Networks': {}}}
        service.docker_client.containers.get.return_value = container

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            assert await service.resume_sandbox('oh-test-abc123') is True

        service.docker_client.networks.get.assert_not_called()
        container.start.assert_called_once()

    async def test_resume_unfreezes_a_paused_container_without_touching_networks(
        self, service, store
    ):
        await store(_stored('oh-test-abc123'))
        service.network = 'enterprise_default'
        container = MagicMock()
        container.status = 'paused'
        container.labels = _labels()
        service.docker_client.containers.get.return_value = container

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            assert await service.resume_sandbox('oh-test-abc123') is True

        service.docker_client.networks.get.assert_not_called()
        container.unpause.assert_called_once()

    async def test_resume_fails_without_starting_when_the_reattach_fails(
        self, service, store
    ):
        await store(_stored('oh-test-abc123'))
        service.network = 'enterprise_default'
        network = service.docker_client.networks.get.return_value
        network.connect.side_effect = APIError('network is gone')
        container = MagicMock()
        container.status = 'exited'
        container.labels = _labels()
        container.attrs = {'NetworkSettings': {'Networks': {}}}
        service.docker_client.containers.get.return_value = container

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            assert await service.resume_sandbox('oh-test-abc123') is False

        container.start.assert_not_called()

    async def test_resume_sandbox_unmanaged_container(self, service):
        """Test resuming a container that this service has no record of."""
        # Setup
        mock_container = MagicMock()
        mock_container.status = 'paused'
        mock_container.labels = {}
        service.docker_client.containers.get.return_value = mock_container

        with patch.object(
            service, 'pause_old_sandboxes', return_value=[]
        ) as mock_cleanup:
            # Execute
            result = await service.resume_sandbox('oh-test-abc123')

        # Verify
        assert result is False
        mock_container.unpause.assert_not_called()
        # Verify cleanup was still called
        mock_cleanup.assert_called_once_with(2, exclude_id='oh-test-abc123')

    async def test_resume_sandbox_not_found(self, service):
        """Test resuming non-existent sandbox."""
        # Setup
        service.docker_client.containers.get.side_effect = NotFound(
            'Container not found'
        )

        with patch.object(
            service, 'pause_old_sandboxes', return_value=[]
        ) as mock_cleanup:
            # Execute
            result = await service.resume_sandbox('oh-test-abc123')

        # Verify
        assert result is False
        # Verify cleanup was still called
        mock_cleanup.assert_called_once_with(2, exclude_id='oh-test-abc123')

    async def test_pause_sandbox_stops_the_container(self, service, store):
        """Stopping frees the sandbox's memory, where freezing it would not."""
        await store(_stored('oh-test-abc123'))
        mock_container = MagicMock()
        mock_container.status = 'running'
        mock_container.labels = _labels()
        service.docker_client.containers.get.return_value = mock_container

        result = await service.pause_sandbox('oh-test-abc123')

        assert result is True
        mock_container.stop.assert_called_once_with(timeout=10)
        mock_container.pause.assert_not_called()
        mock_container.remove.assert_not_called()

    async def test_pause_sandbox_stops_a_frozen_container(self, service, store):
        """An earlier release froze containers with docker pause."""
        await store(_stored('oh-test-abc123'))
        mock_container = MagicMock()
        mock_container.status = 'paused'
        mock_container.labels = _labels()
        service.docker_client.containers.get.return_value = mock_container

        result = await service.pause_sandbox('oh-test-abc123')

        assert result is True
        mock_container.stop.assert_called_once_with(timeout=10)

    async def test_pause_sandbox_already_stopped(self, service, store):
        await store(_stored('oh-test-abc123'))
        mock_container = MagicMock()
        mock_container.status = 'exited'
        mock_container.labels = _labels()
        service.docker_client.containers.get.return_value = mock_container

        result = await service.pause_sandbox('oh-test-abc123')

        assert result is True
        mock_container.stop.assert_not_called()

    async def test_pause_sandbox_daemon_error(self, service, store):
        await store(_stored('oh-test-abc123'))
        mock_container = MagicMock()
        mock_container.status = 'running'
        mock_container.labels = _labels()
        mock_container.stop.side_effect = APIError('daemon error')
        service.docker_client.containers.get.return_value = mock_container

        assert await service.pause_sandbox('oh-test-abc123') is False

    async def test_delete_sandbox_success(self, service, store, db_session):
        """Test successful sandbox deletion."""
        # Setup
        stored_sandbox = _stored('oh-test-abc123', session_api_key='session_key_123')
        await store(stored_sandbox)
        mock_container = MagicMock()
        mock_container.status = 'running'
        mock_container.labels = _labels()
        service.docker_client.containers.get.return_value = mock_container

        # Execute
        result = await service.delete_sandbox('oh-test-abc123')

        # Verify
        assert result is True
        mock_container.stop.assert_called_once_with(timeout=10)
        mock_container.remove.assert_called_once()
        assert not await _row_exists(db_session, 'oh-test-abc123')

    async def test_delete_sandbox_hides_the_sandbox_afterwards(self, service, store):
        """Test that a deleted sandbox drops out of every read path."""
        # Setup
        await store(_stored('oh-test-abc123', session_api_key='session_key_123'))
        mock_container = MagicMock()
        mock_container.status = 'running'
        mock_container.labels = _labels()
        service.docker_client.containers.get.return_value = mock_container

        # Execute
        assert await service.delete_sandbox('oh-test-abc123') is True

        # Verify
        assert await service.get_sandbox('oh-test-abc123') is None
        assert (await service.search_sandboxes()).items == []
        assert (
            await service.get_sandbox_record_by_session_api_key('session_key_123')
        ) is None

    async def test_delete_sandbox_removes_a_row_whose_container_is_gone(
        self, service, store, db_session
    ):
        """Test that a row outliving its container is still removed."""
        # Setup
        await store(_stored('oh-test-abc123'))
        service.docker_client.containers.get.side_effect = NotFound('gone')

        # Execute
        result = await service.delete_sandbox('oh-test-abc123')

        # Verify
        assert result is True
        assert not await _row_exists(db_session, 'oh-test-abc123')

    async def test_delete_sandbox_failure_is_retryable(
        self, service, store, db_session
    ):
        """A container that is still running must not be reported as gone."""
        # Setup
        await store(_stored('oh-test-abc123', session_api_key='session_key_123'))
        mock_container = MagicMock()
        mock_container.status = 'running'
        mock_container.labels = _labels()
        mock_container.stop.side_effect = APIError('daemon busy')
        service.docker_client.containers.get.return_value = mock_container

        # Execute / Verify
        with pytest.raises(SandboxDeleteRetryError):
            await service.delete_sandbox('oh-test-abc123')

        assert await _row_exists(db_session, 'oh-test-abc123')

    async def test_delete_sandbox_already_stopped(self, service, store):
        """Test sandbox deletion when the container has already exited."""
        # Setup
        await store(_stored('oh-test-abc123'))
        mock_container = MagicMock()
        mock_container.status = 'exited'
        mock_container.labels = _labels()
        service.docker_client.containers.get.return_value = mock_container

        # Execute
        result = await service.delete_sandbox('oh-test-abc123')

        # Verify
        assert result is True
        mock_container.stop.assert_not_called()  # Already stopped
        mock_container.remove.assert_called_once()

    def test_find_unused_port(self, service):
        """Test finding an unused port."""
        # Execute
        port = service._find_unused_port()

        # Verify
        assert isinstance(port, int)
        assert 1024 <= port <= 65535

    def test_find_unused_port_skips_reserved_ports(self, service):
        with patch(
            'openhands.app_server.sandbox.docker_sandbox_service.socket'
        ) as socket_module:
            sock = socket_module.socket.return_value.__enter__.return_value
            sock.getsockname.side_effect = [('0.0.0.0', 40001), ('0.0.0.0', 40002)]

            assert service._find_unused_port({40001}) == 40002

    def test_find_unused_port_gives_up_when_every_port_is_reserved(self, service):
        with patch(
            'openhands.app_server.sandbox.docker_sandbox_service.socket'
        ) as socket_module:
            sock = socket_module.socket.return_value.__enter__.return_value
            sock.getsockname.return_value = ('0.0.0.0', 40001)

            with pytest.raises(SandboxError, match='free host port'):
                service._find_unused_port({40001})

    def test_reserved_host_ports_include_stopped_containers(self, service):
        """A stopped container binds its ports again when it starts."""

        def _container(name: str, status: str, port_bindings: dict | None):
            container = MagicMock()
            container.name = name
            container.status = status
            container.attrs = {'HostConfig': {'PortBindings': port_bindings}}
            return container

        service.docker_client.containers.list.return_value = [
            _container(
                'oh-test-stopped',
                'exited',
                {
                    '8000/tcp': [{'HostIp': '', 'HostPort': '40001'}],
                    # Docker picks this one itself on each start.
                    '8001/tcp': [{'HostIp': '', 'HostPort': ''}],
                },
            ),
            _container(
                'oh-test-running', 'running', {'8000/tcp': [{'HostPort': '40002'}]}
            ),
            _container('oh-test-host-network', 'running', None),
        ]

        assert service._reserved_host_ports() == {40001, 40002}

    def test_docker_status_to_sandbox_status(self, service):
        """Test Docker status to SandboxStatus conversion."""
        # Test all mappings
        assert (
            service._docker_status_to_sandbox_status('running') == SandboxStatus.RUNNING
        )
        assert (
            service._docker_status_to_sandbox_status('paused') == SandboxStatus.PAUSED
        )
        assert (
            service._docker_status_to_sandbox_status('exited') == SandboxStatus.PAUSED
        )
        assert (
            service._docker_status_to_sandbox_status('created')
            == SandboxStatus.STARTING
        )
        assert (
            service._docker_status_to_sandbox_status('restarting')
            == SandboxStatus.STARTING
        )
        assert (
            service._docker_status_to_sandbox_status('removing')
            == SandboxStatus.MISSING
        )
        assert service._docker_status_to_sandbox_status('dead') == SandboxStatus.ERROR
        assert (
            service._docker_status_to_sandbox_status('unknown') == SandboxStatus.ERROR
        )

    def test_get_container_env_vars(self, service):
        """Test environment variable extraction from container."""
        # Setup
        mock_container = MagicMock()
        mock_container.attrs = {
            'Config': {
                'Env': [
                    'VAR1=value1',
                    'VAR2=value2',
                    'VAR_NO_VALUE',
                    'VAR3=value=with=equals',
                ]
            }
        }

        # Execute
        result = service._get_container_env_vars(mock_container)

        # Verify
        assert result == {
            'VAR1': 'value1',
            'VAR2': 'value2',
            'VAR_NO_VALUE': None,
            'VAR3': 'value=with=equals',
        }

    async def test_to_sandbox_info_running(self, service, mock_running_container):
        """Test conversion of a row plus its running container."""
        # Execute
        result = await service._to_sandbox_info(
            _stored('oh-test-abc123'), mock_running_container
        )

        # Verify
        assert result is not None
        assert result.id == 'oh-test-abc123'
        assert result.created_by_user_id == OWNER_ID
        assert result.sandbox_spec_id == 'spec456'
        assert result.status == SandboxStatus.RUNNING
        assert result.session_api_key == 'session_key_123'
        assert len(result.exposed_urls) == 2

        # Check exposed URLs
        agent_url = next(url for url in result.exposed_urls if url.name == AGENT_SERVER)
        assert agent_url.url == 'http://localhost:12345'

        vscode_url = next(url for url in result.exposed_urls if url.name == VSCODE)
        assert (
            vscode_url.url
            == 'http://localhost:12346/?tkn=session_key_123&folder=/workspace'
        )

    async def test_to_sandbox_info_without_a_container_is_missing(self, service):
        """Test conversion of a row whose container is gone."""
        # Execute
        result = await service._to_sandbox_info(
            _stored('oh-test-abc123', created_by_user_id=OWNER_ID), None
        )

        # Verify
        assert result.id == 'oh-test-abc123'
        assert result.created_by_user_id == OWNER_ID
        assert result.status == SandboxStatus.MISSING
        assert result.created_at == CREATED_AT
        assert result.session_api_key is None
        assert result.exposed_urls is None

    async def test_to_sandbox_info_takes_created_at_from_the_row(
        self, service, mock_running_container
    ):
        """Test that the creation time is the row's, not the container's."""
        # Setup - the container's own timestamp is unparseable
        mock_running_container.attrs['Created'] = 'invalid-timestamp'
        created_at = datetime(2023, 6, 1, tzinfo=timezone.utc)

        # Execute
        result = await service._to_sandbox_info(
            _stored('oh-test-abc123', created_at=created_at), mock_running_container
        )

        # Verify
        assert result.created_at == created_at

    @patch(
        'openhands.app_server.utils.docker_utils.is_running_in_docker',
        return_value=True,
    )
    async def test_to_checked_sandbox_info_health_check_success(
        self, mock_is_docker, service, mock_running_container
    ):
        """Test health check success when running in Docker."""
        # Setup
        service.httpx_client.get.return_value.raise_for_status.return_value = None

        # Execute
        result = await service._to_checked_sandbox_info(
            _stored('oh-test-abc123'), mock_running_container
        )

        # Verify
        assert result is not None
        assert result.status == SandboxStatus.RUNNING
        assert result.exposed_urls is not None
        assert result.session_api_key == 'session_key_123'

        # Verify health check was called with Docker-internal URL
        service.httpx_client.get.assert_called_once_with(
            'http://host.docker.internal:12345/health'
        )

    @patch(
        'openhands.app_server.utils.docker_utils.is_running_in_docker',
        return_value=False,
    )
    async def test_to_checked_sandbox_info_health_check_success_not_in_docker(
        self, mock_is_docker, service, mock_running_container
    ):
        """Test health check success when not running in Docker."""
        # Setup
        service.httpx_client.get.return_value.raise_for_status.return_value = None

        # Execute
        result = await service._to_checked_sandbox_info(
            _stored('oh-test-abc123'), mock_running_container
        )

        # Verify
        assert result is not None
        assert result.status == SandboxStatus.RUNNING
        assert result.exposed_urls is not None
        assert result.session_api_key == 'session_key_123'

        # Verify health check was called with original localhost URL
        service.httpx_client.get.assert_called_once_with(
            'http://localhost:12345/health'
        )

    async def test_to_checked_sandbox_info_health_check_failure(
        self, service, mock_running_container
    ):
        """Test health check failure."""
        # Setup
        service.httpx_client.get.side_effect = httpx.HTTPError('Health check failed')

        # Execute
        result = await service._to_checked_sandbox_info(
            _stored('oh-test-abc123'), mock_running_container
        )

        # Verify
        assert result is not None
        assert result.status == SandboxStatus.ERROR
        assert result.exposed_urls is None
        assert result.session_api_key is None

    async def test_to_checked_sandbox_info_no_health_check(
        self, service, mock_running_container
    ):
        """Test when health check is disabled."""
        # Setup
        service.health_check_path = None

        # Execute
        result = await service._to_checked_sandbox_info(
            _stored('oh-test-abc123'), mock_running_container
        )

        # Verify
        assert result is not None
        assert result.status == SandboxStatus.RUNNING
        service.httpx_client.get.assert_not_called()

    async def test_to_checked_sandbox_info_no_exposed_urls(
        self, service, mock_paused_container
    ):
        """Test health check when no exposed URLs."""
        # Execute
        result = await service._to_checked_sandbox_info(
            _stored('oh-test-def456'), mock_paused_container
        )

        # Verify
        assert result is not None
        assert result.status == SandboxStatus.PAUSED
        service.httpx_client.get.assert_not_called()


class TestDockerArchiveConversationWorkspace:
    """archive_conversation_workspace on the Docker backend.

    Mirrors the contract of the remote backend's implementation: no-op unless
    archiving is enabled, capture via the shared workspace_archive sink while
    the container is still running, REQUIRED gating only on confirmed capture
    failures.
    """

    @pytest.fixture
    def stored(self, store):
        """The row for the running container a test sets up."""
        row = _stored('oh-test-abc123', session_api_key='session_key_123')
        return row

    @pytest.fixture
    async def running_sandbox(self, service, store, stored, mock_running_container):
        """Service with a stored, running container ready to be archived."""
        await store(stored)
        service.docker_client.containers.get.return_value = mock_running_container
        return service

    async def test_noop_when_disabled(self, service):
        """No-op (returns True) when archiving is disabled — no lookups at all."""
        with patch(
            'openhands.app_server.sandbox.docker_sandbox_service.workspace_archive'
        ) as mock_wa:
            mock_wa.archive_enabled.return_value = False
            ok = await service.archive_conversation_workspace(
                'oh-test-abc123', conversation_id='conv-1'
            )
        assert ok is True
        mock_wa.archive_workspace.assert_not_called()
        service.docker_client.containers.get.assert_not_called()

    async def test_archives_running_container_via_shared_sink(
        self, running_sandbox, mock_sandbox_spec_service
    ):
        """A running container is captured via workspace_archive with the
        agent-server URL + session key from the container, without stopping it."""
        with patch(
            'openhands.app_server.sandbox.docker_sandbox_service.workspace_archive'
        ) as mock_wa:
            mock_wa.archive_enabled.return_value = True
            mock_wa.archive_required.return_value = False
            mock_wa.archive_workspace = AsyncMock(return_value=True)
            ok = await running_sandbox.archive_conversation_workspace(
                'oh-test-abc123',
                conversation_id='conv-1',
                workspace_path='/workspace/repo',
            )

        assert ok is True
        mock_wa.archive_workspace.assert_awaited_once()
        httpx_client, runtime, sandbox_id = mock_wa.archive_workspace.await_args.args
        assert httpx_client is running_sandbox.httpx_client
        assert sandbox_id == 'oh-test-abc123'
        assert runtime['session_api_key'] == 'session_key_123'
        # URL the app server reaches the container on (port 12345 from the
        # container's port bindings).
        assert '12345' in runtime['url']
        assert mock_wa.archive_workspace.await_args.kwargs['archive_path'] == (
            '/workspace/repo'
        )
        assert (
            mock_wa.archive_workspace.await_args.kwargs['conversation_id'] == 'conv-1'
        )
        # Captured, but the container was neither stopped nor removed.
        running_sandbox.docker_client.containers.get.return_value.stop.assert_not_called()
        running_sandbox.docker_client.containers.get.return_value.remove.assert_not_called()

    async def test_resolve_archive_path_falls_back_to_grouped_working_dir(
        self, running_sandbox, mock_sandbox_spec_service
    ):
        """Without a pinned path, the path is re-derived from the spec's
        working_dir plus the grouping nesting (NO_GROUPING: the bare base)."""
        user_info = MagicMock()
        user_info.sandbox_grouping_strategy = SandboxGroupingStrategy.NO_GROUPING
        running_sandbox.user_context.get_user_info.return_value = user_info
        mock_sandbox_spec_service.resolve_existing_sandbox_spec.return_value = (
            mock_sandbox_spec_service.get_default_sandbox_spec.return_value
        )
        with patch(
            'openhands.app_server.sandbox.docker_sandbox_service.workspace_archive'
        ) as mock_wa:
            mock_wa.archive_enabled.return_value = True
            mock_wa.archive_workspace = AsyncMock(return_value=True)
            await running_sandbox.archive_conversation_workspace(
                'oh-test-abc123', conversation_id='conv-1'
            )

        assert (
            mock_wa.archive_workspace.await_args.kwargs['archive_path'] == '/workspace'
        )

    async def test_missing_container_is_nothing_to_capture(self, service, store):
        """A row whose container is gone returns True — nothing to capture."""
        await store(_stored('oh-test-abc123'))
        service.docker_client.containers.get.side_effect = NotFound('gone')

        with patch(
            'openhands.app_server.sandbox.docker_sandbox_service.workspace_archive'
        ) as mock_wa:
            mock_wa.archive_enabled.return_value = True
            ok = await service.archive_conversation_workspace(
                'oh-test-abc123', conversation_id='conv-1'
            )

        assert ok is True
        mock_wa.archive_workspace.assert_not_called()

    async def test_missing_row_is_nothing_to_capture(self, running_sandbox):
        """No stored row (or not visible to this user): nothing to capture."""
        with patch(
            'openhands.app_server.sandbox.docker_sandbox_service.workspace_archive'
        ) as mock_wa:
            mock_wa.archive_enabled.return_value = True
            ok = await running_sandbox.archive_conversation_workspace(
                'oh-test-nonexistent', conversation_id='conv-1'
            )

        assert ok is True
        mock_wa.archive_workspace.assert_not_called()

    async def test_paused_container_is_resumed_and_captured(
        self, service, store, stored, mock_paused_container, mock_sandbox_spec_service
    ):
        """A paused/exited container — the common delete-time state, since the
        lifecycle worker stops idle sandboxes — is resumed so its intact
        filesystem can be captured, then archived like a running one."""
        paused = _stored(
            'oh-test-def456',
            session_api_key='session_key_123',
            lifecycle_state=LifecycleState.PAUSED,
        )
        await store(paused)
        service.docker_client.containers.get.return_value = mock_paused_container
        # _resume_at_provider (mocked) starts the container; reload then
        # reports it running with the usual port bindings + session key.
        mock_paused_container.reload.side_effect = lambda: setattr(
            mock_paused_container, 'status', 'running'
        )
        mock_paused_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=session_key_123'],
                'WorkingDir': '/workspace',
            },
            'NetworkSettings': {'Ports': {'8000/tcp': [{'HostPort': '12345'}]}},
        }
        # health_check_path is '/health'; the mock httpx client answers 200.
        mock_response = MagicMock()
        mock_response.status_code = 200
        service.httpx_client.get = AsyncMock(return_value=mock_response)

        with (
            patch.object(
                service, '_resume_at_provider', return_value=ProviderOutcome.CHANGED
            ) as mock_resume,
            patch(
                'openhands.app_server.sandbox.docker_sandbox_service.workspace_archive'
            ) as mock_wa,
        ):
            mock_wa.archive_enabled.return_value = True
            mock_wa.archive_required.return_value = False
            mock_wa.archive_workspace = AsyncMock(return_value=True)
            ok = await service.archive_conversation_workspace(
                'oh-test-def456',
                conversation_id='conv-1',
                workspace_path='/workspace/repo',
            )

        assert ok is True
        mock_resume.assert_awaited_once()
        mock_wa.archive_workspace.assert_awaited_once()
        _, runtime, sandbox_id = mock_wa.archive_workspace.await_args.args
        assert sandbox_id == 'oh-test-def456'
        assert runtime['session_api_key'] == 'session_key_123'
        assert '12345' in runtime['url']
        assert (
            mock_wa.archive_workspace.await_args.kwargs['archive_path']
            == '/workspace/repo'
        )
        # The row mus        # The roile the container runs, so the lifecycle
        # worker re-pauses a container that teardown leaves behind (REQUIRED
        # capture failure, grouped sandboxes with surviving siblings).
        assert paused.lifecycle_state == LifecycleState.RUNNING
        assert paused.state_changed_at is not None

    async def test_resume_failure_honors_required(
        self, service, store, stored, mock_paused_container
    ):
        """A container that cannot be resumed (resume FAILED, or the
        agent-server never becomes healthy) cannot serve the archive endpoint:
        REQUIRED blocks (False), best-effort proceeds (True) — and the
        workspace is logged as staying in the stopped container."""
        paused = _stored('oh-test-def456', lifecycle_state=LifecycleState.PAUSED)
        await store(paused)
        service.docker_client.containers.get.return_value = mock_paused_container

        with (
            patch.object(service, '_resume_at_provider') as mock_resume,
            patch(
                'openhands.app_server.sandbox.docker_sandbox_service.workspace_archive'
            ) as mock_wa,
        ):
            mock_wa.archive_enabled.return_value = True
            mock_wa.archive_required.return_value = True
            mock_resume.return_value = ProviderOutcome.FAILED
            ok = await service.archive_conversation_workspace(
                'oh-test-def456', conversation_id='conv-1'
            )
            assert ok is False

            mock_wa.archive_required.return_value = False
            ok = await service.archive_conversation_workspace(
                'oh-test-def456', conversation_id='conv-1'
            )
            assert ok is True
        mock_wa.archive_workspace.assert_not_called()
        # Resume never succeeded, so the row must still say PAUSED.
        assert paused.lifecycle_state == LifecycleState.PAUSED

    async def test_daemon_error_honors_required(self, running_sandbox):
        """A docker daemon failure during lookup: REQUIRED blocks, best-effort
        proceeds — never raises."""
        running_sandbox.docker_client.containers.get.side_effect = APIError('daemon')

        with patch(
            'openhands.app_server.sandbox.docker_sandbox_service.workspace_archive'
        ) as mock_wa:
            mock_wa.archive_enabled.return_value = True
            mock_wa.archive_required.return_value = True
            ok = await running_sandbox.archive_conversation_workspace(
                'oh-test-abc123', conversation_id='conv-1'
            )
            assert ok is False

            mock_wa.archive_required.return_value = False
            ok = await running_sandbox.archive_conversation_workspace(
                'oh-test-abc123', conversation_id='conv-1'
            )
            assert ok is True
        mock_wa.archive_workspace.assert_not_called()

    async def test_required_capture_failure_blocks_and_warns(self, running_sandbox):
        """The sink reporting a REQUIRED capture failure returns False (the
        finalizer keeps the sandbox for a later retry)."""
        with patch(
            'openhands.app_server.sandbox.docker_sandbox_service.workspace_archive'
        ) as mock_wa:
            mock_wa.archive_enabled.return_value = True
            mock_wa.archive_workspace = AsyncMock(return_value=False)
            ok = await running_sandbox.archive_conversation_workspace(
                'oh-test-abc123',
                conversation_id='conv-1',
                workspace_path='/workspace/repo',
            )

        assert ok is False


class TestDockerSandboxServiceOwnership:
    """Test cases for ownership held in the sandbox table."""

    @pytest.fixture
    def user_a_service(self, service):
        """Service acting for user-a."""
        service.user_context.get_user_id.return_value = 'user-a'
        return service

    @pytest.fixture
    def admin_service(self, service):
        """Service acting as ADMIN."""
        service.user_context = ADMIN
        return service

    @pytest.fixture
    async def user_b_container(self, store):
        """A running container owned by user-b, and its row."""
        await store(_stored('oh-test-userb', created_by_user_id='user-b'))
        container = MagicMock()
        container.name = 'oh-test-userb'
        container.status = 'running'
        container.labels = _labels('spec456', 'user-b')
        container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {'Env': [], 'WorkingDir': '/workspace'},
            'NetworkSettings': {'Ports': {}},
        }
        return container

    async def test_start_sandbox_needs_an_owner(self, admin_service, db_session):
        """ADMIN has no user id, so it must not start a sandbox or pause any."""
        with (
            patch.object(admin_service, 'pause_old_sandboxes') as pause,
            pytest.raises(AuthError),
        ):
            await admin_service.start_sandbox()

        pause.assert_not_called()
        admin_service.docker_client.containers.run.assert_not_called()
        assert (await db_session.execute(select(StoredSandbox))).first() is None

    async def test_oss_default_auth_starts_and_lists_its_sandbox(
        self, service, mock_running_container
    ):
        """OSS mode's single user owns its sandboxes, so it can start and list them."""
        service.user_context = AuthUserContext(user_auth=DefaultUserAuth())
        service.docker_client.containers.run.return_value = mock_running_container

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            started = await service.start_sandbox()
        mock_running_container.name = started.id
        service.docker_client.containers.list.return_value = [mock_running_container]
        page = await service.search_sandboxes()

        assert started.created_by_user_id == LOCAL_USER_ID
        assert [item.id for item in page.items] == [started.id]
        assert page.items[0].created_by_user_id == LOCAL_USER_ID
        # Secret lookup and webhook callbacks rebuild the owner's auth from this id.
        assert isinstance(
            await DefaultUserAuth.get_for_user(started.created_by_user_id),
            DefaultUserAuth,
        )

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_skips_ports_a_stopped_sandbox_will_bind(
        self, mock_urandom, mock_encodebytes, service, mock_running_container
    ):
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']
        service.user_context.get_user_id.return_value = OWNER_ID
        stopped = MagicMock()
        stopped.name = 'oh-test-stopped'
        stopped.status = 'exited'
        stopped.attrs = {
            'HostConfig': {'PortBindings': {'8000/tcp': [{'HostPort': '40001'}]}}
        }
        service.docker_client.containers.list.return_value = [stopped]
        service.docker_client.containers.run.return_value = mock_running_container

        with (
            patch(
                'openhands.app_server.sandbox.docker_sandbox_service.socket'
            ) as socket_module,
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            sock = socket_module.socket.return_value.__enter__.return_value
            sock.getsockname.side_effect = [
                ('0.0.0.0', 40001),
                ('0.0.0.0', 40002),
                ('0.0.0.0', 40003),
            ]
            await service.start_sandbox()

        ports = service.docker_client.containers.run.call_args[1]['ports']
        assert ports == {8000: 40002, 8001: 40003}

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_writes_ownership_labels(
        self, mock_urandom, mock_encodebytes, service, mock_running_container
    ):
        """Test that start writes the spec, owner and managed marker labels."""
        # Setup
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']
        service.user_context.get_user_id.return_value = OWNER_ID
        service.docker_client.containers.run.return_value = mock_running_container

        with (
            patch.object(service, '_find_unused_port', side_effect=[12345, 12346]),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            # Execute
            await service.start_sandbox()

        # Verify - the labels tag the container so it can be found without a row
        labels = service.docker_client.containers.run.call_args[1]['labels']
        assert labels == {
            MANAGED_LABEL: 'true',
            SANDBOX_SPEC_ID_LABEL: 'test-image:latest',
            CREATED_BY_USER_ID_LABEL: OWNER_ID,
        }

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_writes_the_row_before_the_container(
        self,
        mock_urandom,
        mock_encodebytes,
        service,
        db_session,
        mock_running_container,
    ):
        """Test that the record exists by the time the container is created."""
        # Setup
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']
        service.user_context.get_user_id.return_value = OWNER_ID

        rows_at_create = []

        def _run(**kwargs):
            # Read the identity map rather than the database: this callback is
            # synchronous, so it cannot await IO of its own.
            rows_at_create.append(
                [
                    row
                    for row in db_session.sync_session.identity_map.values()
                    if isinstance(row, StoredSandbox)
                ]
            )
            return mock_running_container

        service.docker_client.containers.run.side_effect = _run

        with (
            patch.object(service, '_find_unused_port', side_effect=[12345, 12346]),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            # Execute
            sandbox = await service.start_sandbox()

        # Verify
        assert sandbox.id == 'oh-test-test_container_id'
        # The row was flushed - it is in the identity map, not still pending.
        assert not db_session.sync_session.new
        (stored_sandbox,) = rows_at_create[0]
        assert stored_sandbox.id == 'oh-test-test_container_id'
        assert stored_sandbox.backend == DOCKER_BACKEND
        assert stored_sandbox.created_by_user_id == OWNER_ID
        assert stored_sandbox.sandbox_spec_id == 'test-image:latest'
        assert stored_sandbox.session_api_key_hash == hash_session_api_key(
            'test_session_key'
        )

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_uses_profile_image(
        self,
        mock_urandom,
        mock_encodebytes,
        service,
        mock_sandbox_spec_service,
        mock_running_container,
    ):
        """The launching profile's image is used."""
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']
        service.docker_client.containers.run.return_value = mock_running_container

        with (
            patch.object(service, '_find_unused_port', side_effect=[12345, 12346]),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            await service.start_sandbox(
                profile_sandbox=AgentProfileSandboxSpec(spec_id='profile-image')
            )

        mock_sandbox_spec_service.get_sandbox_spec.assert_called_once_with(
            'profile-image'
        )
        mock_sandbox_spec_service.get_default_sandbox_spec.assert_not_called()

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_falls_back_from_a_missing_profile_image(
        self,
        mock_urandom,
        mock_encodebytes,
        service_on_mocked_session,
        mock_sandbox_spec_service,
        mock_running_container,
    ):
        """Docker cannot apply egress groups (PRD-224), so a profile image that
        no longer resolves keeps the old fallback to the default."""
        service = service_on_mocked_session
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']
        service.docker_client.containers.run.return_value = mock_running_container
        mock_sandbox_spec_service.get_sandbox_spec.return_value = None

        with (
            patch.object(service, '_find_unused_port', side_effect=[12345, 12346]),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            await service.start_sandbox(
                profile_sandbox=AgentProfileSandboxSpec(spec_id='retired-image')
            )

        assert type(service).egress_group_support is False
        mock_sandbox_spec_service.get_sandbox_spec.assert_called_once_with(
            'retired-image'
        )
        mock_sandbox_spec_service.get_default_sandbox_spec.assert_called_once()
        service.docker_client.containers.run.assert_called_once()
        # The row records the default spec, on the mocked session.
        stored = service.db_session.add.call_args.args[0]
        assert stored.sandbox_spec_id == 'test-image:latest'
        service.db_session.flush.assert_awaited_once()

    @pytest.mark.parametrize(
        ('profile_sandbox', 'expected_lookup'),
        [
            # The public start endpoint: the effective profile's image applies.
            (None, 'org-default-image'),
            # A launch whose profile has no image: no other profile's image.
            (AgentProfileSandboxSpec(spec_id=None), None),
        ],
        ids=['direct-start', 'launch-snapshot-without-image'],
    )
    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_effective_profile_image_only_without_snapshot(
        self,
        mock_urandom,
        mock_encodebytes,
        service,
        mock_sandbox_spec_service,
        mock_running_container,
        profile_sandbox,
        expected_lookup,
    ):
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']
        service.user_context.get_agent_profile_sandbox_spec_id.return_value = (
            'org-default-image'
        )
        service.docker_client.containers.run.return_value = mock_running_container

        with (
            patch.object(service, '_find_unused_port', side_effect=[12345, 12346]),
            patch.object(service, 'pause_old_sandboxes', return_value=[]),
        ):
            await service.start_sandbox(profile_sandbox=profile_sandbox)

        if expected_lookup is None:
            mock_sandbox_spec_service.get_sandbox_spec.assert_not_called()
            mock_sandbox_spec_service.get_default_sandbox_spec.assert_called_once()
        else:
            mock_sandbox_spec_service.get_sandbox_spec.assert_called_once_with(
                expected_lookup
            )

    @pytest.mark.parametrize(
        ('profile_spec_id', 'expected_spec_id'),
        [('profile-image', 'profile-image'), (None, 'default-image')],
        ids=['profile-with-image', 'profile-without-image'],
    )
    async def test_start_sandbox_ignores_a_saved_default_sandbox(
        self, service, mock_running_container, profile_spec_id, expected_spec_id
    ):
        """A Default Sandbox saved in Application settings no longer applies."""
        saved_settings = Settings(default_sandbox_spec_id='saved-image')
        service.user_context = AuthUserContext(
            user_auth=DefaultUserAuth(_settings=saved_settings)
        )
        service.sandbox_spec_service = PresetSandboxSpecService(
            specs=[
                SandboxSpecInfo(id=spec_id, command=None)
                for spec_id in ('default-image', 'saved-image', 'profile-image')
            ]
        )
        service.docker_client.containers.run.return_value = mock_running_container

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            started = await service.start_sandbox(
                profile_sandbox=AgentProfileSandboxSpec(spec_id=profile_spec_id)
            )

        assert started.sandbox_spec_id == expected_spec_id

    async def test_search_sandboxes_filters_by_owner(
        self, user_a_service, store, user_b_container, mock_running_container
    ):
        """Test that search returns the caller's sandboxes only."""
        # Setup - both containers are on the host; only one row is user-a's
        await store(_stored('oh-test-abc123', created_by_user_id='user-a'))
        user_a_service.docker_client.containers.list.return_value = [
            mock_running_container,
            user_b_container,
        ]
        user_a_service.httpx_client.get.return_value.raise_for_status.return_value = (
            None
        )

        # Execute
        result = await user_a_service.search_sandboxes()

        # Verify
        assert [item.id for item in result.items] == ['oh-test-abc123']

    async def test_start_sandbox_writes_the_owner_to_the_row(
        self, user_a_service, store, mock_running_container
    ):
        """Test that the row start_sandbox writes carries the caller."""
        # Setup
        user_a_service.docker_client.containers.run.return_value = (
            mock_running_container
        )

        with (
            patch.object(user_a_service, '_find_unused_port', side_effect=[1, 2]),
            patch.object(user_a_service, 'pause_old_sandboxes', return_value=[]),
        ):
            # Execute
            sandbox = await user_a_service.start_sandbox()

        # Verify - the sandbox reads back through the table, not the labels
        assert sandbox.created_by_user_id == 'user-a'
        user_a_service.docker_client.containers.get.return_value = (
            mock_running_container
        )
        read_back = await user_a_service.get_sandbox(sandbox.id)
        assert read_back is not None
        assert read_back.created_by_user_id == 'user-a'

    async def test_get_sandbox_hides_other_users_sandbox(
        self, user_a_service, user_b_container
    ):
        """Test that one user cannot read another user's sandbox."""
        # Setup
        user_a_service.docker_client.containers.get.return_value = user_b_container

        # Execute / Verify
        assert await user_a_service.get_sandbox('oh-test-userb') is None

    async def test_pause_rejects_other_users_sandbox(
        self, user_a_service, user_b_container
    ):
        """Test that one user cannot pause another user's sandbox."""
        # Setup
        user_a_service.docker_client.containers.get.return_value = user_b_container

        with patch.object(user_a_service, 'pause_old_sandboxes', return_value=[]):
            # Execute
            result = await user_a_service.pause_sandbox('oh-test-userb')

        # Verify
        assert result is False
        user_b_container.stop.assert_not_called()

    async def test_resume_rejects_other_users_sandbox(
        self, user_a_service, user_b_container
    ):
        """Test that one user cannot resume another user's sandbox."""
        # Setup
        user_b_container.status = 'paused'
        user_a_service.docker_client.containers.get.return_value = user_b_container

        with patch.object(user_a_service, 'pause_old_sandboxes', return_value=[]):
            # Execute
            result = await user_a_service.resume_sandbox('oh-test-userb')

        # Verify
        assert result is False
        user_b_container.unpause.assert_not_called()
        user_b_container.start.assert_not_called()

    async def test_delete_rejects_other_users_sandbox(
        self, user_a_service, user_b_container
    ):
        """Test that one user cannot delete another user's sandbox."""
        # Setup
        user_a_service.docker_client.containers.get.return_value = user_b_container

        # Execute
        result = await user_a_service.delete_sandbox('oh-test-userb')

        # Verify
        assert result is False
        user_b_container.stop.assert_not_called()
        user_b_container.remove.assert_not_called()

    async def test_session_api_key_lookup_hides_other_users_sandbox(
        self, user_a_service, store
    ):
        """Test that session key lookups are scoped to the caller."""
        # Setup - the key belongs to user-b
        await store(
            _stored(
                'oh-test-userb',
                created_by_user_id='user-b',
                session_api_key='user-b-key',
            )
        )

        # Execute / Verify
        assert (
            await user_a_service.get_sandbox_by_session_api_key('user-b-key')
        ) is None
        assert (
            await user_a_service.get_sandbox_record_by_session_api_key('user-b-key')
        ) is None

    async def test_session_api_key_record_makes_no_daemon_call(
        self, admin_service, store
    ):
        """Test that the webhook auth path never reaches the daemon."""
        # Setup
        await store(
            _stored(
                'oh-test-abc123',
                created_by_user_id='user-a',
                session_api_key='session_key_123',
            )
        )

        # Execute
        record = await admin_service.get_sandbox_record_by_session_api_key(
            'session_key_123'
        )

        # Verify
        assert record is not None
        assert record.id == 'oh-test-abc123'
        admin_service.docker_client.containers.list.assert_not_called()
        admin_service.docker_client.containers.get.assert_not_called()

    async def test_admin_sees_all_managed_sandboxes(
        self, admin_service, store, mock_running_container, user_b_container
    ):
        """Test that a caller with no user id sees every managed sandbox."""
        # Setup
        await store(_stored('oh-test-abc123', created_by_user_id='user-a'))
        admin_service.docker_client.containers.list.return_value = [
            mock_running_container,
            user_b_container,
        ]
        admin_service.httpx_client.get.return_value.raise_for_status.return_value = None

        # Execute
        result = await admin_service.search_sandboxes()

        # Verify - no owner narrowing is applied
        assert {s.id for s in result.items} == {'oh-test-abc123', 'oh-test-userb'}
        assert {s.created_by_user_id for s in result.items} == {'user-a', 'user-b'}

    async def test_admin_can_get_any_managed_sandbox(
        self, admin_service, user_b_container
    ):
        """Test that a caller with no user id can read any managed sandbox."""
        # Setup
        admin_service.docker_client.containers.get.return_value = user_b_container
        admin_service.httpx_client.get.return_value.raise_for_status.return_value = None

        # Execute
        result = await admin_service.get_sandbox('oh-test-userb')

        # Verify
        assert result is not None
        assert result.created_by_user_id == 'user-b'

    async def test_session_api_key_record_reports_owner(self, admin_service, store):
        """Test that the session key record carries the owner from the row."""
        # Setup
        await store(
            _stored(
                'oh-test-abc123',
                created_by_user_id='user-a',
                session_api_key='session_key_123',
            )
        )

        # Execute
        record = await admin_service.get_sandbox_record_by_session_api_key(
            'session_key_123'
        )

        # Verify
        assert record is not None
        assert record.id == 'oh-test-abc123'
        assert record.created_by_user_id == 'user-a'


class TestGetDockerClient:
    """Test cases for resolving the Docker daemon endpoint."""

    def test_docker_host_wins_when_set(self):
        """Test that DOCKER_HOST takes precedence over the CLI context."""
        with (
            patch.dict(os.environ, {'DOCKER_HOST': 'tcp://1.2.3.4:2375'}),
            patch('docker.from_env') as mock_from_env,
            patch('docker.DockerClient') as mock_client,
            patch(
                'openhands.app_server.sandbox.docker_sandbox_spec_service.ContextAPI'
            ) as mock_context_api,
        ):
            result = _connect_to_docker()

        assert result is mock_from_env.return_value
        mock_client.assert_not_called()
        mock_context_api.get_current_context.assert_not_called()

    def test_context_endpoint_used_when_docker_host_unset(self):
        """Test that the active CLI context endpoint is used without DOCKER_HOST."""
        context = MagicMock()
        context.Host = 'unix:///Users/me/.orbstack/run/docker.sock'

        with (
            patch.dict(os.environ, {}, clear=True),
            patch('docker.from_env') as mock_from_env,
            patch('docker.DockerClient') as mock_client,
            patch(
                'openhands.app_server.sandbox.docker_sandbox_spec_service.ContextAPI'
            ) as mock_context_api,
        ):
            mock_context_api.get_current_context.return_value = context
            result = _connect_to_docker()

        assert result is mock_client.return_value
        mock_client.assert_called_once_with(
            base_url='unix:///Users/me/.orbstack/run/docker.sock'
        )
        mock_from_env.assert_not_called()

    def test_falls_back_to_from_env_when_context_unavailable(self):
        """Test the fallback to the default socket when no context resolves."""
        with (
            patch.dict(os.environ, {}, clear=True),
            patch('docker.from_env') as mock_from_env,
            patch(
                'openhands.app_server.sandbox.docker_sandbox_spec_service.ContextAPI'
            ) as mock_context_api,
        ):
            mock_context_api.get_current_context.side_effect = Exception('no contexts')
            result = _connect_to_docker()

        assert result is mock_from_env.return_value

    def test_falls_back_to_from_env_when_context_endpoint_dead(self):
        """Test the fallback to the default socket when the context endpoint fails."""
        context = MagicMock()
        context.Host = 'unix:///nope/docker.sock'

        with (
            patch.dict(os.environ, {}, clear=True),
            patch('docker.from_env') as mock_from_env,
            patch(
                'docker.DockerClient', side_effect=DockerException('no such file')
            ) as mock_client,
            patch(
                'openhands.app_server.sandbox.docker_sandbox_spec_service.ContextAPI'
            ) as mock_context_api,
        ):
            mock_context_api.get_current_context.return_value = context
            result = _connect_to_docker()

        assert result is mock_from_env.return_value
        mock_client.assert_called_once_with(base_url='unix:///nope/docker.sock')

    def test_raises_actionable_error_when_nothing_connects(self):
        """Test that an unreachable daemon raises a SandboxError naming DOCKER_HOST."""
        context = MagicMock()
        context.Host = 'unix:///nope/docker.sock'

        with (
            patch.dict(os.environ, {}, clear=True),
            patch('docker.from_env', side_effect=DockerException('no socket')),
            patch('docker.DockerClient', side_effect=DockerException('no such file')),
            patch(
                'openhands.app_server.sandbox.docker_sandbox_spec_service.ContextAPI'
            ) as mock_context_api,
        ):
            mock_context_api.get_current_context.return_value = context
            with pytest.raises(SandboxError) as exc_info:
                _connect_to_docker()

        message = str(exc_info.value)
        assert 'DOCKER_HOST' in message
        assert 'unix:///nope/docker.sock' in message

    def test_client_is_memoized(self):
        """Test that the resolved client is reused across calls."""
        with patch(
            'openhands.app_server.sandbox.docker_sandbox_spec_service._connect_to_docker'
        ) as mock_connect:
            docker_sandbox_spec_service._global_docker_client = None
            try:
                first = get_docker_client()
                second = get_docker_client()
            finally:
                docker_sandbox_spec_service._global_docker_client = None

        assert first is second
        mock_connect.assert_called_once()


class TestVolumeMount:
    """Test cases for VolumeMount model."""

    def test_volume_mount_creation(self):
        """Test VolumeMount creation with default mode."""
        mount = VolumeMount(host_path='/host', container_path='/container')
        assert mount.host_path == '/host'
        assert mount.container_path == '/container'
        assert mount.mode == 'rw'

    def test_volume_mount_custom_mode(self):
        """Test VolumeMount creation with custom mode."""
        mount = VolumeMount(host_path='/host', container_path='/container', mode='ro')
        assert mount.mode == 'ro'

    def test_volume_mount_immutable(self):
        """Test that VolumeMount is immutable."""
        mount = VolumeMount(host_path='/host', container_path='/container')
        with pytest.raises(ValueError):  # Should raise validation error
            mount.host_path = '/new_host'


class TestExposedPort:
    """Test cases for ExposedPort model."""

    def test_exposed_port_creation(self):
        """Test ExposedPort creation with default port."""
        port = ExposedPort(name='test', description='Test port')
        assert port.name == 'test'
        assert port.description == 'Test port'
        assert port.container_port == 8000

    def test_exposed_port_custom_port(self):
        """Test ExposedPort creation with custom port."""
        port = ExposedPort(name='test', description='Test port', container_port=9000)
        assert port.container_port == 9000

    def test_exposed_port_immutable(self):
        """Test that ExposedPort is immutable."""
        port = ExposedPort(name='test', description='Test port')
        with pytest.raises(ValueError):  # Should raise validation error
            port.name = 'new_name'


class TestDockerSandboxServiceInjector:
    """Test cases for DockerSandboxServiceInjector configuration."""

    def test_default_values(self):
        """Test default configuration values."""
        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        injector = DockerSandboxServiceInjector()
        assert injector.host_port == 3000
        assert injector.container_url_pattern == 'http://localhost:{port}'

    def test_custom_host_port(self):
        """Test custom host_port configuration."""
        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        injector = DockerSandboxServiceInjector(host_port=4000)
        assert injector.host_port == 4000

    def test_custom_container_url_pattern(self):
        """Test custom container_url_pattern configuration."""
        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        injector = DockerSandboxServiceInjector(
            container_url_pattern='http://192.168.1.100:{port}'
        )
        assert injector.container_url_pattern == 'http://192.168.1.100:{port}'

    def test_custom_configuration_combined(self):
        """Test combined custom configuration for remote access."""
        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        injector = DockerSandboxServiceInjector(
            host_port=4000,
            container_url_pattern='http://192.168.1.100:{port}',
        )
        assert injector.host_port == 4000
        assert injector.container_url_pattern == 'http://192.168.1.100:{port}'

    def test_use_host_network_default_value(self):
        """Test that use_host_network field defaults to False."""
        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        injector = DockerSandboxServiceInjector()
        assert injector.use_host_network is False

    def test_use_host_network_can_be_enabled(self):
        """Test that use_host_network field can be set to True."""
        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        injector = DockerSandboxServiceInjector(use_host_network=True)
        assert injector.use_host_network is True

    def test_use_host_network_from_agent_server_env_var(self):
        """Test that AGENT_SERVER_USE_HOST_NETWORK env var enables host network mode."""
        import os
        from unittest.mock import patch

        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        env_vars = {
            'AGENT_SERVER_USE_HOST_NETWORK': 'true',
        }

        with patch.dict(os.environ, env_vars, clear=True):
            injector = DockerSandboxServiceInjector()
            assert injector.use_host_network is True

    def test_use_host_network_env_var_accepts_various_true_values(self):
        """Test that use_host_network accepts various truthy values."""
        import os
        from unittest.mock import patch

        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        for true_value in ['true', 'TRUE', 'True', '1', 'yes', 'YES', 'Yes']:
            env_vars = {'AGENT_SERVER_USE_HOST_NETWORK': true_value}
            with patch.dict(os.environ, env_vars, clear=True):
                injector = DockerSandboxServiceInjector()
                assert injector.use_host_network is True, (
                    f'Failed for value: {true_value}'
                )

    def test_use_host_network_env_var_defaults_to_false(self):
        """Test that unset or empty env var defaults to False."""
        import os
        from unittest.mock import patch

        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        # Empty environment
        with patch.dict(os.environ, {}, clear=True):
            injector = DockerSandboxServiceInjector()
            assert injector.use_host_network is False

        # Empty string
        with patch.dict(os.environ, {'AGENT_SERVER_USE_HOST_NETWORK': ''}, clear=True):
            injector = DockerSandboxServiceInjector()
            assert injector.use_host_network is False

    def test_network_from_env_var(self):
        """SANDBOX_DOCKER_NETWORK sets the network; unset or empty means none."""
        import os
        from unittest.mock import patch

        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        pattern = 'http://localhost:3100/runtime/{sandbox_id}/{port}'
        with patch.dict(
            os.environ, {'SANDBOX_DOCKER_NETWORK': 'openhands_default'}, clear=True
        ):
            injector = DockerSandboxServiceInjector(container_url_pattern=pattern)
            assert injector.network == 'openhands_default'

        with patch.dict(os.environ, {'SANDBOX_DOCKER_NETWORK': ''}, clear=True):
            assert DockerSandboxServiceInjector().network is None

        with patch.dict(os.environ, {}, clear=True):
            assert DockerSandboxServiceInjector().network is None

    def test_internal_url_from_env_var(self):
        """SANDBOX_INTERNAL_URL sets internal_url; unset or empty means none."""
        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        with patch.dict(
            os.environ, {'SANDBOX_INTERNAL_URL': 'http://proxy'}, clear=True
        ):
            assert DockerSandboxServiceInjector().internal_url == 'http://proxy'

        with patch.dict(os.environ, {'SANDBOX_INTERNAL_URL': ''}, clear=True):
            assert DockerSandboxServiceInjector().internal_url is None

        with patch.dict(os.environ, {}, clear=True):
            assert DockerSandboxServiceInjector().internal_url is None

    def test_network_requires_sandbox_id_in_url_pattern(self):
        """Without {sandbox_id}, every sandbox on the network gets the same URLs."""
        from openhands.app_server.sandbox.docker_sandbox_service import (
            DockerSandboxServiceInjector,
        )

        with pytest.raises(ValueError, match='sandbox_id'):
            DockerSandboxServiceInjector(network='openhands_default')

        # Host networking ignores the network, so the default pattern is fine.
        DockerSandboxServiceInjector(network='openhands_default', use_host_network=True)


class TestDockerSandboxServiceInjectorFromEnv:
    """Test cases for DockerSandboxServiceInjector environment variable configuration."""

    def test_config_from_env_with_sandbox_host_port(self):
        """Test that SANDBOX_HOST_PORT environment variable is respected."""
        import os
        from unittest.mock import patch

        env_vars = {
            'SANDBOX_HOST_PORT': '4000',
        }

        with patch.dict(os.environ, env_vars, clear=False):
            # Clear the global config to force reload
            import openhands.app_server.config as config_module
            from openhands.app_server.config import config_from_env

            config_module._global_config = None

            config = config_from_env()
            assert config.sandbox is not None
            assert config.sandbox.host_port == 4000

    def test_config_from_env_with_sandbox_container_url_pattern(self):
        """Test that SANDBOX_CONTAINER_URL_PATTERN environment variable is respected."""
        import os
        from unittest.mock import patch

        env_vars = {
            'SANDBOX_CONTAINER_URL_PATTERN': 'http://192.168.1.100:{port}',
        }

        with patch.dict(os.environ, env_vars, clear=False):
            # Clear the global config to force reload
            import openhands.app_server.config as config_module
            from openhands.app_server.config import config_from_env

            config_module._global_config = None

            config = config_from_env()
            assert config.sandbox is not None
            assert config.sandbox.container_url_pattern == 'http://192.168.1.100:{port}'

    def test_config_from_env_with_both_sandbox_vars(self):
        """Test that both SANDBOX_HOST_PORT and SANDBOX_CONTAINER_URL_PATTERN work together."""
        import os
        from unittest.mock import patch

        env_vars = {
            'SANDBOX_HOST_PORT': '4000',
            'SANDBOX_CONTAINER_URL_PATTERN': 'http://192.168.1.100:{port}',
        }

        with patch.dict(os.environ, env_vars, clear=False):
            # Clear the global config to force reload
            import openhands.app_server.config as config_module
            from openhands.app_server.config import config_from_env

            config_module._global_config = None

            config = config_from_env()
            assert config.sandbox is not None
            assert config.sandbox.host_port == 4000
            assert config.sandbox.container_url_pattern == 'http://192.168.1.100:{port}'


class TestDockerSandboxServiceHostNetwork:
    """Test cases for DockerSandboxService with host network mode."""

    @pytest.fixture
    def service_with_host_network(
        self,
        mock_sandbox_spec_service,
        mock_httpx_client,
        mock_docker_client,
        mock_user_context,
        db_session,
    ):
        """Create DockerSandboxService instance with host network enabled."""
        return DockerSandboxService(
            sandbox_spec_service=mock_sandbox_spec_service,
            user_context=mock_user_context,
            db_session=db_session,
            container_name_prefix='oh-test-',
            host_port=3000,
            container_url_pattern='http://localhost:{port}',
            mounts=[],
            exposed_ports=[
                ExposedPort(
                    name=AGENT_SERVER, description='Agent server', container_port=8000
                ),
                ExposedPort(
                    name=VSCODE, description='VSCode server', container_port=8001
                ),
            ],
            health_check_path='/health',
            httpx_client=mock_httpx_client,
            max_num_sandboxes=3,
            docker_client=mock_docker_client,
            use_host_network=True,
        )

    @pytest.fixture
    def mock_host_network_container(self):
        """Create a mock container running with host network mode."""
        container = MagicMock()
        container.name = 'oh-test-abc123'
        container.status = 'running'
        container.labels = _labels('spec456')
        container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': [
                    'OH_SESSION_API_KEYS_0=session_key_123',
                    'OTHER_VAR=other_value',
                ],
                'WorkingDir': '/workspace',
            },
            'HostConfig': {
                'NetworkMode': 'host',
            },
            'NetworkSettings': {
                'Ports': None,
            },
        }
        return container

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_with_host_network(
        self, mock_urandom, mock_encodebytes, service_with_host_network
    ):
        """Test starting sandbox with host network mode."""
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': [
                    'OH_SESSION_API_KEYS_0=test_session_key',
                    'TEST_VAR=test_value',
                ],
                'WorkingDir': '/workspace',
            },
            'HostConfig': {'NetworkMode': 'host'},
            'NetworkSettings': {'Ports': None},
        }

        service_with_host_network.docker_client.containers.run.return_value = (
            mock_container
        )

        with patch.object(
            service_with_host_network, 'pause_old_sandboxes', return_value=[]
        ):
            result = await service_with_host_network.start_sandbox()

        assert result is not None
        assert result.id == 'oh-test-test_container_id'

        call_args = service_with_host_network.docker_client.containers.run.call_args
        assert call_args[1]['network_mode'] == 'host'
        assert call_args[1]['network'] is None
        assert call_args[1]['ports'] is None
        assert call_args[1]['extra_hosts'] is None

    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_host_network_uses_container_ports(
        self, mock_urandom, mock_encodebytes, service_with_host_network
    ):
        """Test that host network mode uses container ports directly in env vars."""
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=test_session_key'],
                'WorkingDir': '/workspace',
            },
            'HostConfig': {'NetworkMode': 'host'},
            'NetworkSettings': {'Ports': None},
        }

        service_with_host_network.docker_client.containers.run.return_value = (
            mock_container
        )

        with patch.object(
            service_with_host_network, 'pause_old_sandboxes', return_value=[]
        ):
            await service_with_host_network.start_sandbox()

        call_args = service_with_host_network.docker_client.containers.run.call_args
        env_vars = call_args[1]['environment']
        assert env_vars[AGENT_SERVER] == '8000'
        assert env_vars[VSCODE] == '8001'

    async def test_to_sandbox_info_host_network(
        self, service_with_host_network, mock_host_network_container
    ):
        """Test conversion of host network container to SandboxInfo."""
        result = await service_with_host_network._to_sandbox_info(
            _stored('oh-test-abc123'), mock_host_network_container
        )

        assert result is not None
        assert result.id == 'oh-test-abc123'
        assert result.status == SandboxStatus.RUNNING
        assert result.session_api_key == 'session_key_123'
        assert len(result.exposed_urls) == 2

        agent_url = next(url for url in result.exposed_urls if url.name == AGENT_SERVER)
        assert agent_url.url == 'http://localhost:8000'
        assert agent_url.port == 8000

        vscode_url = next(url for url in result.exposed_urls if url.name == VSCODE)
        assert (
            vscode_url.url
            == 'http://localhost:8001/?tkn=session_key_123&folder=/workspace'
        )
        assert vscode_url.port == 8001

    @patch('openhands.app_server.sandbox.docker_sandbox_service._logger')
    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_host_network_warns_multiple_sandboxes(
        self,
        mock_urandom,
        mock_encodebytes,
        mock_logger,
        mock_sandbox_spec_service,
        mock_user_context,
        mock_httpx_client,
        mock_docker_client,
        db_session,
    ):
        """Test that warning is logged when use_host_network=True and max_num_sandboxes > 1."""
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=test_session_key'],
                'WorkingDir': '/workspace',
            },
            'HostConfig': {'NetworkMode': 'host'},
            'NetworkSettings': {'Ports': None},
        }
        mock_docker_client.containers.run.return_value = mock_container

        # Create service with host network AND max_num_sandboxes > 1
        service = DockerSandboxService(
            sandbox_spec_service=mock_sandbox_spec_service,
            user_context=mock_user_context,
            db_session=db_session,
            container_name_prefix='oh-test-',
            host_port=3000,
            container_url_pattern='http://localhost:{port}',
            mounts=[],
            exposed_ports=[
                ExposedPort(
                    name=AGENT_SERVER, description='Agent server', container_port=8000
                ),
            ],
            health_check_path='/health',
            httpx_client=mock_httpx_client,
            max_num_sandboxes=3,  # > 1
            docker_client=mock_docker_client,
            use_host_network=True,
        )

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            await service.start_sandbox()

        # Verify warning was logged about port collision risk
        mock_logger.warning.assert_called_once()
        warning_message = mock_logger.warning.call_args[0][0]
        assert (
            'Host network mode is enabled with max_num_sandboxes > 1' in warning_message
        )
        assert 'port collision' in warning_message.lower()

    @patch('openhands.app_server.sandbox.docker_sandbox_service._logger')
    @patch('openhands.app_server.sandbox.docker_sandbox_service.base62.encodebytes')
    @patch('os.urandom')
    async def test_start_sandbox_host_network_no_warning_single_sandbox(
        self,
        mock_urandom,
        mock_encodebytes,
        mock_logger,
        mock_sandbox_spec_service,
        mock_user_context,
        mock_httpx_client,
        mock_docker_client,
        db_session,
    ):
        """Test that no warning is logged when use_host_network=True and max_num_sandboxes=1."""
        mock_urandom.side_effect = [b'container_id', b'session_key']
        mock_encodebytes.side_effect = ['test_container_id', 'test_session_key']

        mock_container = MagicMock()
        mock_container.name = 'oh-test-test_container_id'
        mock_container.status = 'running'
        mock_container.labels = _labels('test-image:latest')
        mock_container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'Config': {
                'Env': ['OH_SESSION_API_KEYS_0=test_session_key'],
                'WorkingDir': '/workspace',
            },
            'HostConfig': {'NetworkMode': 'host'},
            'NetworkSettings': {'Ports': None},
        }
        mock_docker_client.containers.run.return_value = mock_container

        # Create service with host network AND max_num_sandboxes = 1
        service = DockerSandboxService(
            sandbox_spec_service=mock_sandbox_spec_service,
            user_context=mock_user_context,
            db_session=db_session,
            container_name_prefix='oh-test-',
            host_port=3000,
            container_url_pattern='http://localhost:{port}',
            mounts=[],
            exposed_ports=[
                ExposedPort(
                    name=AGENT_SERVER, description='Agent server', container_port=8000
                ),
            ],
            health_check_path='/health',
            httpx_client=mock_httpx_client,
            max_num_sandboxes=1,  # = 1, no warning expected
            docker_client=mock_docker_client,
            use_host_network=True,
        )

        with patch.object(service, 'pause_old_sandboxes', return_value=[]):
            await service.start_sandbox()

        # Verify no warning was logged about port collision
        mock_logger.warning.assert_not_called()

    @patch('openhands.app_server.sandbox.docker_sandbox_service.utc_now')
    async def test_to_checked_sandbox_info_uses_container_started_at(
        self, mock_utc_now, service
    ):
        """Test that health check uses container's StartedAt for grace period calculation instead of sandbox created_at.

        This tests the fix for the bug where resuming a stopped container incorrectly
        marked the sandbox as ERROR instead of STARTING because it was using
        sandbox_info.created_at (when the sandbox record was created) instead of
        the actual container start time.
        """
        # Setup - create a fresh container with State that includes StartedAt
        container = MagicMock()
        container.name = 'oh-test-abc123'
        container.status = 'running'
        container.labels = _labels('spec456')
        now = datetime(2024, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        mock_utc_now.return_value = now

        # Container started 4 seconds ago (within 15s grace period)
        container_started_within_grace_period = datetime(
            2024, 1, 15, 11, 59, 56, tzinfo=timezone.utc
        )
        # Sandbox was created 5 days ago (way outside grace period)
        sandbox_created_long_ago = datetime(2024, 1, 10, 10, 0, 0, tzinfo=timezone.utc)

        container.attrs = {
            'Created': '2024-01-15T10:30:00.000000000Z',
            'State': {'StartedAt': container_started_within_grace_period.isoformat()},
            'Config': {
                'Env': [
                    'OH_SESSION_API_KEYS_0=session_key_123',
                    'OTHER_VAR=other_value',
                ],
                'WorkingDir': '/workspace',
            },
            'NetworkSettings': {
                'Ports': {
                    '8000/tcp': [{'HostPort': '12345'}],
                    '8001/tcp': [{'HostPort': '12346'}],
                }
            },
        }

        # The row was written 5 days ago, so only the container's own start
        # time keeps this inside the grace period.
        stored_sandbox = _stored('oh-test-abc123', created_at=sandbox_created_long_ago)

        # Health check fails but container was started recently (within 15s grace period)
        service.httpx_client.get.side_effect = httpx.HTTPError('Health check failed')

        result = await service._to_checked_sandbox_info(stored_sandbox, container)

        # Verify - should be STARTING because container started within grace period
        assert result is not None
        assert result.status == SandboxStatus.STARTING


@pytest.mark.asyncio
async def test_start_persists_credential_organization(service, db_session):
    from uuid import uuid4

    org_id = uuid4()
    service.user_context.get_effective_org_id = AsyncMock(return_value=org_id)
    with patch.object(service, 'pause_old_sandboxes', return_value=[]):
        # Reuse the module's fake container with the name the service generates.
        container = service.docker_client.containers.run.return_value
        container.status = 'running'
        container.attrs = {'Config': {'Env': []}, 'NetworkSettings': {'Ports': {}}}
        sandbox = await service.start_sandbox(sandbox_id='org-binding')
    stored = await db_session.get(StoredSandbox, sandbox.id)
    assert stored.credential_org_id == org_id
    assert sandbox.credential_org_id == org_id


@pytest.mark.asyncio
async def test_start_records_what_started_the_sandbox(service, db_session):
    with patch.object(service, 'pause_old_sandboxes', return_value=[]):
        container = service.docker_client.containers.run.return_value
        container.status = 'running'
        container.attrs = {'Config': {'Env': []}, 'NetworkSettings': {'Ports': {}}}
        sandbox = await service.start_sandbox(
            sandbox_id='started-by', started_by=SandboxStartedBy.APP_CONVERSATION
        )
    stored = await db_session.get(StoredSandbox, sandbox.id)
    assert stored.started_by == 'APP_CONVERSATION'
    assert sandbox.started_by is SandboxStartedBy.APP_CONVERSATION


@pytest.mark.asyncio
async def test_start_records_the_agent_profile_the_sandbox_was_started_with(
    service, db_session
):
    # Arrange
    with patch.object(service, 'pause_old_sandboxes', return_value=[]):
        container = service.docker_client.containers.run.return_value
        container.status = 'running'
        container.attrs = {'Config': {'Env': []}, 'NetworkSettings': {'Ports': {}}}

        # Act
        sandbox = await service.start_sandbox(
            sandbox_id='with-profile',
            profile_sandbox=AgentProfileSandboxSpec(
                spec_id=None, profile_id='profile-1'
            ),
        )

    # Assert
    stored = await db_session.get(StoredSandbox, sandbox.id)
    assert stored.agent_profile_id == 'profile-1'
    assert sandbox.agent_profile_id == 'profile-1'


@pytest.mark.asyncio
async def test_start_defaults_to_started_through_the_sandbox_api(service, db_session):
    """The public start endpoint passes nothing, so its sandboxes are recorded
    as started through the sandbox API and are never grouped into."""
    with patch.object(service, 'pause_old_sandboxes', return_value=[]):
        container = service.docker_client.containers.run.return_value
        container.status = 'running'
        container.attrs = {'Config': {'Env': []}, 'NetworkSettings': {'Ports': {}}}
        sandbox = await service.start_sandbox(sandbox_id='api-started')
    stored = await db_session.get(StoredSandbox, sandbox.id)
    assert stored.started_by == 'SANDBOX_API'
    assert sandbox.started_by is SandboxStartedBy.SANDBOX_API


@pytest.mark.asyncio
async def test_start_sends_the_org_tracing_backend(service, create_org):
    config = OtlpObservabilityBackend(endpoint='https://otel.acme.example')
    org = create_org(observability_config=dump_org_observability(config))
    service.user_context.get_effective_org_id = AsyncMock(return_value=org.id)
    with patch.object(service, 'pause_old_sandboxes', return_value=[]):
        container = service.docker_client.containers.run.return_value
        container.status = 'running'
        container.attrs = {'Config': {'Env': []}, 'NetworkSettings': {'Ports': {}}}
        await service.start_sandbox(sandbox_id='org-tracing')
    environment = service.docker_client.containers.run.call_args[1]['environment']
    assert environment['OTEL_EXPORTER_OTLP_TRACES_ENDPOINT'] == config.endpoint
    assert environment['LMNR_PROJECT_API_KEY'] == ''
