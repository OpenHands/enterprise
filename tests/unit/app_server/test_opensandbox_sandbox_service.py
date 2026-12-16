"""Tests for OpenSandboxSandboxService.

The OpenSandbox SDK is mocked; the agent server is a fake that records the
requests the service makes to it.
"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from opensandbox.exceptions import SandboxApiException
from opensandbox.models.sandboxes import SandboxState
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.config import config_from_env, get_global_config
from openhands.app_server.errors import SandboxDeleteRetryError, SandboxError
from openhands.app_server.sandbox import opensandbox_sandbox_service, session_auth
from openhands.app_server.sandbox.docker_sandbox_spec_service import (
    DockerSandboxSpecServiceInjector,
)
from openhands.app_server.sandbox.e2b_sandbox_spec_service import (
    E2BSandboxSpecServiceInjector,
)
from openhands.app_server.sandbox.managed_sandbox_service import ProviderOutcome
from openhands.app_server.sandbox.opensandbox_api import (
    MANAGED_METADATA_KEY,
    OpenSandboxApi,
)
from openhands.app_server.sandbox.opensandbox_sandbox_service import (
    CREATED_BY_USER_ID_METADATA_KEY,
    OpenSandboxSandboxService,
    OpenSandboxSandboxServiceInjector,
)
from openhands.app_server.sandbox.opensandbox_sandbox_spec_service import (
    OpenSandboxRuntime,
    OpenSandboxSandboxSpecInfo,
    OpenSandboxSandboxSpecServiceInjector,
)
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_jwt import mint_agent_token
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    VSCODE,
    SandboxRecord,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_spec_models import AgentProfileSandboxSpec
from openhands.app_server.sandbox.sandbox_spec_service import get_agent_server_image
from openhands.app_server.sandbox.sandbox_store import (
    OPENSANDBOX_BACKEND,
    StoredSandbox,
    hash_callback_key,
    hash_session_api_key,
)
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.utils.encryption_key import EncryptionKey

TEMPLATE = 'tpl_1234'
IMAGE = 'registry.example.com/agent-server:1'
OWNER_ID = 'user-1'
SANDBOX_ID = 'fsb-0b9e2d43-5d1c-4f43-9a4f-2f8b1c0a7e11'
DOMAIN = 'sbx.example.com'
WEB_URL = 'https://app.example.com'
WEBHOOK_URL = 'http://app.internal:3000'
SESSION_API_KEY = 'the-session-key'
LOCAL_URL_PATTERN = 'http://localhost:9043/runtime/sandbox-{sandbox_id}/{port}'
CREATED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def _info(state: str = SandboxState.RUNNING, sandbox_id: str = SANDBOX_ID):
    return SimpleNamespace(id=sandbox_id, status=SimpleNamespace(state=state))


def _not_found() -> SandboxApiException:
    return SandboxApiException('not found', status_code=404)


def _response(status_code: int = 200, payload: dict | None = None) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.text = str(payload)
    response.json.return_value = payload or {}
    return response


class FakeAgentServer:
    def __init__(self, init_post_status: int = 200):
        self.init_post_status = init_post_status
        self.posts: list[tuple[str, dict, dict]] = []

    async def get(self, url: str, **kwargs):
        assert url.endswith('/api/init'), url
        return _response(200, {'state': 'dormant'})

    async def post(self, url: str, **kwargs):
        # The check that init needs a credential. Its body is not a valid init.
        if kwargs['json'] == []:
            return _response(401)
        self.posts.append((url, kwargs['json'], kwargs.get('headers') or {}))
        return _response(self.init_post_status, {'state': 'ready'})


def _user_context(user_id: str | None = OWNER_ID) -> AsyncMock:
    context = AsyncMock(spec=UserContext)
    context.get_user_id.return_value = user_id
    # An ordinary launch: no Agent Profile assigns a sandbox spec.
    context.get_agent_profile_sandbox_spec_id.return_value = None
    return context


def _service(
    db_session, httpx_client=None, runtime=OpenSandboxRuntime.FAST_SANDBOX, **fields
):
    spec = OpenSandboxSandboxSpecInfo(
        id='default',
        image=IMAGE,
        template_id=TEMPLATE,
        command=None,
        working_dir='/workspace/project',
    )
    return OpenSandboxSandboxService(
        sandbox_spec_service=PresetSandboxSpecService(specs=[spec]),
        user_context=_user_context(),
        httpx_client=httpx_client or FakeAgentServer(),
        db_session=db_session,
        max_num_sandboxes=10,
        api=OpenSandboxApi('osb-server:80', 'http', 'osb-key'),
        sandbox_url_pattern=fields.get(
            'sandbox_url_pattern', f'https://{{sandbox_id}}-{{port}}.{DOMAIN}'
        ),
        runtime=runtime,
        timeout_seconds=3600,
        ready_timeout_seconds=5,
        init_timeout_seconds=5,
        init_poll_interval=0,
        resume_timeout_seconds=1,
        jwt_service=JwtService(keys=[EncryptionKey(key=SecretStr('app-secret'))]),
        web_url=WEB_URL,
        sandbox_web_url=WEBHOOK_URL,
    )


def _stored(session_api_key: str | None = SESSION_API_KEY) -> StoredSandbox:
    return StoredSandbox(
        id=SANDBOX_ID,
        backend=OPENSANDBOX_BACKEND,
        created_by_user_id=OWNER_ID,
        sandbox_spec_id='default',
        session_api_key_hash=(
            hash_session_api_key(session_api_key) if session_api_key else None
        ),
        session_api_key=SecretStr(session_api_key) if session_api_key else None,
        created_at=CREATED_AT,
    )


@pytest.fixture
async def db_session(async_session_maker):
    async with async_session_maker() as session:
        yield session


@pytest.fixture
def manager():
    mock = MagicMock()
    mock.get_sandbox_info = AsyncMock(return_value=_info())
    mock.list_sandbox_infos = AsyncMock(
        return_value=SimpleNamespace(
            sandbox_infos=[_info()],
            pagination=SimpleNamespace(has_next_page=False),
        )
    )
    mock.pause_sandbox = AsyncMock()
    mock.resume_sandbox = AsyncMock()
    mock.kill_sandbox = AsyncMock()

    @asynccontextmanager
    async def _manager(self):
        yield mock

    with patch.object(OpenSandboxApi, 'manager', _manager):
        yield mock


@pytest.fixture
def sdk():
    sandbox = SimpleNamespace(id=SANDBOX_ID, close=AsyncMock())
    mock = MagicMock()
    mock.create_from_template = AsyncMock(return_value=sandbox)
    with patch.object(opensandbox_sandbox_service, 'Sandbox', mock):
        yield mock


class TestStartSandbox:
    @pytest.mark.asyncio
    async def test_restores_template_and_inits_agent_server(
        self, sdk, manager, db_session
    ):
        agent_server = FakeAgentServer()
        sandbox = await _service(db_session, agent_server).start_sandbox()

        args = sdk.create_from_template.await_args
        assert args.args == (TEMPLATE,)
        assert args.kwargs['metadata'] == {
            MANAGED_METADATA_KEY: 'true',
            CREATED_BY_USER_ID_METADATA_KEY: OWNER_ID,
        }
        assert sandbox.id == SANDBOX_ID
        assert sandbox.status == SandboxStatus.RUNNING
        urls = {url.name: url.url for url in sandbox.exposed_urls}
        assert urls[AGENT_SERVER] == f'https://{SANDBOX_ID}-8000.{DOMAIN}'
        assert urls[VSCODE].startswith(f'https://{SANDBOX_ID}-8001.{DOMAIN}/?tkn=')

        url, body, headers = agent_server.posts[0]
        assert url == f'https://{SANDBOX_ID}-8000.{DOMAIN}/api/init'
        assert headers['Authorization'].startswith('Bearer ')
        assert body['session_api_keys'] == [sandbox.session_api_key]
        [webhook] = body['webhooks']
        assert webhook['base_url'] == f'{WEBHOOK_URL}/api/v1/webhooks'
        callback_key = webhook['headers']['X-Callback-Key']
        assert callback_key != sandbox.session_api_key
        assert webhook['flush_delay'] == 1.0
        assert body['allow_cors_origins'] == [WEB_URL]

        row = (await db_session.execute(select(StoredSandbox))).scalar_one()
        assert row.backend == OPENSANDBOX_BACKEND
        assert (row.sandbox_spec_id, row.sandbox_image) == ('default', IMAGE)
        assert row.session_api_key.get_secret_value() == sandbox.session_api_key
        assert row.callback_key_hash == hash_callback_key(callback_key)

    @pytest.mark.asyncio
    async def test_records_the_access_level_of_the_agent_profile(
        self, sdk, manager, db_session
    ):
        service = _service(db_session)

        started = await service.start_sandbox(
            profile_sandbox=AgentProfileSandboxSpec(
                profile_id='profile-1', spec_id=None, permission_level='read_only'
            )
        )

        assert started.sandbox_permission_level == 'read_only'
        found = await service.get_sandbox(SANDBOX_ID)
        assert found and found.sandbox_permission_level == 'read_only'

    @pytest.mark.asyncio
    async def test_no_webhook_key_without_an_app_url(self, sdk, manager, db_session):
        agent_server = FakeAgentServer()
        service = _service(db_session, agent_server)
        service.web_url = service.sandbox_web_url = None

        await service.start_sandbox()

        assert 'webhooks' not in agent_server.posts[0][1]
        row = (await db_session.execute(select(StoredSandbox))).scalar_one()
        assert row.callback_key_hash is None

    @pytest.mark.asyncio
    async def test_kills_sandbox_when_init_fails(self, sdk, manager, db_session):
        service = _service(db_session, FakeAgentServer(init_post_status=401))

        with pytest.raises(SandboxError, match='default'):
            await service.start_sandbox()

        manager.kill_sandbox.assert_awaited_once_with(SANDBOX_ID)

    @pytest.mark.asyncio
    async def test_a_spec_without_a_template_starts_nothing(
        self, sdk, manager, db_session
    ):
        service = _service(db_session)
        service.sandbox_spec_service.specs[0].template_id = None

        with pytest.raises(SandboxError, match='no template yet') as raised:
            await service.start_sandbox()

        assert raised.value.status_code == 503
        sdk.create_from_template.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_waits_for_a_free_slot(self, sdk, manager, db_session):
        sdk.create_from_template.side_effect = [
            SandboxApiException('busy', status_code=429),
            SimpleNamespace(id=SANDBOX_ID, close=AsyncMock()),
        ]

        with patch('asyncio.sleep', AsyncMock()):
            sandbox = await _service(db_session).start_sandbox()

        assert sandbox.id == SANDBOX_ID
        assert sdk.create_from_template.await_count == 2

    @pytest.mark.asyncio
    async def test_other_create_errors_are_not_retried(self, sdk, manager, db_session):
        sdk.create_from_template.side_effect = SandboxApiException(
            'no such template', status_code=404
        )

        with pytest.raises(SandboxError, match='no such template'):
            await _service(db_session).start_sandbox()

        assert sdk.create_from_template.await_count == 1


class TestDockerRuntime:
    """The local trial mode: containers from an image, behind a path-based proxy."""

    @pytest.fixture(autouse=True)
    def global_config(self):
        injector = OpenSandboxSandboxServiceInjector(
            runtime=OpenSandboxRuntime.DOCKER,
            sandbox_url_pattern=LOCAL_URL_PATTERN,
            sandbox_internal_url='http://proxy',
        )
        config = SimpleNamespace(
            sandbox_providers=[injector], jwt=get_global_config().jwt
        )
        with patch(
            'openhands.app_server.config.get_global_config', return_value=config
        ):
            yield

    @pytest.mark.asyncio
    async def test_starts_a_container_that_accepts_only_this_app(
        self, sdk, manager, db_session
    ):
        sdk.create = sdk.create_from_template
        agent_server = FakeAgentServer()
        service = _service(
            db_session,
            agent_server,
            OpenSandboxRuntime.DOCKER,
            sandbox_url_pattern=LOCAL_URL_PATTERN,
        )

        sandbox = await service.start_sandbox()

        created = sdk.create.await_args.kwargs
        assert created['env']['OH_DEFERRED_INIT'] == '1'
        assert created['env']['OH_AUTH_PUBLIC_KEYS_0_KID']
        # VS Code builds its URLs from the path the browser uses.
        assert (
            'OH_VSCODE_BASE_PATH="/runtime/sandbox-$OPENSANDBOX_ID/8001"'
            in created['entrypoint'][-1]
        )
        # Browsers get the public address, and the app uses its own.
        urls = {url.name: url.url for url in sandbox.exposed_urls}
        assert urls[AGENT_SERVER] == LOCAL_URL_PATTERN.format(
            sandbox_id=SANDBOX_ID, port=8000
        )
        url, body, _ = agent_server.posts[0]
        assert url == f'http://proxy/runtime/sandbox-{SANDBOX_ID}/8000/api/init'
        assert body['conversations_path'].startswith('/home/openhands/')

    @pytest.mark.asyncio
    async def test_the_spec_is_the_agent_server_image(self, monkeypatch):
        monkeypatch.setenv('OPENSANDBOX_RUNTIME', 'docker')
        injector = OpenSandboxSandboxSpecServiceInjector()

        async with injector.context(InjectorState()) as specs:
            spec = await specs.get_default_sandbox_spec()
        assert spec.id == get_agent_server_image()
        with patch.object(
            DockerSandboxSpecServiceInjector, 'pull_spec_if_missing', AsyncMock()
        ) as pull:
            await injector.prepare()
        assert pull.await_args.args[0].id == spec.id

    def test_refuses_an_unknown_runtime(self, monkeypatch):
        monkeypatch.setenv('OPENSANDBOX_RUNTIME', 'kata')

        with pytest.raises(ValueError, match='kata'):
            OpenSandboxSandboxServiceInjector()


class TestConfig:
    @pytest.fixture(autouse=True)
    def env(self, monkeypatch):
        monkeypatch.delenv('OH_SANDBOX_KIND', raising=False)
        monkeypatch.setenv('RUNTIME', 'opensandbox')
        monkeypatch.setenv('OPENSANDBOX_TEMPLATE_PUBLISH', 'oci://registry/templates')

    def test_refuses_the_specs_of_another_runtime(self, monkeypatch):
        assert isinstance(
            config_from_env().sandbox_spec, OpenSandboxSandboxSpecServiceInjector
        )
        monkeypatch.setenv(
            'OH_SANDBOX_SPEC_KIND',
            f'{E2BSandboxSpecServiceInjector.__module__}.E2BSandboxSpecServiceInjector',
        )

        with pytest.raises(ValueError, match='Unset OH_SANDBOX_SPEC_KIND'):
            config_from_env()

    def test_needs_a_place_for_the_templates(self, monkeypatch):
        monkeypatch.setenv('OPENSANDBOX_TEMPLATE_PUBLISH', 'registry/templates')

        with pytest.raises(ValueError, match='OPENSANDBOX_TEMPLATE_PUBLISH'):
            config_from_env()


class TestReads:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('state', 'status'),
        [
            (SandboxState.RUNNING, SandboxStatus.RUNNING),
            (SandboxState.PAUSED, SandboxStatus.PAUSED),
            (SandboxState.PENDING, SandboxStatus.STARTING),
            ('Resuming', SandboxStatus.STARTING),
            (SandboxState.FAILED, SandboxStatus.ERROR),
            (SandboxState.TERMINATED, SandboxStatus.MISSING),
        ],
    )
    async def test_status_mapping(self, manager, db_session, state, status):
        db_session.add(_stored())
        await db_session.flush()
        manager.get_sandbox_info.return_value = _info(state)

        sandbox = await _service(db_session).get_sandbox(SANDBOX_ID)

        assert sandbox.status == status
        assert (sandbox.exposed_urls is not None) == (status == SandboxStatus.RUNNING)

    @pytest.mark.asyncio
    async def test_unknown_sandbox_is_missing(self, manager, db_session):
        db_session.add(_stored())
        await db_session.flush()
        manager.get_sandbox_info.side_effect = _not_found()

        sandbox = await _service(db_session).get_sandbox(SANDBOX_ID)

        assert sandbox.status == SandboxStatus.MISSING

    @pytest.mark.asyncio
    async def test_search_reads_live_state_by_owner(self, manager, db_session):
        db_session.add(_stored())
        await db_session.flush()

        page = await _service(db_session).search_sandboxes()

        assert [s.status for s in page.items] == [SandboxStatus.RUNNING]
        sandbox_filter = manager.list_sandbox_infos.await_args.args[0]
        assert sandbox_filter.metadata == {
            MANAGED_METADATA_KEY: 'true',
            CREATED_BY_USER_ID_METADATA_KEY: OWNER_ID,
        }


class TestRecords:
    """What the agent token and the webhooks are checked against."""

    @pytest.mark.asyncio
    async def test_found_by_id_and_by_either_key(self, manager, db_session):
        row = _stored()
        row.callback_key_hash = hash_callback_key('the-callback-key')
        row.sandbox_permission_level = 'read_only'
        db_session.add(row)
        await db_session.flush()
        service = _service(db_session)

        by_id = await service.get_sandbox_record(SANDBOX_ID)

        assert by_id == SandboxRecord(
            id=SANDBOX_ID,
            created_by_user_id=OWNER_ID,
            has_callback_key=True,
            sandbox_permission_level='read_only',
            session_api_key_hash=hash_session_api_key(SESSION_API_KEY),
        )
        assert by_id == await service.get_sandbox_record_by_callback_key(
            'the-callback-key'
        )
        assert by_id == await service.get_sandbox_record_by_session_api_key(
            SESSION_API_KEY
        )
        # Neither key works in place of the other.
        assert await service.get_sandbox_record_by_callback_key(SESSION_API_KEY) is None
        assert (
            await service.get_sandbox_record_by_session_api_key('the-callback-key')
            is None
        )
        manager.get_sandbox_info.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_agent_token_works_only_while_the_sandbox_runs(
        self, manager, db_session
    ):
        db_session.add(_stored())
        await db_session.flush()
        service = _service(db_session)
        token = mint_agent_token(
            service.jwt_service,
            sandbox_id=SANDBOX_ID,
            user_id=OWNER_ID,
            org_id=None,
            level=None,
            session_api_key=SESSION_API_KEY,
        )

        @asynccontextmanager
        async def provide(value):
            yield value

        with (
            patch.object(
                session_auth, 'get_sandbox_service', lambda state: provide(service)
            ),
            patch.object(
                session_auth,
                'get_jwt_service',
                lambda state: provide(service.jwt_service),
            ),
        ):
            claims, _ = await session_auth.validate_agent_jwt(token)
            assert claims.sandbox_id == SANDBOX_ID

            assert await service.pause_sandbox(SANDBOX_ID)
            with pytest.raises(HTTPException) as refused:
                await session_auth.validate_agent_jwt(token)
            assert refused.value.status_code == 401

            manager.get_sandbox_info.side_effect = [
                _info(SandboxState.PAUSED),
                _info(SandboxState.RUNNING),
            ]
            assert await service.resume_sandbox(SANDBOX_ID)
            await session_auth.validate_agent_jwt(token)


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_pause_running(self, manager, db_session):
        outcome = await _service(db_session)._pause_at_provider(_stored())

        assert outcome == ProviderOutcome.CHANGED
        manager.pause_sandbox.assert_awaited_once_with(SANDBOX_ID)

    @pytest.mark.asyncio
    async def test_pause_paused_is_done(self, manager, db_session):
        manager.get_sandbox_info.return_value = _info(SandboxState.PAUSED)

        outcome = await _service(db_session)._pause_at_provider(_stored())

        assert outcome == ProviderOutcome.ALREADY_DONE
        manager.pause_sandbox.assert_not_called()

    @pytest.mark.asyncio
    async def test_resume_waits_for_running(self, manager, db_session):
        manager.get_sandbox_info.side_effect = [
            _info(SandboxState.PAUSED),
            _info(SandboxState.PENDING),
            _info(SandboxState.RUNNING),
        ]

        outcome = await _service(db_session)._resume_at_provider(_stored())

        assert outcome == ProviderOutcome.CHANGED
        manager.resume_sandbox.assert_awaited_once_with(SANDBOX_ID)

    @pytest.mark.asyncio
    async def test_resume_retries_while_busy(self, manager, db_session):
        manager.get_sandbox_info.side_effect = [
            _info(SandboxState.PAUSED),
            _info(SandboxState.RUNNING),
        ]
        manager.resume_sandbox.side_effect = [
            SandboxApiException('busy', status_code=429),
            None,
        ]

        with patch('asyncio.sleep', AsyncMock()):
            outcome = await _service(db_session)._resume_at_provider(_stored())

        assert outcome == ProviderOutcome.CHANGED
        assert manager.resume_sandbox.await_count == 2

    @pytest.mark.asyncio
    async def test_resume_gone_fails(self, manager, db_session):
        manager.get_sandbox_info.side_effect = _not_found()

        outcome = await _service(db_session)._resume_at_provider(_stored())

        assert outcome == ProviderOutcome.FAILED

    @pytest.mark.asyncio
    async def test_delete_gone_is_done(self, manager, db_session):
        manager.kill_sandbox.side_effect = _not_found()

        await _service(db_session)._delete_at_provider(_stored())

    @pytest.mark.asyncio
    async def test_delete_error_asks_for_retry(self, manager, db_session):
        manager.kill_sandbox.side_effect = SandboxApiException('boom', status_code=500)

        with pytest.raises(SandboxDeleteRetryError):
            await _service(db_session)._delete_at_provider(_stored())
