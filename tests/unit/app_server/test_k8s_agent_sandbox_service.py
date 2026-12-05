"""Tests for K8sAgentSandboxService.

The agent-sandbox client is replaced by an in-memory fake that plays the
controller; the agent server by a fake that records the requests the service
makes to it. The client itself runs against the real SDK, with the SDK's
Kubernetes calls mocked. Focus areas:
- claims on the warm pool, and the sandbox table as the store for ownership
- user scoping, including cross user isolation and the admin (no user id) case
- the /api/init handshake, on start and again on resume
- status mapping from the claim's Ready condition, including MISSING
- VSCode URLs under the router path
- the SDK calls, and the Kubernetes API error mapping
"""

import copy
import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import httpx
import pytest
from k8s_agent_sandbox import AsyncSandboxClient
from k8s_agent_sandbox.exceptions import (
    SandboxClaimFailedError,
    SandboxWarmPoolNotFoundError,
)
from k8s_agent_sandbox.models import SandboxInClusterConnectionConfig
from kubernetes_asyncio.client import ApiException
from kubernetes_asyncio.config import ConfigException
from pydantic import SecretStr
from sqlalchemy import select

from openhands.agent_server.init_router import InitRequest
from openhands.app_server.errors import (
    AuthError,
    SandboxDeleteRetryError,
    SandboxError,
)
from openhands.app_server.sandbox import k8s_agent_sandbox_service
from openhands.app_server.sandbox.k8s_agent_sandbox_service import (
    MANAGED_LABEL,
    OWNER_LABEL,
    WORKER_1_PORT,
    WORKER_2_PORT,
    AgentSandboxClient,
    K8sAgentSandboxService,
    owner_label_value,
)
from openhands.app_server.sandbox.k8s_agent_sandbox_spec_service import (
    K8sAgentSandboxSpecInfo,
)
from openhands.app_server.sandbox.lifecycle.settings import SandboxLifecycleSettings
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    VSCODE,
    WORKER_1,
    WORKER_2,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_store import (
    K8S_AGENT_SANDBOX_BACKEND,
    LifecycleState,
    StoredSandbox,
    hash_session_api_key,
)
from openhands.app_server.user.specifiy_user_context import ADMIN
from openhands.app_server.user.user_context import UserContext

NAMESPACE = 'openhands-sandboxes'
POOL = 'openhands-agent-server'
INIT_API_KEY = 'template-init-key'
ROUTER_URL = 'https://app.example.com/sandbox-router'
WEB_URL = 'https://app.example.com'
OWNER_ID = 'user-1'
OTHER_USER_ID = 'user-2'
CLAIM_NAME = 'sandbox-claim-1a2b3c4d'
SANDBOX_NAME = 'openhands-agent-server-abcde'
AGENT_SERVER_URL = f'{ROUTER_URL}/{NAMESPACE}/{SANDBOX_NAME}/8000'
CREATED_AT = datetime(2026, 1, 1, tzinfo=UTC)
SESSION_API_KEY = 'the-session-key'
CLAIM_TIMEOUT = 5


def _vscode_url(session_api_key: str) -> str:
    return (
        f'{ROUTER_URL}/{NAMESPACE}/{SANDBOX_NAME}/8001/?tkn={session_api_key}'
        '&folder=/workspace/project'
    )


VSCODE_URL = _vscode_url(SESSION_API_KEY)

READY = {'type': 'Ready', 'status': 'True', 'reason': 'DependenciesReady'}
SUSPENDED = {'type': 'Ready', 'status': 'False', 'reason': 'SandboxSuspended'}
BOOTING = {'type': 'Ready', 'status': 'False', 'reason': 'DependenciesNotReady'}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeAgentSandbox:
    """AgentSandboxClient stand in that plays the agent-sandbox controller.

    A claim adopts a ready warm sandbox at once, unless ``claim_error`` says
    why the SDK gave up instead.
    """

    namespace = NAMESPACE

    def __init__(self):
        self.claims: dict[str, dict] = {}
        self.sandboxes: set[str] = set()
        self.claimed: list[dict] = []
        self.reads: list[str] = []
        self.deleted: list[str] = []
        self.modes: list[tuple[str, str]] = []
        self.waits: list[tuple[str, int]] = []
        self.claim_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.wait_error: Exception | None = None

    def add_claim(
        self,
        name: str = CLAIM_NAME,
        ready: dict | None = READY,
        sandbox_name: str | None = SANDBOX_NAME,
    ) -> dict:
        status: dict = {'conditions': [ready] if ready else []}
        if sandbox_name:
            status['sandbox'] = {'name': sandbox_name}
            self.sandboxes.add(sandbox_name)
        claim = {
            'metadata': {'name': name},
            'spec': {'warmPoolRef': {'name': POOL}},
            'status': status,
        }
        self.claims[name] = claim
        return claim

    def _set_ready(self, sandbox_name: str, ready: dict) -> None:
        for claim in self.claims.values():
            if claim['status'].get('sandbox', {}).get('name') == sandbox_name:
                claim['status']['conditions'] = [ready]

    async def claim(
        self, warm_pool: str, labels: dict[str, str], timeout: int
    ) -> tuple[str, str]:
        name = f'sandbox-claim-{uuid.uuid4().hex[:8]}'
        self.claimed.append(
            {'name': name, 'warm_pool': warm_pool, 'labels': labels, 'timeout': timeout}
        )
        if self.claim_error:
            raise self.claim_error
        self.add_claim(name)
        return name, SANDBOX_NAME

    async def get_claim(self, name: str) -> dict | None:
        self.reads.append(name)
        return copy.deepcopy(self.claims.get(name))

    async def delete_claim(self, name: str) -> None:
        if self.delete_error:
            raise self.delete_error
        self.deleted.append(name)
        self.claims.pop(name, None)

    async def wait_for_sandbox(self, name: str, timeout: int) -> None:
        self.waits.append((name, timeout))
        if self.wait_error:
            raise self.wait_error
        self._set_ready(name, READY)

    async def set_operating_mode(self, name: str, mode: str) -> bool:
        """Apply the mode. A resumed sandbox is ready once it is waited for."""
        if name not in self.sandboxes:
            return False
        self.modes.append((name, mode))
        self._set_ready(name, SUSPENDED if mode == 'Suspended' else BOOTING)
        return True


def _response(status_code: int = 200, payload: dict | None = None) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.text = str(payload)
    response.json.return_value = payload if payload is not None else {}
    if status_code >= 400:
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            'error', request=MagicMock(), response=MagicMock()
        )
    return response


class FakeAgentServer:
    """httpx.AsyncClient stand in that answers the agent server's routes."""

    def __init__(
        self,
        init_get_responses: list | None = None,
        init_state: str = 'dormant',
        init_post_status: int = 200,
    ):
        self.init_get_responses = init_get_responses or []
        self.init_state = init_state
        self.init_post_status = init_post_status
        self.init_get_urls: list[str] = []
        self.init_post_urls: list[str] = []
        self.init_post_bodies: list[dict] = []
        self.init_post_headers: list[dict] = []

    async def get(self, url: str, **kwargs):
        assert url.endswith('/api/init'), f'unexpected GET {url}'
        self.init_get_urls.append(url)
        if self.init_get_responses:
            result = self.init_get_responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return _response(200, {'state': self.init_state, 'error': None})

    async def post(self, url: str, **kwargs):
        assert url.endswith('/api/init'), f'unexpected POST {url}'
        self.init_post_urls.append(url)
        self.init_post_bodies.append(kwargs['json'])
        self.init_post_headers.append(kwargs.get('headers') or {})
        return _response(self.init_post_status, {'state': 'ready'})


def _stored(
    sandbox_id: str = CLAIM_NAME,
    created_by_user_id: str | None = OWNER_ID,
    session_api_key: str | None = SESSION_API_KEY,
) -> StoredSandbox:
    """The sandbox table row start_sandbox writes for a claim."""
    return StoredSandbox(
        id=sandbox_id,
        backend=K8S_AGENT_SANDBOX_BACKEND,
        created_by_user_id=created_by_user_id,
        sandbox_spec_id=POOL,
        session_api_key_hash=(
            hash_session_api_key(session_api_key) if session_api_key else None
        ),
        session_api_key=SecretStr(session_api_key) if session_api_key else None,
        created_at=CREATED_AT,
    )


async def _row_exists(db_session, sandbox_id: str) -> bool:
    await db_session.flush()
    result = await db_session.execute(
        select(StoredSandbox.id).where(StoredSandbox.id == sandbox_id)
    )
    return result.scalar_one_or_none() is not None


def _user_context(user_id: str | None) -> AsyncMock:
    context = AsyncMock(spec=UserContext)
    context.get_user_id.return_value = user_id
    context.get_agent_profile_sandbox_spec_id.return_value = None
    return context


def _service(
    db_session,
    k8s: FakeAgentSandbox,
    user_id: str | None = OWNER_ID,
    user_context: UserContext | None = None,
    httpx_client=None,
    init_api_key: str | None = INIT_API_KEY,
    router_url: str = ROUTER_URL,
    web_url: str | None = WEB_URL,
    webhook_base_url: str | None = None,
    lifecycle: SandboxLifecycleSettings | None = None,
    max_num_sandboxes: int = 10,
    state_dir: str | None = None,
) -> K8sAgentSandboxService:
    spec = K8sAgentSandboxSpecInfo(
        id=POOL,
        command=None,
        working_dir='/workspace/project',
        init_api_key=SecretStr(init_api_key) if init_api_key else None,
        state_dir=state_dir,
    )
    return K8sAgentSandboxService(
        sandbox_spec_service=PresetSandboxSpecService(specs=[spec]),
        user_context=user_context or _user_context(user_id),
        httpx_client=httpx_client or FakeAgentServer(),
        db_session=db_session,
        k8s=k8s,  # type: ignore[arg-type]
        router_url=router_url,
        max_num_sandboxes=max_num_sandboxes,
        claim_timeout_seconds=CLAIM_TIMEOUT,
        init_timeout_seconds=5,
        poll_interval=0,
        web_url=web_url,
        webhook_base_url=webhook_base_url,
        lifecycle=lifecycle or SandboxLifecycleSettings(),
    )


@pytest.fixture
async def db_session(async_session_maker):
    """A session on this test's own postgres database."""
    async with async_session_maker() as session:
        yield session


@pytest.fixture
def k8s():
    return FakeAgentSandbox()


@pytest.fixture
def store(db_session):
    async def _store(*sandboxes: StoredSandbox) -> None:
        for sandbox in sandboxes:
            db_session.add(sandbox)
        await db_session.flush()

    return _store


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------


class TestStartSandbox:
    @pytest.mark.asyncio
    async def test_claims_from_the_pool_and_tags_the_claim(self, k8s, db_session):
        sandbox = await _service(db_session, k8s).start_sandbox()

        assert k8s.claimed == [
            {
                'name': sandbox.id,
                'warm_pool': POOL,
                'labels': {
                    MANAGED_LABEL: 'true',
                    OWNER_LABEL: owner_label_value(OWNER_ID),
                },
                'timeout': CLAIM_TIMEOUT,
            }
        ]
        assert sandbox.status == SandboxStatus.RUNNING
        assert sandbox.created_by_user_id == OWNER_ID
        assert sandbox.sandbox_spec_id == POOL
        assert sandbox.session_api_key

    @pytest.mark.asyncio
    async def test_sandbox_id_is_the_claim_name(self, k8s, db_session):
        sandbox = await _service(db_session, k8s).start_sandbox(
            sandbox_id='requested-id'
        )

        assert sandbox.id == k8s.claimed[0]['name']

    @pytest.mark.asyncio
    async def test_writes_the_row(self, k8s, db_session):
        sandbox = await _service(db_session, k8s).start_sandbox()

        row = await db_session.get(StoredSandbox, sandbox.id)
        assert row.backend == K8S_AGENT_SANDBOX_BACKEND
        assert row.created_by_user_id == OWNER_ID
        assert row.sandbox_spec_id == POOL
        assert row.session_api_key_hash == hash_session_api_key(sandbox.session_api_key)
        assert row.session_api_key.get_secret_value() == sandbox.session_api_key

    @pytest.mark.asyncio
    async def test_urls_go_through_the_router(self, k8s, db_session):
        sandbox = await _service(db_session, k8s).start_sandbox()

        urls = {url.name: url.url for url in sandbox.exposed_urls}
        assert urls == {
            AGENT_SERVER: AGENT_SERVER_URL,
            WORKER_1: f'{ROUTER_URL}/{NAMESPACE}/{SANDBOX_NAME}/{WORKER_1_PORT}',
            WORKER_2: f'{ROUTER_URL}/{NAMESPACE}/{SANDBOX_NAME}/{WORKER_2_PORT}',
            VSCODE: _vscode_url(sandbox.session_api_key),
        }

    @pytest.mark.asyncio
    async def test_needs_an_owner(self, k8s, db_session):
        """ADMIN has no user id, so it must not start a sandbox or pause any."""
        service = _service(db_session, k8s, user_context=ADMIN)

        with (
            patch.object(service, 'pause_old_sandboxes') as pause,
            pytest.raises(AuthError),
        ):
            await service.start_sandbox()

        pause.assert_not_called()
        assert k8s.claimed == []

    @pytest.mark.asyncio
    async def test_needs_an_init_key_before_claiming(self, k8s, db_session):
        with pytest.raises(SandboxError, match='AGENT_SANDBOX_INIT_API_KEY'):
            await _service(db_session, k8s, init_api_key=None).start_sandbox()

        assert k8s.claimed == []

    @pytest.mark.asyncio
    async def test_needs_a_router_url(self, k8s, db_session):
        with pytest.raises(SandboxError, match='AGENT_SANDBOX_ROUTER_URL'):
            await _service(db_session, k8s, router_url='').start_sandbox()

        assert k8s.claimed == []

    @pytest.mark.asyncio
    async def test_failed_claim_writes_no_row(self, k8s, db_session):
        k8s.claim_error = SandboxError('Could not claim a sandbox: ClaimExpired')

        with pytest.raises(SandboxError, match='ClaimExpired'):
            await _service(db_session, k8s).start_sandbox()

        result = await db_session.execute(select(StoredSandbox.id))
        assert result.scalars().all() == []

    @pytest.mark.asyncio
    async def test_rejected_init_key_deletes_the_claim(self, k8s, db_session):
        agent_server = FakeAgentServer(init_post_status=401)

        with pytest.raises(SandboxError, match='rejected the init API key'):
            await _service(db_session, k8s, httpx_client=agent_server).start_sandbox()

        assert k8s.deleted == [k8s.claimed[0]['name']]
        assert k8s.claims == {}

    @pytest.mark.asyncio
    async def test_already_initialized_pod_is_refused(self, k8s, db_session):
        agent_server = FakeAgentServer(init_state='ready')

        with pytest.raises(SandboxError, match='already initialized'):
            await _service(db_session, k8s, httpx_client=agent_server).start_sandbox()

        assert agent_server.init_post_bodies == []
        assert k8s.claims == {}

    @pytest.mark.asyncio
    async def test_waits_out_the_router_until_the_pod_answers(self, k8s, db_session):
        agent_server = FakeAgentServer(
            init_get_responses=[
                _response(502, {'detail': 'Could not connect to the backend sandbox'}),
                httpx.ConnectError('connection refused'),
            ]
        )

        sandbox = await _service(
            db_session, k8s, httpx_client=agent_server
        ).start_sandbox()

        assert sandbox.status == SandboxStatus.RUNNING
        assert agent_server.init_get_urls == [f'{AGENT_SERVER_URL}/api/init'] * 3


class TestInitHandshake:
    @pytest.mark.asyncio
    async def test_init_body_is_accepted_by_the_agent_server(self, k8s, db_session):
        agent_server = FakeAgentServer()

        sandbox = await _service(
            db_session, k8s, httpx_client=agent_server
        ).start_sandbox()

        body = agent_server.init_post_bodies[0]
        # extra='forbid' on the real model: validating proves the body carries
        # only fields the agent server accepts.
        InitRequest.model_validate(body)
        assert body['session_api_keys'] == [sandbox.session_api_key]
        assert body['conversations_path'] == '/workspace/conversations'
        assert body['bash_events_dir'] == '/workspace/bash_events'
        assert body['conversation_worktree_root'] == '/workspace/worktrees'
        assert body['webhooks'] == [{'base_url': f'{WEB_URL}/api/v1/webhooks'}]
        assert body['allow_cors_origins'] == [WEB_URL]
        assert agent_server.init_post_urls == [f'{AGENT_SERVER_URL}/api/init']
        assert agent_server.init_post_headers[0] == {'X-Init-API-Key': INIT_API_KEY}

    @pytest.mark.asyncio
    async def test_init_body_keeps_the_state_on_the_template_state_volume(
        self, k8s, db_session
    ):
        """With a state volume named on the spec, the agent server's state
        leaves the workspace the agent may serve; the worktrees stay with the
        project."""
        agent_server = FakeAgentServer()

        await _service(
            db_session, k8s, httpx_client=agent_server, state_dir='/var/openhands/'
        ).start_sandbox()

        body = agent_server.init_post_bodies[0]
        InitRequest.model_validate(body)
        assert body['conversations_path'] == '/var/openhands/conversations'
        assert body['bash_events_dir'] == '/var/openhands/bash_events'
        assert body['conversation_worktree_root'] == '/workspace/worktrees'

    @pytest.mark.asyncio
    async def test_secret_key_is_the_session_key(self, k8s, db_session):
        """Per sandbox, never the template's shared key, and stable across resume."""
        agent_server = FakeAgentServer()

        sandbox = await _service(
            db_session, k8s, httpx_client=agent_server
        ).start_sandbox()

        secret_key = agent_server.init_post_bodies[0]['secret_key']
        assert secret_key == sandbox.session_api_key
        assert secret_key != INIT_API_KEY

    @pytest.mark.asyncio
    async def test_env_carries_worker_ports_and_agent_server_env(
        self, k8s, monkeypatch, db_session
    ):
        monkeypatch.setenv('LLM_API_KEY', 'sk-secret')
        agent_server = FakeAgentServer()

        await _service(db_session, k8s, httpx_client=agent_server).start_sandbox()

        env = agent_server.init_post_bodies[0]['env']
        assert env[WORKER_1] == str(WORKER_1_PORT)
        assert env[WORKER_2] == str(WORKER_2_PORT)
        assert env['LLM_API_KEY'] == 'sk-secret'

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('idle_seconds', 'expected'),
        [(1200, '1200'), (0, None)],
    )
    async def test_env_caps_terminal_commands_below_the_idle_pause(
        self, k8s, db_session, idle_seconds, expected
    ):
        """One long terminal command must not look like an idle sandbox."""
        agent_server = FakeAgentServer()

        await _service(
            db_session,
            k8s,
            httpx_client=agent_server,
            lifecycle=SandboxLifecycleSettings(idle_seconds=idle_seconds),
        ).start_sandbox()

        env = agent_server.init_post_bodies[0]['env']
        assert env.get('OH_RUNTIME_IDLE_TIMEOUT_SECONDS') == expected

    @pytest.mark.asyncio
    async def test_webhook_base_url_overrides_the_web_url(self, k8s, db_session):
        agent_server = FakeAgentServer()

        await _service(
            db_session,
            k8s,
            httpx_client=agent_server,
            webhook_base_url='http://openhands.openhands.svc.cluster.local:3000/',
        ).start_sandbox()

        assert agent_server.init_post_bodies[0]['webhooks'] == [
            {
                'base_url': 'http://openhands.openhands.svc.cluster.local:3000/api/v1/webhooks'
            }
        ]

    @pytest.mark.asyncio
    async def test_no_webhook_without_a_reachable_url(self, k8s, db_session):
        agent_server = FakeAgentServer()

        with patch.object(k8s_agent_sandbox_service._logger, 'warning') as warning:
            await _service(
                db_session,
                k8s,
                httpx_client=agent_server,
                web_url='http://localhost:3000',
            ).start_sandbox()

        assert 'webhooks' not in agent_server.init_post_bodies[0]
        warning.assert_called_once()


# ---------------------------------------------------------------------------
# Status and reads
# ---------------------------------------------------------------------------


class TestStatus:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('ready', 'sandbox_name', 'expected'),
        [
            (READY, SANDBOX_NAME, SandboxStatus.RUNNING),
            (READY, None, SandboxStatus.STARTING),
            (BOOTING, SANDBOX_NAME, SandboxStatus.STARTING),
            (None, None, SandboxStatus.STARTING),
            (SUSPENDED, SANDBOX_NAME, SandboxStatus.PAUSED),
            (
                {'type': 'Ready', 'status': 'False', 'reason': 'PodFailed'},
                SANDBOX_NAME,
                SandboxStatus.ERROR,
            ),
        ],
    )
    async def test_maps_the_ready_condition(
        self, k8s, db_session, store, ready, sandbox_name, expected
    ):
        await store(_stored())
        k8s.add_claim(ready=ready, sandbox_name=sandbox_name)

        sandbox = await _service(db_session, k8s).get_sandbox(CLAIM_NAME)

        assert sandbox.status == expected
        if expected == SandboxStatus.RUNNING:
            assert sandbox.session_api_key == SESSION_API_KEY
            assert sandbox.exposed_urls
        else:
            assert sandbox.session_api_key is None
            assert sandbox.exposed_urls is None

    @pytest.mark.asyncio
    async def test_error_carries_the_reason(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim(
            ready={
                'type': 'Ready',
                'status': 'False',
                'reason': 'SandboxExpired',
                'message': 'expired',
            }
        )

        sandbox = await _service(db_session, k8s).get_sandbox(CLAIM_NAME)

        assert sandbox.status == SandboxStatus.ERROR
        assert sandbox.status_detail == 'SandboxExpired: expired'

    @pytest.mark.asyncio
    async def test_row_without_a_claim_is_missing(self, k8s, db_session, store):
        await store(_stored())

        sandbox = await _service(db_session, k8s).get_sandbox(CLAIM_NAME)

        assert sandbox.status == SandboxStatus.MISSING
        assert sandbox.session_api_key is None

    @pytest.mark.asyncio
    async def test_claim_being_deleted_is_missing(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim()['metadata']['deletionTimestamp'] = '2026-01-01T00:00:00Z'

        sandbox = await _service(db_session, k8s).get_sandbox(CLAIM_NAME)

        assert sandbox.status == SandboxStatus.MISSING


class TestUserScoping:
    @pytest.mark.asyncio
    async def test_other_user_cannot_see_the_sandbox(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim()

        service = _service(db_session, k8s, user_id=OTHER_USER_ID)

        assert await service.get_sandbox(CLAIM_NAME) is None
        assert (await service.search_sandboxes()).items == []
        assert await service.pause_sandbox(CLAIM_NAME) is False
        assert await service.resume_sandbox(CLAIM_NAME) is False
        assert await service.delete_sandbox(CLAIM_NAME) is False
        assert k8s.reads == []
        assert k8s.modes == []
        assert k8s.deleted == []

    @pytest.mark.asyncio
    async def test_search_reads_only_the_callers_claims(self, k8s, db_session, store):
        await store(_stored(), _stored('oh-other', created_by_user_id=OTHER_USER_ID))
        k8s.add_claim()
        k8s.add_claim('oh-other', sandbox_name='other-sandbox')

        page = await _service(db_session, k8s).search_sandboxes()

        assert [sandbox.id for sandbox in page.items] == [CLAIM_NAME]
        assert page.items[0].status == SandboxStatus.RUNNING
        assert k8s.reads == [CLAIM_NAME]

    @pytest.mark.asyncio
    async def test_admin_sees_every_owner(self, k8s, db_session, store):
        await store(_stored(), _stored('oh-other', created_by_user_id=OTHER_USER_ID))
        k8s.add_claim()
        k8s.add_claim('oh-other', sandbox_name='other-sandbox')

        page = await _service(db_session, k8s, user_context=ADMIN).search_sandboxes()

        assert {sandbox.id for sandbox in page.items} == {CLAIM_NAME, 'oh-other'}
        assert {sandbox.status for sandbox in page.items} == {SandboxStatus.RUNNING}

    @pytest.mark.asyncio
    async def test_search_without_rows_skips_the_api(self, k8s, db_session):
        page = await _service(db_session, k8s).search_sandboxes()

        assert page.items == []
        assert k8s.reads == []

    @pytest.mark.asyncio
    async def test_session_key_lookup(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim()
        service = _service(db_session, k8s, user_context=ADMIN)

        record = await service.get_sandbox_record_by_session_api_key(SESSION_API_KEY)
        assert k8s.reads == []
        sandbox = await service.get_sandbox_by_session_api_key(SESSION_API_KEY)

        assert record.id == CLAIM_NAME
        assert record.created_by_user_id == OWNER_ID
        assert sandbox.status == SandboxStatus.RUNNING
        assert await service.get_sandbox_record_by_session_api_key('nope') is None


class TestVSCodeUrl:
    @pytest.mark.asyncio
    async def test_built_from_the_router_path_and_the_session_key(
        self, k8s, db_session, store
    ):
        await store(_stored())
        k8s.add_claim()
        httpx_client = AsyncMock()

        sandbox = await _service(
            db_session, k8s, httpx_client=httpx_client
        ).get_sandbox(CLAIM_NAME)

        urls = {url.name: url for url in sandbox.exposed_urls}
        assert urls[VSCODE].url == VSCODE_URL
        assert urls[VSCODE].port == 8001
        httpx_client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_search_includes_it(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim()
        httpx_client = AsyncMock()

        page = await _service(
            db_session, k8s, httpx_client=httpx_client
        ).search_sandboxes()

        urls = {url.name: url.url for url in page.items[0].exposed_urls}
        assert urls[VSCODE] == VSCODE_URL
        httpx_client.get.assert_not_called()


# ---------------------------------------------------------------------------
# Pause, resume, delete
# ---------------------------------------------------------------------------


class TestPauseResume:
    @pytest.mark.asyncio
    async def test_pause_suspends_the_sandbox(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim()
        service = _service(db_session, k8s)

        assert await service.pause_sandbox(CLAIM_NAME) is True

        assert k8s.modes == [(SANDBOX_NAME, 'Suspended')]
        sandbox = await service.get_sandbox(CLAIM_NAME)
        assert sandbox.status == SandboxStatus.PAUSED

    @pytest.mark.asyncio
    async def test_pause_of_a_missing_claim(self, k8s, db_session, store):
        await store(_stored())

        assert await _service(db_session, k8s).pause_sandbox(CLAIM_NAME) is False

    @pytest.mark.asyncio
    async def test_pause_before_a_pod_is_bound(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim(ready=BOOTING, sandbox_name=None)

        with pytest.raises(SandboxError, match='no pod yet'):
            await _service(db_session, k8s).pause_sandbox(CLAIM_NAME)

    @pytest.mark.asyncio
    async def test_pause_of_a_claim_that_failed_before_a_pod(
        self, k8s, db_session, store
    ):
        stored = _stored()
        await store(stored)
        k8s.add_claim(
            ready={'type': 'Ready', 'status': 'False', 'reason': 'TemplateNotFound'},
            sandbox_name=None,
        )

        assert await _service(db_session, k8s).pause_sandbox(CLAIM_NAME) is True

        assert k8s.modes == []
        assert stored.lifecycle_state == LifecycleState.RUNNING

    @pytest.mark.asyncio
    async def test_resume_reinitializes_with_the_same_key(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim(ready=SUSPENDED)
        agent_server = FakeAgentServer()
        service = _service(db_session, k8s, httpx_client=agent_server)

        assert await service.resume_sandbox(CLAIM_NAME) is True

        assert k8s.modes == [(SANDBOX_NAME, 'Running')]
        assert k8s.waits == [(SANDBOX_NAME, CLAIM_TIMEOUT)]
        body = agent_server.init_post_bodies[0]
        assert body['session_api_keys'] == [SESSION_API_KEY]
        assert body['secret_key'] == SESSION_API_KEY
        sandbox = await service.get_sandbox(CLAIM_NAME)
        assert sandbox.status == SandboxStatus.RUNNING
        assert sandbox.session_api_key == SESSION_API_KEY

    @pytest.mark.asyncio
    async def test_resume_waits_for_the_new_pod(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim(ready=SUSPENDED)
        k8s.wait_error = SandboxError('Could not wait for Sandbox: timed out')
        agent_server = FakeAgentServer()

        with pytest.raises(SandboxError, match='timed out'):
            await _service(db_session, k8s, httpx_client=agent_server).resume_sandbox(
                CLAIM_NAME
            )

        assert agent_server.init_get_urls == []
        assert agent_server.init_post_bodies == []

    @pytest.mark.asyncio
    async def test_resume_leaves_an_initialized_server_alone(
        self, k8s, db_session, store
    ):
        await store(_stored())
        k8s.add_claim(ready=SUSPENDED)
        agent_server = FakeAgentServer(init_state='ready')

        assert (
            await _service(db_session, k8s, httpx_client=agent_server).resume_sandbox(
                CLAIM_NAME
            )
            is True
        )

        assert agent_server.init_post_bodies == []

    @pytest.mark.asyncio
    async def test_resume_of_a_running_sandbox_does_nothing(
        self, k8s, db_session, store
    ):
        await store(_stored())
        k8s.add_claim()

        assert await _service(db_session, k8s).resume_sandbox(CLAIM_NAME) is True

        assert k8s.modes == []

    @pytest.mark.asyncio
    async def test_resume_at_the_limit_does_not_pause_the_target(
        self, k8s, db_session, store
    ):
        """Resuming a running sandbox at the limit never suspends it (#616)."""
        await store(_stored())
        k8s.add_claim()
        service = _service(db_session, k8s, max_num_sandboxes=1)

        assert await service.resume_sandbox(CLAIM_NAME) is True

        assert k8s.modes == []
        assert (await service.get_sandbox(CLAIM_NAME)).status == SandboxStatus.RUNNING

    @pytest.mark.asyncio
    async def test_resume_keeps_one_slot_for_the_target(self, k8s, db_session, store):
        """Resume pauses others down to ``max_num_sandboxes - 1``, oldest first."""
        oldest = _stored('sandbox-claim-oldest')
        oldest.created_at = CREATED_AT - timedelta(hours=2)
        older = _stored('sandbox-claim-older')
        older.created_at = CREATED_AT - timedelta(hours=1)
        await store(_stored(), oldest, older)
        k8s.add_claim()
        k8s.add_claim('sandbox-claim-oldest', sandbox_name='sandbox-oldest')
        k8s.add_claim('sandbox-claim-older', sandbox_name='sandbox-older')
        service = _service(db_session, k8s, max_num_sandboxes=2)

        assert await service.resume_sandbox(CLAIM_NAME) is True

        assert k8s.modes == [('sandbox-oldest', 'Suspended')]

    @pytest.mark.asyncio
    async def test_resume_of_a_missing_claim(self, k8s, db_session, store):
        await store(_stored())

        assert await _service(db_session, k8s).resume_sandbox(CLAIM_NAME) is False

    @pytest.mark.asyncio
    async def test_resume_of_a_deleted_sandbox(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim(ready=SUSPENDED)
        k8s.sandboxes.clear()

        assert await _service(db_session, k8s).resume_sandbox(CLAIM_NAME) is False
        assert k8s.waits == []


class TestDelete:
    @pytest.mark.asyncio
    async def test_deletes_the_claim_and_the_row(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim()

        assert await _service(db_session, k8s).delete_sandbox(CLAIM_NAME) is True

        assert k8s.deleted == [CLAIM_NAME]
        assert not await _row_exists(db_session, CLAIM_NAME)

    @pytest.mark.asyncio
    async def test_claim_already_gone_still_removes_the_row(
        self, k8s, db_session, store
    ):
        await store(_stored())

        assert await _service(db_session, k8s).delete_sandbox(CLAIM_NAME) is True

        assert not await _row_exists(db_session, CLAIM_NAME)

    @pytest.mark.asyncio
    async def test_failed_delete_keeps_the_row(self, k8s, db_session, store):
        await store(_stored())
        k8s.add_claim()
        k8s.delete_error = SandboxError('Could not delete a SandboxClaim: 500')

        with pytest.raises(SandboxDeleteRetryError):
            await _service(db_session, k8s).delete_sandbox(CLAIM_NAME)

        assert await _row_exists(db_session, CLAIM_NAME)


# ---------------------------------------------------------------------------
# The agent-sandbox client, on the real SDK with its Kubernetes calls mocked
# ---------------------------------------------------------------------------


@pytest.fixture
def helper():
    """The SDK's Kubernetes helper: every call it makes to the API server."""
    helper = MagicMock()
    helper.create_sandbox_claim = AsyncMock(
        return_value={'metadata': {'resourceVersion': '7'}}
    )
    helper.wait_for_claim_ready = AsyncMock(return_value=SANDBOX_NAME)
    helper.delete_sandbox_claim = AsyncMock()
    helper.get_sandbox_claim = AsyncMock(return_value=None)
    helper.get_sandbox = AsyncMock(return_value={'metadata': {'name': SANDBOX_NAME}})
    helper.wait_for_sandbox_ready = AsyncMock(return_value=None)
    helper.custom_objects_api.patch_namespaced_custom_object = AsyncMock()
    helper.close = AsyncMock()
    return helper


@pytest.fixture
async def api(helper):
    sdk = AsyncSandboxClient(
        connection_config=SandboxInClusterConnectionConfig(), cleanup=False
    )
    sdk.k8s_helper = helper
    client = AgentSandboxClient(NAMESPACE, sdk=sdk)
    yield client
    await client.close()


class TestAgentSandboxClient:
    @pytest.mark.asyncio
    async def test_claim_waits_for_a_warm_sandbox(self, api, helper):
        labels = {MANAGED_LABEL: 'true'}

        claim_name, sandbox_name = await api.claim(POOL, labels, timeout=9)

        assert sandbox_name == SANDBOX_NAME
        create = helper.create_sandbox_claim.call_args
        assert create.args == (claim_name, POOL, NAMESPACE)
        assert create.kwargs['labels'] == labels
        # Either one would cold-start a pod instead of adopting a warm one.
        assert create.kwargs['env'] is None
        assert create.kwargs['volume_claim_templates'] is None
        helper.wait_for_claim_ready.assert_awaited_once_with(
            claim_name, NAMESPACE, 9, resource_version='7'
        )

    @pytest.mark.asyncio
    async def test_missing_warm_pool_names_the_pool(self, api, helper):
        helper.wait_for_claim_ready.side_effect = SandboxWarmPoolNotFoundError(
            'SandboxWarmPool requested does not exist'
        )

        with pytest.raises(SandboxError, match=f"SandboxWarmPool '{POOL}'"):
            await api.claim(POOL, {}, timeout=9)

        helper.delete_sandbox_claim.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_failed_claim_is_reported_and_deleted(self, api, helper):
        helper.wait_for_claim_ready.side_effect = SandboxClaimFailedError(
            'failed with terminal reason EnvVarsInjectionRejected: no env'
        )

        with pytest.raises(SandboxError, match='EnvVarsInjectionRejected'):
            await api.claim(POOL, {}, timeout=9)

        helper.delete_sandbox_claim.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_claim_that_never_gets_ready_times_out(self, api, helper):
        helper.wait_for_claim_ready.side_effect = TimeoutError(
            'Could not resolve claim readiness within 9 seconds.'
        )

        with pytest.raises(SandboxError, match='within 9 seconds'):
            await api.claim(POOL, {}, timeout=9)

        helper.delete_sandbox_claim.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_forbidden_names_the_permissions(self, api, helper):
        helper.create_sandbox_claim.side_effect = ApiException(
            status=403, reason='Forbidden'
        )

        with pytest.raises(SandboxError, match='create, get, watch and delete'):
            await api.claim(POOL, {}, timeout=9)

    @pytest.mark.asyncio
    async def test_missing_crd_names_the_install(self, api, helper):
        helper.create_sandbox_claim.side_effect = ApiException(status=404)

        with pytest.raises(SandboxError, match='agent-sandbox is installed'):
            await api.claim(POOL, {}, timeout=9)

    @pytest.mark.asyncio
    async def test_unreachable_api(self, api, helper):
        helper.get_sandbox_claim.side_effect = aiohttp.ClientConnectionError(
            'connection refused'
        )

        with pytest.raises(SandboxError, match='unreachable'):
            await api.get_claim(CLAIM_NAME)

    @pytest.mark.asyncio
    async def test_no_credentials(self, api, helper):
        helper.get_sandbox_claim.side_effect = ConfigException(
            'Invalid kube-config file. No configuration found.'
        )

        with pytest.raises(SandboxError, match='No Kubernetes credentials'):
            await api.get_claim(CLAIM_NAME)

    @pytest.mark.asyncio
    async def test_reads_and_deletes_claims_in_the_namespace(self, api, helper):
        assert await api.get_claim(CLAIM_NAME) is None
        await api.delete_claim(CLAIM_NAME)

        helper.get_sandbox_claim.assert_awaited_once_with(CLAIM_NAME, NAMESPACE)
        helper.delete_sandbox_claim.assert_awaited_once_with(CLAIM_NAME, NAMESPACE)

    @pytest.mark.asyncio
    async def test_waits_for_a_sandbox(self, api, helper):
        await api.wait_for_sandbox(SANDBOX_NAME, 9)

        helper.wait_for_sandbox_ready.assert_awaited_once_with(
            SANDBOX_NAME, NAMESPACE, 9
        )

    @pytest.mark.asyncio
    async def test_operating_mode_is_a_merge_patch_on_the_sandbox(self, api, helper):
        assert await api.set_operating_mode(SANDBOX_NAME, 'Suspended') is True

        patch_call = helper.custom_objects_api.patch_namespaced_custom_object
        patch_call.assert_awaited_once_with(
            group='agents.x-k8s.io',
            version='v1beta1',
            namespace=NAMESPACE,
            plural='sandboxes',
            name=SANDBOX_NAME,
            body={'spec': {'operatingMode': 'Suspended'}},
            _content_type='application/merge-patch+json',
        )

    @pytest.mark.asyncio
    async def test_operating_mode_of_a_missing_sandbox(self, api, helper):
        helper.get_sandbox.return_value = None

        assert await api.set_operating_mode(SANDBOX_NAME, 'Running') is False
        helper.custom_objects_api.patch_namespaced_custom_object.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_close_leaves_the_sandboxes_running(self, api, helper):
        await api.claim(POOL, {}, timeout=9)

        await api.close()

        helper.delete_sandbox_claim.assert_not_awaited()
        helper.close.assert_awaited()

    def test_the_sdk_never_deletes_on_exit(self):
        with patch('atexit.register') as register:
            AgentSandboxClient(NAMESPACE)

        register.assert_not_called()


@pytest.mark.asyncio
async def test_start_persists_credential_organization(k8s, db_session):
    from uuid import uuid4

    org_id = uuid4()
    context = _user_context(OWNER_ID)
    context.get_effective_org_id = AsyncMock(return_value=org_id)
    sandbox = await _service(db_session, k8s, user_context=context).start_sandbox()
    stored = await db_session.get(StoredSandbox, sandbox.id)
    assert stored.credential_org_id == org_id
    assert sandbox.credential_org_id == org_id


# ---------------------------------------------------------------------------
# Managed tool confirmation at launch (opt-in)
# ---------------------------------------------------------------------------

MANAGED_KID = 'attest-kid-1'
PUBLIC_JWKS = {
    'keys': [
        {
            'kty': 'EC',
            'crv': 'P-256',
            'x': 'synthetic-x',
            'y': 'synthetic-y',
            'kid': MANAGED_KID,
            'alg': 'ES256',
            'use': 'sig',
        }
    ]
}


def _managed_launch(key_id: str = MANAGED_KID):
    from openhands.app_server.sandbox.managed_confirmation import (
        ManagedConfirmationLaunch,
    )

    jwks = copy.deepcopy(PUBLIC_JWKS)
    jwks['keys'][0]['kid'] = key_id
    return ManagedConfirmationLaunch(key_id=key_id, jwks=jwks)


def _launch_patch(launch):
    from openhands.app_server.sandbox import managed_confirmation

    return patch.object(
        managed_confirmation,
        'get_managed_confirmation_launch',
        return_value=launch,
    )


def _selected(key_id: str | None = MANAGED_KID):
    from openhands.app_server.sandbox.managed_confirmation import (
        managed_launch_selected,
    )

    return managed_launch_selected(key_id)


class TestManagedConfirmationLaunch:
    @pytest.mark.asyncio
    async def test_managed_launch_sends_only_the_flag_and_public_jwks(
        self, k8s, db_session
    ):
        agent_server = FakeAgentServer()
        with _launch_patch(_managed_launch()), _selected():
            sandbox = await _service(
                db_session, k8s, httpx_client=agent_server
            ).start_sandbox()

        body = agent_server.init_post_bodies[0]
        InitRequest.model_validate(body)
        env = body['env']
        assert env['OH_MANAGED_CONFIRMATION'] == '1'
        jwks = json.loads(env['OH_CONFIRMATION_ATTESTATION_JWKS'])
        assert jwks == PUBLIC_JWKS
        assert 'd' not in jwks['keys'][0]
        assert 'CONFIRMATION_ATTESTATION_PRIVATE_KEY' not in env
        assert 'CONFIRMATION_ATTESTATION_KEY_ID' not in env
        # The row and the (internal) sandbox info record the trusted key.
        assert sandbox.managed_confirmation_key_id == MANAGED_KID
        assert 'managed_confirmation_key_id' not in sandbox.model_dump()
        row = (
            await db_session.execute(
                select(StoredSandbox).where(StoredSandbox.id == sandbox.id)
            )
        ).scalar_one()
        assert row.managed_confirmation_key_id == MANAGED_KID

    @pytest.mark.asyncio
    async def test_callers_and_specs_cannot_replace_the_managed_settings(
        self, k8s, db_session, monkeypatch
    ):
        attacker = json.dumps({'keys': [{'kty': 'EC', 'kid': 'evil'}]})
        monkeypatch.setenv(
            'OH_AGENT_SERVER_ENV',
            json.dumps(
                {
                    'OH_MANAGED_CONFIRMATION': '0',
                    'OH_CONFIRMATION_ATTESTATION_JWKS': attacker,
                }
            ),
        )
        agent_server = FakeAgentServer()
        service = _service(db_session, k8s, httpx_client=agent_server)
        # An operator-edited spec that tries to switch managed mode off.
        service.sandbox_spec_service.specs[0].initial_env.update(
            {'OH_MANAGED_CONFIRMATION': '0'}
        )
        with _launch_patch(_managed_launch()), _selected():
            await service.start_sandbox(
                extra_env={
                    'OH_MANAGED_CONFIRMATION': 'false',
                    'OH_CONFIRMATION_ATTESTATION_JWKS': attacker,
                    'CONFIRMATION_ATTESTATION_PRIVATE_KEY': 'leak',
                }
            )

        env = agent_server.init_post_bodies[0]['env']
        assert env['OH_MANAGED_CONFIRMATION'] == '1'
        assert json.loads(env['OH_CONFIRMATION_ATTESTATION_JWKS']) == PUBLIC_JWKS
        assert 'CONFIRMATION_ATTESTATION_PRIVATE_KEY' not in env

    @pytest.mark.asyncio
    async def test_unmanaged_launch_carries_no_managed_settings_from_any_source(
        self, k8s, db_session
    ):
        agent_server = FakeAgentServer()
        # Unmanaged start (no key selected): unchanged.
        with _launch_patch(None):
            sandbox = await _service(
                db_session, k8s, httpx_client=agent_server
            ).start_sandbox(
                extra_env={
                    'OH_MANAGED_CONFIRMATION': '1',
                    'OH_CONFIRMATION_ATTESTATION_JWKS': json.dumps(PUBLIC_JWKS),
                }
            )

        env = agent_server.init_post_bodies[0]['env']
        assert 'OH_MANAGED_CONFIRMATION' not in env
        assert 'OH_CONFIRMATION_ATTESTATION_JWKS' not in env
        assert sandbox.managed_confirmation_key_id is None

    @pytest.mark.asyncio
    async def test_default_is_unmanaged_without_a_registered_provider(
        self, k8s, db_session
    ):
        agent_server = FakeAgentServer()

        sandbox = await _service(
            db_session, k8s, httpx_client=agent_server
        ).start_sandbox()

        assert 'OH_MANAGED_CONFIRMATION' not in agent_server.init_post_bodies[0]['env']
        assert sandbox.managed_confirmation_key_id is None

    @pytest.mark.asyncio
    async def test_rollout_on_does_not_manage_an_unrequested_sandbox(
        self, k8s, db_session
    ):
        """Old callers (the sandbox API, the SDK) keep an unmanaged runtime:
        a managed agent server would reject their conversations."""
        agent_server = FakeAgentServer()
        service = _service(db_session, k8s, httpx_client=agent_server)
        with _launch_patch(_managed_launch()):
            sandbox = await service.start_sandbox()
            with _selected(None):
                second = await service.start_sandbox()

        for body in agent_server.init_post_bodies:
            assert 'OH_MANAGED_CONFIRMATION' not in body['env']
            assert 'OH_CONFIRMATION_ATTESTATION_JWKS' not in body['env']
        assert sandbox.managed_confirmation_key_id is None
        assert second.managed_confirmation_key_id is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'launch',
        [None, _managed_launch('rotated-kid')],
        ids=['launch-gone', 'key-changed'],
    )
    async def test_selected_managed_start_fails_closed_before_the_claim(
        self, k8s, db_session, launch
    ):
        """Configuration changed after the conversation selected its key: no
        warm pod is claimed, and nothing starts unmanaged."""
        agent_server = FakeAgentServer()
        service = _service(db_session, k8s, httpx_client=agent_server)

        with _launch_patch(launch), _selected():
            with pytest.raises(SandboxError, match='Cannot start a managed sandbox'):
                await service.start_sandbox()

        assert k8s.claimed == []
        assert agent_server.init_post_bodies == []
        rows = (await db_session.execute(select(StoredSandbox))).scalars().all()
        assert rows == []

    @pytest.mark.asyncio
    async def test_resume_keeps_an_unmanaged_sandbox_unmanaged(
        self, k8s, db_session, store
    ):
        """Turning the rollout on does not convert a running workload."""
        stored = _stored()
        stored.managed_confirmation_key_id = None
        await store(stored)
        k8s.add_claim(ready=SUSPENDED)
        agent_server = FakeAgentServer()
        service = _service(db_session, k8s, httpx_client=agent_server)

        with _launch_patch(_managed_launch()), _selected():
            assert await service.resume_sandbox(CLAIM_NAME) is True

        env = agent_server.init_post_bodies[0]['env']
        assert 'OH_MANAGED_CONFIRMATION' not in env
        assert 'OH_CONFIRMATION_ATTESTATION_JWKS' not in env
        assert stored.managed_confirmation_key_id is None

    @pytest.mark.asyncio
    async def test_resume_of_a_managed_sandbox_stays_managed_under_its_key(
        self, k8s, db_session, store
    ):
        stored = _stored()
        stored.managed_confirmation_key_id = MANAGED_KID
        await store(stored)
        k8s.add_claim(ready=SUSPENDED)
        agent_server = FakeAgentServer()
        service = _service(db_session, k8s, httpx_client=agent_server)

        # Not requested here: resume follows the row, not the caller.
        with _launch_patch(_managed_launch()):
            assert await service.resume_sandbox(CLAIM_NAME) is True

        env = agent_server.init_post_bodies[0]['env']
        assert env['OH_MANAGED_CONFIRMATION'] == '1'
        assert json.loads(env['OH_CONFIRMATION_ATTESTATION_JWKS']) == PUBLIC_JWKS
        assert stored.managed_confirmation_key_id == MANAGED_KID

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'launch',
        [None, _managed_launch('rotated-kid')],
        ids=['signer-missing', 'key-rotated'],
    )
    async def test_resume_of_a_managed_sandbox_fails_closed_without_its_key(
        self, k8s, db_session, store, launch
    ):
        """A managed sandbox never comes back unmanaged or under another key,
        and its pod is not even started."""
        stored = _stored()
        stored.managed_confirmation_key_id = MANAGED_KID
        await store(stored)
        k8s.add_claim(ready=SUSPENDED)
        agent_server = FakeAgentServer()
        service = _service(db_session, k8s, httpx_client=agent_server)

        with _launch_patch(launch), _selected():
            with pytest.raises(SandboxError, match='Cannot resume managed sandbox'):
                await service.resume_sandbox(CLAIM_NAME)

        assert k8s.modes == []
        assert agent_server.init_post_bodies == []
        assert stored.managed_confirmation_key_id == MANAGED_KID

    @pytest.mark.asyncio
    async def test_resume_of_an_initialized_server_keeps_its_recorded_config(
        self, k8s, db_session, store
    ):
        """Nothing was sent, so the row still says what the pod was given."""
        stored = _stored()
        stored.managed_confirmation_key_id = None
        await store(stored)
        k8s.add_claim(ready=SUSPENDED)
        agent_server = FakeAgentServer(init_state='ready')

        with _launch_patch(_managed_launch()):
            assert (
                await _service(
                    db_session, k8s, httpx_client=agent_server
                ).resume_sandbox(CLAIM_NAME)
                is True
            )

        assert agent_server.init_post_bodies == []
        assert stored.managed_confirmation_key_id is None
