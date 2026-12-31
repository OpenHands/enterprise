"""The lifecycle jobs, against Docker, E2B and k8s agent-sandbox.

The providers are the fakes from the lifecycle contract tests. The rows are
real, and so is the row locking.
"""

import asyncio
import contextlib
import logging
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from docker.errors import APIError
from procrastinate.testing import InMemoryConnector
from sqlalchemy import select, text

from openhands.app_server.app_conversation.app_conversation_info_service import (
    AppConversationInfoService,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    SQLAppConversationInfoService,
)
from openhands.app_server.sandbox import workspace_archive
from openhands.app_server.sandbox.docker_sandbox_service import (
    DockerSandboxServiceInjector,
)
from openhands.app_server.sandbox.e2b_sandbox_service import E2BSandboxServiceInjector
from openhands.app_server.sandbox.lifecycle import tasks
from openhands.app_server.sandbox.lifecycle.rules import Action, Reason
from openhands.app_server.sandbox.lifecycle.settings import SandboxLifecycleSettings
from openhands.app_server.sandbox.lifecycle.sweep import find_due_sandbox_ids
from openhands.app_server.sandbox.managed_sandbox_service import ManagedSandboxService
from openhands.app_server.sandbox.remote_sandbox_service import (
    RemoteSandboxService,
    RemoteSandboxServiceInjector,
)
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.sandbox.sandbox_store import (
    DOCKER_BACKEND,
    LifecycleState,
    StoredSandbox,
)
from openhands.app_server.user.specifiy_user_context import ADMIN
from openhands.app_server.worker.app import app
from tests.unit.app_server.test_sandbox_lifecycle_contract import (
    OWNER_ID,
    DockerHarness,
    E2BHarness,
    FakeContainer,
    K8sHarness,
)

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
FAILED_BEFORE_A_POD = {
    'type': 'Ready',
    'status': 'False',
    'reason': 'TemplateNotFound',
}


class FakeAgentServer:
    """httpx.AsyncClient stand in that answers ``GET /server_info``."""

    def __init__(self, idle_time: float = 0, error: Exception | None = None):
        self.idle_time = idle_time
        self.error = error
        self.urls: list[str] = []

    async def get(self, url: str, **kwargs) -> httpx.Response:
        self.urls.append(url)
        if self.error:
            raise self.error
        return httpx.Response(
            200,
            json={'uptime': 0, 'idle_time': self.idle_time},
            request=httpx.Request('GET', url),
        )


@pytest.fixture(params=['docker', 'e2b', 'k8s-agent-sandbox'])
def harness(request):
    if request.param == 'docker':
        yield DockerHarness()
    elif request.param == 'e2b':
        e2b = E2BHarness()
        try:
            yield e2b
        finally:
            e2b.close()
    else:
        yield K8sHarness()


@pytest.fixture
async def db_session(async_session_maker):
    async with async_session_maker() as session:
        yield session


@pytest.fixture
def add_sandbox(harness, db_session):
    """Commit a sandbox's row, and give the provider its live state."""

    async def _add(row_state: LifecycleState, live_paused: bool, ago: timedelta):
        row = harness.row()
        row.lifecycle_state = row_state
        row.state_changed_at = row.last_active_at = datetime.now(UTC) - ago
        db_session.add(row)
        await db_session.commit()
        harness.set_live(paused=live_paused)
        if isinstance(harness, DockerHarness):
            # Docker reads the agent server's URL off the port binding.
            harness.containers[harness.sandbox_id].attrs['NetworkSettings'] = {
                'Ports': {'8000/tcp': [{'HostPort': '12345'}]}
            }
        return row

    return _add


def _no_conversations_info_service() -> AsyncMock:
    """A conversation info service that reports no conversations for any sandbox.

    The legacy check tests predate the archive step; with no conversations to
    capture, ``_archive_conversations_for_sandbox`` is a no-op and the pause /
    delete proceeds exactly as before.
    """
    service = AsyncMock()
    service.search_app_conversation_info.return_value = SimpleNamespace(
        items=[], next_page_id=None
    )
    return service


async def _check(
    harness,
    db_session,
    agent_server: FakeAgentServer,
    settings: SandboxLifecycleSettings | None = None,
    conversation_info_service: AppConversationInfoService | None = None,
    *,
    sandbox_service: ManagedSandboxService | None = None,
    now: datetime | None = None,
    **service_fields,
):
    row = harness.row()
    service = sandbox_service or harness.service(db_session)
    service.httpx_client = agent_server  # type: ignore[assignment]
    for name, value in service_fields.items():
        setattr(service, name, value)
    return await tasks.check_sandbox(
        harness.sandbox_id,
        backend=row.backend,
        settings=settings or SandboxLifecycleSettings(),
        db_session=db_session,
        sandbox_service=service,
        conversation_info_service=(
            conversation_info_service or _no_conversations_info_service()
        ),
        now=now or datetime.now(UTC),
    )


def _messages(log_method) -> list[str]:
    return [call.args[0] for call in log_method.call_args_list]


async def _reload(db_session, sandbox_id: str) -> StoredSandbox | None:
    await db_session.flush()
    db_session.expunge_all()
    result = await db_session.execute(
        select(StoredSandbox).where(StoredSandbox.id == sandbox_id)
    )
    return result.scalar_one_or_none()


async def _live_status(harness, db_session) -> SandboxStatus | None:
    sandbox = await harness.service(db_session).get_sandbox(harness.sandbox_id)
    return sandbox.status if sandbox else None


class TestCheck:
    async def test_an_idle_sandbox_is_paused(self, harness, db_session, add_sandbox):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        agent_server = FakeAgentServer(idle_time=30 * 60)

        decision = await _check(harness, db_session, agent_server)

        assert decision.action == Action.PAUSE
        assert decision.reason == Reason.IDLE
        assert agent_server.urls[0].endswith('/server_info')
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.PAUSED
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED

    async def test_a_working_sandbox_has_its_activity_recorded(
        self, harness, db_session, add_sandbox
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        before = datetime.now(UTC)

        decision = await _check(harness, db_session, FakeAgentServer(idle_time=60))

        assert decision.action == Action.RECORD_ACTIVITY
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.RUNNING
        assert row.last_active_at >= before - timedelta(seconds=61)
        assert await _live_status(harness, db_session) == SandboxStatus.RUNNING

    async def test_the_max_session_pauses_a_working_sandbox(
        self, harness, db_session, add_sandbox
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=13 * HOUR)
        agent_server = FakeAgentServer(idle_time=0)

        decision = await _check(harness, db_session, agent_server)

        assert decision.reason == Reason.MAX_SESSION
        assert agent_server.urls == []
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED

    async def test_an_unreachable_agent_server_changes_nothing(
        self, harness, db_session, add_sandbox
    ):
        added = await add_sandbox(
            LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR
        )
        agent_server = FakeAgentServer(error=httpx.ConnectError('refused'))

        decision = await _check(harness, db_session, agent_server)

        assert decision.action == Action.NOTHING
        row = await _reload(db_session, harness.sandbox_id)
        assert row.last_active_at == added.last_active_at
        assert await _live_status(harness, db_session) == SandboxStatus.RUNNING

    async def test_the_configured_settings_apply(
        self, harness, db_session, add_sandbox
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)

        decision = await _check(
            harness,
            db_session,
            FakeAgentServer(idle_time=120),
            settings=SandboxLifecycleSettings(idle_seconds=60),
        )

        assert decision.action == Action.PAUSE

    @pytest.mark.parametrize('harness', ['docker'], indirect=True)
    async def test_a_hung_agent_server_is_paused(
        self, harness, db_session, add_sandbox
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        container = harness.containers[harness.sandbox_id]
        container.attrs['State']['StartedAt'] = (
            datetime.now(UTC) - 2 * HOUR
        ).isoformat()
        agent_server = FakeAgentServer(error=httpx.ReadTimeout('timed out'))

        with patch.object(tasks._logger, 'info') as info:
            decision = await _check(
                harness, db_session, agent_server, health_check_path='/health'
            )

        assert decision.action == Action.PAUSE
        assert decision.reason == Reason.IDLE
        assert [url.rsplit('/', 1)[-1] for url in agent_server.urls] == ['health']
        assert container.status == 'exited'
        assert _messages(info) == ['sandbox_lifecycle.paused']
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.PAUSED
        due = await find_due_sandbox_ids(
            db_session,
            DOCKER_BACKEND,
            SandboxLifecycleSettings(),
            now=datetime.now(UTC),
            limit=10,
        )
        assert due == []

    @pytest.mark.parametrize('harness', ['docker'], indirect=True)
    async def test_one_failed_health_check_does_not_stop_a_busy_sandbox(
        self, harness, db_session, add_sandbox
    ):
        row = await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        row.last_active_at = datetime.now(UTC) - 21 * MINUTE
        await db_session.commit()
        container = harness.containers[harness.sandbox_id]
        container.attrs['State']['StartedAt'] = (
            datetime.now(UTC) - 2 * HOUR
        ).isoformat()
        agent_server = FakeAgentServer(error=httpx.ReadTimeout('timed out'))

        decision = await _check(
            harness, db_session, agent_server, health_check_path='/health'
        )

        assert decision.action == Action.NOTHING
        assert [url.rsplit('/', 1)[-1] for url in agent_server.urls] == ['health']
        assert container.status == 'running'
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.RUNNING
        due = await find_due_sandbox_ids(
            db_session,
            DOCKER_BACKEND,
            SandboxLifecycleSettings(),
            now=datetime.now(UTC),
            limit=10,
        )
        assert due == [harness.sandbox_id]

    @pytest.mark.parametrize('harness', ['docker', 'k8s-agent-sandbox'], indirect=True)
    async def test_a_pause_the_provider_skips_is_not_logged_as_paused(
        self, harness, db_session, add_sandbox
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        if isinstance(harness, DockerHarness):
            harness.containers[harness.sandbox_id].status = 'dead'
        else:
            harness.k8s.add_claim(ready=FAILED_BEFORE_A_POD, sandbox_name=None)

        with patch.object(tasks._logger, 'info') as info:
            decision = await _check(harness, db_session, FakeAgentServer())

        assert decision.action == Action.PAUSE
        assert _messages(info) == ['sandbox_lifecycle.pause_skipped']
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.RUNNING
        assert harness.pause_calls() == 0

    async def test_a_pause_the_provider_fails_is_logged_as_failed(
        self, harness, db_session, add_sandbox
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=13 * HOUR)
        harness.break_transitions()

        with (
            patch.object(tasks._logger, 'info') as info,
            patch.object(tasks._logger, 'warning') as warning,
        ):
            decision = await _check(harness, db_session, FakeAgentServer())

        assert decision.action == Action.PAUSE
        assert _messages(warning) == ['sandbox_lifecycle.pause_failed']
        assert _messages(info) == []
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.RUNNING

    async def test_a_pause_the_provider_made_is_recorded(
        self, harness, db_session, add_sandbox
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=True, ago=2 * HOUR)

        decision = await _check(harness, db_session, FakeAgentServer())

        assert decision.action == Action.RECORD_PAUSE
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.PAUSED

    async def test_a_sandbox_paused_for_ten_days_is_deleted(
        self, harness, db_session, add_sandbox
    ):
        await add_sandbox(LifecycleState.PAUSED, live_paused=True, ago=10 * DAY)

        decision = await _check(harness, db_session, FakeAgentServer())

        assert decision.action == Action.DELETE
        assert await _reload(db_session, harness.sandbox_id) is None
        assert harness.provider_calls() > 0

    async def test_a_sandbox_changing_right_now_is_left_alone(
        self, harness, db_session, add_sandbox, async_session_maker
    ):
        await add_sandbox(LifecycleState.PAUSED, live_paused=True, ago=10 * DAY)

        async with async_session_maker() as other_session:
            await other_session.execute(
                text('SELECT id FROM v1_remote_sandbox WHERE id = :id FOR UPDATE'),
                {'id': harness.sandbox_id},
            )
            decision = await _check(harness, db_session, FakeAgentServer())

        assert decision is None
        assert harness.provider_calls() == 0

    async def test_a_sandbox_without_a_row_is_left_alone(self, harness, db_session):
        assert await _check(harness, db_session, FakeAgentServer()) is None


def _conversations_info_service(conversations: list[AppConversationInfo]) -> AsyncMock:
    """A conversation info service whose search returns ``conversations``."""
    service = AsyncMock()
    service.search_app_conversation_info.return_value = SimpleNamespace(
        items=list(conversations), next_page_id=None
    )
    return service


def _conversation(
    sandbox_id: str, *, workspace_path: str | None = None
) -> AppConversationInfo:
    tags = {}
    if workspace_path is not None:
        tags['archiveworkspacepath'] = workspace_path
    return AppConversationInfo(
        sandbox_id=sandbox_id,
        created_by_user_id=OWNER_ID,
        tags=tags,
    )


class TestCheckArchivesBeforeReap:
    """The idle/expiry reap path captures every conversation's workspace before
    pausing or deleting the sandbox, so self-hosted installs do not lose work.
    """

    async def test_pause_captures_each_conversation_before_stopping(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        conv_a = _conversation(harness.sandbox_id, workspace_path='/workspace')
        conv_b = _conversation(harness.sandbox_id, workspace_path='/workspace/sub')
        info_service = _conversations_info_service([conv_a, conv_b])
        archive_calls: list[dict] = []

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            archive_calls.append(
                {
                    'sandbox_id': sandbox_id,
                    'conversation_id': conversation_id,
                    'workspace_path': workspace_path,
                }
            )
            return True

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer(idle_time=30 * 60)  # type: ignore[assignment]
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]

        decision = await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == Action.PAUSE
        assert {c['conversation_id'] for c in archive_calls} == {
            conv_a.id.hex,
            conv_b.id.hex,
        }
        assert all(c['workspace_path'] for c in archive_calls)
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.PAUSED
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED

    async def test_delete_captures_each_conversation_before_tearing_down(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        await add_sandbox(LifecycleState.PAUSED, live_paused=True, ago=10 * DAY)
        conv = _conversation(harness.sandbox_id, workspace_path='/workspace')
        info_service = _conversations_info_service([conv])
        captured: list[str] = []

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            captured.append(conversation_id)
            return True

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer()  # type: ignore[assignment]
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]

        decision = await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == Action.DELETE
        assert captured == [conv.id.hex]
        assert await _reload(db_session, harness.sandbox_id) is None

    async def test_required_archive_failure_still_pauses(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_REQUIRED', 'true')
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        info_service = _conversations_info_service(
            [_conversation(harness.sandbox_id, workspace_path='/workspace')]
        )

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            return False  # REQUIRED capture failed

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer(idle_time=30 * 60)  # type: ignore[assignment]
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]

        decision = await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == Action.PAUSE
        # Pausing keeps the workspace; only the delete waits for a capture.
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.PAUSED
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED

    async def test_required_archive_failure_defers_the_delete(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_REQUIRED', 'true')
        await add_sandbox(LifecycleState.PAUSED, live_paused=True, ago=10 * DAY)
        info_service = _conversations_info_service(
            [_conversation(harness.sandbox_id, workspace_path='/workspace')]
        )

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            return False

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer()  # type: ignore[assignment]
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]

        decision = await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == Action.DELETE
        # Row + container kept for the retry.
        assert await _reload(db_session, harness.sandbox_id) is not None
        if isinstance(harness, DockerHarness):
            assert harness.sandbox_id in harness.containers

    async def test_best_effort_failure_does_not_block_the_pause(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        # REQUIRED off: archiving is best-effort, so archive_conversation_workspace
        # returns True even when the capture itself failed (the real contract).
        monkeypatch.delenv('RUNTIME_FILE_ARCHIVE_REQUIRED', raising=False)
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        info_service = _conversations_info_service(
            [_conversation(harness.sandbox_id, workspace_path='/workspace')]
        )

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            return True  # best-effort: capture failed but the reap may proceed

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer(idle_time=30 * 60)  # type: ignore[assignment]
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]

        decision = await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == Action.PAUSE
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED

    async def test_archive_step_skipped_when_archiving_disabled(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'false')
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        # Even with conversations present, the archive step is a no-op.
        info_service = _conversations_info_service(
            [_conversation(harness.sandbox_id, workspace_path='/workspace')]
        )

        async def _fail(*args, **kwargs):
            raise AssertionError('archive_conversation_workspace must not be called')

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer(idle_time=30 * 60)  # type: ignore[assignment]
        service.archive_conversation_workspace = _fail  # type: ignore[assignment]

        decision = await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == Action.PAUSE
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED
        info_service.search_app_conversation_info.assert_not_called()

    async def test_no_conversations_proceeds_to_pause(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        info_service = _conversations_info_service([])

        async def _fail(*args, **kwargs):
            raise AssertionError('no conversations to capture')

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer(idle_time=30 * 60)  # type: ignore[assignment]
        service.archive_conversation_workspace = _fail  # type: ignore[assignment]

        decision = await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == Action.PAUSE
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED

    async def test_lookup_failure_blocks_reap_only_when_required(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_REQUIRED', 'true')
        await add_sandbox(LifecycleState.PAUSED, live_paused=True, ago=10 * DAY)
        info_service = AsyncMock()
        info_service.search_app_conversation_info.side_effect = RuntimeError('db gone')

        async def _fail(*args, **kwargs):
            raise AssertionError('must not capture when lookup failed')

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer()  # type: ignore[assignment]
        service.archive_conversation_workspace = _fail  # type: ignore[assignment]

        decision = await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == Action.DELETE
        # REQUIRED + lookup failure: keep the sandbox for a retry.
        assert await _reload(db_session, harness.sandbox_id) is not None

    async def test_slow_best_effort_capture_does_not_wedge_the_pause(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        # Regression: a capture slower than the per-capture budget must NOT
        # escape the archive step and cancel the check job's timeout, or the
        # pause never runs (the bot's blocking finding). Best-effort mode
        # treats the timeout as a capture failure and proceeds to pause.
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        monkeypatch.delenv('RUNTIME_FILE_ARCHIVE_REQUIRED', raising=False)
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        info_service = _conversations_info_service(
            [_conversation(harness.sandbox_id, workspace_path='/workspace')]
        )

        async def _slow_archive(
            sandbox_id, *, conversation_id=None, workspace_path=None
        ):
            # Slower than the per-capture budget the test patches in below.
            await asyncio.sleep(5)
            return True

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer(idle_time=30 * 60)  # type: ignore[assignment]
        service.archive_conversation_workspace = _slow_archive  # type: ignore[assignment]

        with (
            patch.object(tasks, 'ARCHIVE_CAPTURE_TIMEOUT_SECONDS', 0.05),
            patch.object(tasks, 'ARCHIVE_STEP_BUDGET_SECONDS', 0.1),
        ):
            decision = await _check(
                harness,
                db_session,
                service.httpx_client,
                sandbox_service=service,
                conversation_info_service=info_service,
            )

        assert decision.action == Action.PAUSE
        # Best-effort timeout -> the pause proceeded instead of wedging.
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED

    async def test_slow_required_capture_still_pauses(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_REQUIRED', 'true')
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        info_service = _conversations_info_service(
            [_conversation(harness.sandbox_id, workspace_path='/workspace')]
        )

        async def _slow_archive(
            sandbox_id, *, conversation_id=None, workspace_path=None
        ):
            await asyncio.sleep(5)
            return True

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer(idle_time=30 * 60)  # type: ignore[assignment]
        service.archive_conversation_workspace = _slow_archive  # type: ignore[assignment]

        with (
            patch.object(tasks, 'ARCHIVE_CAPTURE_TIMEOUT_SECONDS', 0.05),
            patch.object(tasks, 'ARCHIVE_STEP_BUDGET_SECONDS', 0.1),
        ):
            decision = await _check(
                harness,
                db_session,
                service.httpx_client,
                sandbox_service=service,
                conversation_info_service=info_service,
            )

        assert decision.action == Action.PAUSE
        row = await _reload(db_session, harness.sandbox_id)
        assert row.lifecycle_state == LifecycleState.PAUSED
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED

    async def test_step_budget_bounds_many_slow_captures(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        # A grouped sandbox with many conversations, each capture fast enough to
        # fit its per-capture budget but together blowing the step budget. The
        # step budget bounds the whole archive step so the pause is not wedged.
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        monkeypatch.delenv('RUNTIME_FILE_ARCHIVE_REQUIRED', raising=False)
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        conversations = [
            _conversation(harness.sandbox_id, workspace_path='/workspace')
            for _ in range(10)
        ]
        info_service = _conversations_info_service(conversations)

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            # Each capture fits its per-capture budget, but 10 * 0.04 > step
            # budget, so the step budget fires mid-way.
            await asyncio.sleep(0.04)
            return True

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer(idle_time=30 * 60)  # type: ignore[assignment]
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]

        with (
            patch.object(tasks, 'ARCHIVE_CAPTURE_TIMEOUT_SECONDS', 0.1),
            patch.object(tasks, 'ARCHIVE_STEP_BUDGET_SECONDS', 0.05),
        ):
            decision = await _check(
                harness,
                db_session,
                service.httpx_client,
                sandbox_service=service,
                conversation_info_service=info_service,
            )

        assert decision.action == Action.PAUSE
        # Step budget fired -> best-effort proceeds to pause (no wedge).
        assert await _live_status(harness, db_session) == SandboxStatus.PAUSED


def _write_capture(
    root, sandbox_id: str, conversation_id: str, started: datetime, formats
) -> None:
    stamp = started.strftime('%Y%m%dT%H%M%SZ')
    folder = root / 'workspace-archives' / sandbox_id / conversation_id
    folder.mkdir(parents=True, exist_ok=True)
    for suffix in formats:
        (folder / f'{stamp}.{suffix}').write_bytes(b'archive')
        (folder / f'{stamp}.{suffix}.manifest.json').write_text('{}')


@pytest.fixture
def archive_root(tmp_path, monkeypatch):
    monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
    monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_REQUIRED', 'true')
    monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_STORE_TYPE', 'local')
    monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_BUCKET', str(tmp_path))
    return tmp_path


async def _idle_paused_row(add_sandbox, db_session, *, active_before_pause=HOUR):
    row = await add_sandbox(LifecycleState.PAUSED, live_paused=True, ago=10 * DAY)
    row.last_active_at = row.state_changed_at - active_before_pause
    await db_session.commit()
    return row


class TestDeleteReusesThePauseCapture:
    """A delete skips conversations the pausing check already captured in full."""

    async def _delete(self, harness, db_session, conversations):
        captured: list[str] = []

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            captured.append(conversation_id)
            return True

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer()  # type: ignore[assignment]
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]
        decision = await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=_conversations_info_service(conversations),
        )
        assert decision.action == Action.DELETE
        assert await _reload(db_session, harness.sandbox_id) is None
        return captured

    async def test_skips_conversations_captured_by_the_pause(
        self, harness, db_session, add_sandbox, archive_root
    ):
        row = await _idle_paused_row(add_sandbox, db_session)
        captured_at_pause = _conversation(harness.sandbox_id, workspace_path='/w/a')
        not_captured = _conversation(harness.sandbox_id, workspace_path='/w/b')
        _write_capture(
            archive_root,
            harness.sandbox_id,
            captured_at_pause.id.hex,
            row.state_changed_at - timedelta(seconds=30),
            ['patch', 'tar.gz'],
        )

        captured = await self._delete(
            harness, db_session, [captured_at_pause, not_captured]
        )

        assert captured == [not_captured.id.hex]

    @pytest.mark.parametrize(
        'capture_offset, active_before_pause',
        [
            (-HOUR, HOUR),
            (timedelta(seconds=30), HOUR),
            (-timedelta(seconds=30), timedelta(seconds=10)),
        ],
        ids=['predates-the-pausing-check', 'after-the-pause', 'before-it-last-ran'],
    )
    async def test_recaptures_when_the_capture_is_not_the_pausing_one(
        self,
        harness,
        db_session,
        add_sandbox,
        archive_root,
        capture_offset,
        active_before_pause,
    ):
        row = await _idle_paused_row(
            add_sandbox, db_session, active_before_pause=active_before_pause
        )
        conv = _conversation(harness.sandbox_id, workspace_path='/w/a')
        _write_capture(
            archive_root,
            harness.sandbox_id,
            conv.id.hex,
            row.state_changed_at + capture_offset,
            ['patch', 'tar.gz'],
        )

        assert await self._delete(harness, db_session, [conv]) == [conv.id.hex]

    async def test_recaptures_when_a_format_is_missing(
        self, harness, db_session, add_sandbox, archive_root
    ):
        row = await _idle_paused_row(add_sandbox, db_session)
        conv = _conversation(harness.sandbox_id, workspace_path='/w/a')
        _write_capture(
            archive_root,
            harness.sandbox_id,
            conv.id.hex,
            row.state_changed_at - timedelta(seconds=30),
            ['patch'],
        )

        assert await self._delete(harness, db_session, [conv]) == [conv.id.hex]

    async def test_recaptures_when_the_store_cannot_be_listed(
        self, harness, db_session, add_sandbox, archive_root, monkeypatch
    ):
        row = await _idle_paused_row(add_sandbox, db_session)
        conv = _conversation(harness.sandbox_id, workspace_path='/w/a')
        _write_capture(
            archive_root,
            harness.sandbox_id,
            conv.id.hex,
            row.state_changed_at - timedelta(seconds=30),
            ['patch', 'tar.gz'],
        )
        monkeypatch.setattr(
            workspace_archive,
            'latest_complete_capture_at',
            Mock(side_effect=OSError('store unreachable')),
        )

        assert await self._delete(harness, db_session, [conv]) == [conv.id.hex]


class TestPauseThenDelete:
    """A delete reuses the pausing check's capture only while it is final."""

    async def _run(self, harness, db_session, archive_root, conv, *, now):
        captured: list[str] = []

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            captured.append(conversation_id)
            _write_capture(
                archive_root,
                sandbox_id,
                conversation_id,
                datetime.now(UTC),
                ['patch', 'tar.gz'],
            )
            return True

        service = harness.service(db_session)
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]
        decision = await _check(
            harness,
            db_session,
            FakeAgentServer(idle_time=30 * 60),
            sandbox_service=service,
            conversation_info_service=_conversations_info_service([conv]),
            now=now,
        )
        await db_session.commit()
        return decision, captured

    async def test_reuses_the_capture_of_an_idle_pause(
        self, harness, db_session, add_sandbox, archive_root
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        conv = _conversation(harness.sandbox_id, workspace_path='/w/a')

        paused, at_pause = await self._run(
            harness, db_session, archive_root, conv, now=datetime.now(UTC)
        )
        deleted, at_delete = await self._run(
            harness, db_session, archive_root, conv, now=datetime.now(UTC) + 11 * DAY
        )

        assert (paused.action, paused.reason) == (Action.PAUSE, Reason.IDLE)
        assert at_pause == [conv.id.hex]
        assert deleted.action == Action.DELETE
        assert at_delete == []

    async def test_recaptures_after_a_resume_and_a_pause_that_did_not_capture(
        self, harness, db_session, add_sandbox, archive_root
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        conv = _conversation(harness.sandbox_id, workspace_path='/w/a')
        await self._run(harness, db_session, archive_root, conv, now=datetime.now(UTC))
        service = harness.service(db_session)
        assert await service.resume_sandbox(harness.sandbox_id)
        await db_session.commit()
        assert await service.pause_sandbox(harness.sandbox_id)
        await db_session.commit()

        deleted, at_delete = await self._run(
            harness, db_session, archive_root, conv, now=datetime.now(UTC) + 11 * DAY
        )

        assert deleted.action == Action.DELETE
        assert at_delete == [conv.id.hex]

    async def test_recaptures_after_a_max_session_pause(
        self, harness, db_session, add_sandbox, archive_root
    ):
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=13 * HOUR)
        conv = _conversation(harness.sandbox_id, workspace_path='/w/a')

        paused, at_pause = await self._run(
            harness, db_session, archive_root, conv, now=datetime.now(UTC)
        )
        deleted, at_delete = await self._run(
            harness, db_session, archive_root, conv, now=datetime.now(UTC) + 11 * DAY
        )

        assert (paused.action, paused.reason) == (Action.PAUSE, Reason.MAX_SESSION)
        assert at_pause == [conv.id.hex]
        assert deleted.action == Action.DELETE
        assert at_delete == [conv.id.hex]


class TestArchivingDisabled:
    @pytest.mark.parametrize(
        'state, live_paused, ago, action',
        [
            (LifecycleState.RUNNING, False, 2 * HOUR, Action.PAUSE),
            (LifecycleState.RUNNING, False, 13 * HOUR, Action.PAUSE),
            (LifecycleState.PAUSED, True, 10 * DAY, Action.DELETE),
        ],
        ids=['idle-pause', 'max-session-pause', 'delete'],
    )
    async def test_reads_no_conversation_and_no_store(
        self,
        harness,
        db_session,
        add_sandbox,
        monkeypatch,
        state,
        live_paused,
        ago,
        action,
    ):
        monkeypatch.delenv('RUNTIME_FILE_ARCHIVE_ENABLED', raising=False)
        row = await add_sandbox(state, live_paused=live_paused, ago=ago)
        last_active_at = row.last_active_at
        info_service = _conversations_info_service(
            [_conversation(harness.sandbox_id, workspace_path='/w/a')]
        )
        listing = Mock(side_effect=AssertionError('listed the archive store'))
        monkeypatch.setattr(
            workspace_archive, 'latest_complete_capture_at', listing, raising=False
        )
        service = harness.service(db_session)
        service.archive_conversation_workspace = AsyncMock(return_value=True)  # type: ignore[method-assign]

        decision = await _check(
            harness,
            db_session,
            FakeAgentServer(idle_time=30 * 60),
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == action
        info_service.search_app_conversation_info.assert_not_awaited()
        service.archive_conversation_workspace.assert_not_awaited()
        listing.assert_not_called()
        row = await _reload(db_session, harness.sandbox_id)
        if action == Action.PAUSE:
            assert row.last_active_at == last_active_at


class _ListingStore:
    def __init__(self, names: list[str]):
        self.names = names
        self.paths: list[str] = []

    def list(self, path: str) -> list[str]:
        self.paths.append(path)
        return self.names


class TestLatestCompleteCapture:
    @pytest.mark.parametrize(
        'archive_format, leaves, expected',
        [
            (
                'both',
                [
                    '20261201T100000Z.patch',
                    '20261201T100000Z.patch.manifest.json',
                    '20261201T100000Z.tar.gz',
                    '20261201T100000Z.tar.gz.manifest.json',
                    '20261202T100000Z.patch',
                    '20261202T100000Z.patch.manifest.json',
                    '20261202T100000Z.tar.gz',
                ],
                datetime(2026, 12, 1, 10, tzinfo=UTC),
            ),
            (
                'both',
                [
                    '20261203T100000Z.patch.manifest.json',
                    '20261203T100000Z.tar.gz.manifest.json',
                    '20261201T100000Z.patch.manifest.json',
                    '20261201T100000Z.tar.gz.manifest.json',
                ],
                datetime(2026, 12, 3, 10, tzinfo=UTC),
            ),
            (
                'git-delta',
                [
                    '20261201T100000Z.patch.manifest.json',
                    '20261202T100000Z.patch.manifest.json',
                ],
                datetime(2026, 12, 2, 10, tzinfo=UTC),
            ),
            (
                'both',
                ['latest.patch.manifest.json', 'latest.tar.gz.manifest.json', 'old/'],
                None,
            ),
            ('both', [], None),
            ('zip', ['20261201T100000Z.patch.manifest.json'], None),
        ],
        ids=[
            'newest-is-partial',
            'newest-complete-wins',
            'one-format',
            'unparseable',
            'empty',
            'unsupported-format',
        ],
    )
    def test_finds_the_newest_capture_of_every_format(
        self, monkeypatch, archive_format, leaves, expected
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_BUCKET', 'bucket')
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_FORMAT', archive_format)
        prefix = 'workspace-archives/sandbox/conversation'
        store = _ListingStore([f'{prefix}/{leaf}' for leaf in leaves])
        monkeypatch.setattr(workspace_archive, '_get_archive_file_store', lambda: store)

        assert (
            workspace_archive.latest_complete_capture_at('sandbox', 'conversation')
            == expected
        )
        if archive_format != 'zip':
            assert store.paths == [prefix]

    async def test_reads_back_what_the_archive_writes(self, archive_root, monkeypatch):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENRICH', 'false')

        class _ArchiveEndpoint:
            @contextlib.asynccontextmanager
            async def stream(self, method, url, **kwargs):
                async def _body():
                    yield b'archive'

                yield SimpleNamespace(status_code=200, headers={}, aiter_bytes=_body)

        before = datetime.now(UTC).replace(microsecond=0)
        assert await workspace_archive.archive_workspace(
            _ArchiveEndpoint(),  # type: ignore[arg-type]
            {'url': 'http://agent-server', 'session_api_key': 'key'},
            'sandbox',
            archive_path='/workspace',
            conversation_id='conversation',
        )

        captured_at = workspace_archive.latest_complete_capture_at(
            'sandbox', 'conversation'
        )
        assert captured_at is not None
        assert before <= captured_at <= datetime.now(UTC)


class TestArchiveLooksPastTheFirstPage:
    @pytest.mark.parametrize('harness', ['docker'], indirect=True)
    async def test_captures_conversations_on_every_page(
        self, harness, db_session, add_sandbox, monkeypatch
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        first = _conversation(harness.sandbox_id, workspace_path='/w/a')
        second = _conversation(harness.sandbox_id, workspace_path='/w/b')
        info_service = AsyncMock()
        info_service.search_app_conversation_info.side_effect = [
            SimpleNamespace(items=[first], next_page_id='next'),
            SimpleNamespace(items=[second], next_page_id=None),
        ]
        captured: list[str] = []

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            captured.append(conversation_id)
            return True

        service = harness.service(db_session)
        service.httpx_client = FakeAgentServer(idle_time=30 * 60)  # type: ignore[assignment]
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]

        await _check(
            harness,
            db_session,
            service.httpx_client,
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert captured == [first.id.hex, second.id.hex]
        pages = [
            call.kwargs['page_id']
            for call in info_service.search_app_conversation_info.call_args_list
        ]
        assert pages == [None, 'next']

    @pytest.mark.parametrize('harness', ['docker'], indirect=True)
    @pytest.mark.parametrize('count', [0, 1, 100, 101, 250])
    async def test_captures_every_stored_conversation_once(
        self, harness, db_session, add_sandbox, monkeypatch, count
    ):
        monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
        await add_sandbox(LifecycleState.RUNNING, live_paused=False, ago=2 * HOUR)
        info_service = SQLAppConversationInfoService(
            db_session=db_session, user_context=ADMIN
        )
        stored = [
            _conversation(harness.sandbox_id, workspace_path='/w') for _ in range(count)
        ]
        for conv in stored:
            await info_service.save_app_conversation_info(conv)
        captured: list[str] = []

        async def _archive(sandbox_id, *, conversation_id=None, workspace_path=None):
            captured.append(conversation_id)
            return True

        service = harness.service(db_session)
        service.archive_conversation_workspace = _archive  # type: ignore[assignment]

        decision = await _check(
            harness,
            db_session,
            FakeAgentServer(idle_time=30 * 60),
            sandbox_service=service,
            conversation_info_service=info_service,
        )

        assert decision.action == Action.PAUSE
        assert sorted(captured) == sorted(conv.id.hex for conv in stored)


class TestSweep:
    @pytest.fixture
    def connector(self):
        connector = InMemoryConnector()
        with app.replace_connector(connector):
            yield connector

    def _queued(self, connector) -> list[str]:
        return sorted(job['args']['sandbox_id'] for job in connector.jobs.values())

    async def test_runs_every_minute(self):
        schedules = {
            periodic_task.task.name: periodic_task.cron
            for periodic_task in app.periodic_registry.periodic_tasks.values()
        }

        assert schedules['sandbox_lifecycle:sweep'] == '* * * * *'

    async def test_queues_one_check_per_sandbox(self, connector):
        await tasks.queue_checks(['sb-1', 'sb-2'])
        await tasks.queue_checks(['sb-1', 'sb-3'])

        assert self._queued(connector) == ['sb-1', 'sb-2', 'sb-3']
        assert {job['task_name'] for job in connector.jobs.values()} == {
            'sandbox_lifecycle:check'
        }

    async def test_queues_checks_for_the_due_sandboxes(self, connector, db_session):
        now = datetime.now(UTC)
        for sandbox_id, ago in [('due', 2 * HOUR), ('active', timedelta())]:
            db_session.add(
                StoredSandbox(
                    id=sandbox_id,
                    backend=DOCKER_BACKEND,
                    sandbox_spec_id='spec',
                    state_changed_at=now - ago,
                    last_active_at=now - ago,
                )
            )
        await db_session.flush()

        @contextlib.asynccontextmanager
        async def _services():
            yield db_session, None, _no_conversations_info_service()

        with (
            patch.object(
                tasks,
                '_managed_backends',
                return_value=[DockerSandboxServiceInjector()],
            ),
            patch.object(tasks, '_services', _services),
        ):
            await tasks.sweep(None, 0)

        assert self._queued(connector) == ['due']

    async def test_skips_providers_that_do_their_own_cleanup(self, connector):
        config = SimpleNamespace(
            sandbox_providers=[
                RemoteSandboxServiceInjector(
                    api_url='http://runtime-api', api_key='key'
                )
            ]
        )

        with (
            patch('openhands.app_server.config.get_global_config', return_value=config),
            patch.object(tasks, '_services') as services,
        ):
            await tasks.sweep(None, 0)

        services.assert_not_called()
        assert connector.jobs == {}

    async def test_a_check_skips_a_provider_that_does_its_own_cleanup(self):
        @contextlib.asynccontextmanager
        async def services():
            yield AsyncMock(), Mock(spec=RemoteSandboxService), None

        with (
            patch.object(tasks, '_services', services),
            patch.object(tasks, 'check_sandbox') as check_sandbox,
        ):
            await tasks.check('sb-1')

        check_sandbox.assert_not_called()

    async def test_sweeps_every_provider_the_app_manages(
        self, async_session_maker, connector
    ):
        long_ago = datetime.now(UTC) - timedelta(days=1)
        async with async_session_maker() as db_session:
            for sandbox_id, backend in (('e2b-1', 'e2b'), ('docker-1', 'docker')):
                db_session.add(
                    StoredSandbox(
                        id=sandbox_id,
                        backend=backend,
                        created_by_user_id=OWNER_ID,
                        sandbox_spec_id='spec',
                        lifecycle_state=LifecycleState.RUNNING,
                        state_changed_at=long_ago,
                        last_active_at=long_ago,
                    )
                )
            await db_session.commit()

        @contextlib.asynccontextmanager
        async def services():
            async with async_session_maker() as db_session:
                yield db_session, None, None

        providers = [E2BSandboxServiceInjector(), DockerSandboxServiceInjector()]
        with (
            patch.object(tasks, '_managed_backends', return_value=providers),
            patch.object(tasks, '_services', services),
        ):
            await tasks.sweep(None, 0)

        assert self._queued(connector) == ['docker-1', 'e2b-1']


class TestPauseRunningSandboxes:
    async def test_pauses_every_running_sandbox_despite_one_failure(
        self, async_session_maker
    ):
        harness = DockerHarness()
        now = datetime.now(UTC)
        rows = {
            'oh-test-a': LifecycleState.RUNNING,
            'oh-test-b': LifecycleState.RUNNING,
            'oh-test-broken': LifecycleState.RUNNING,
            'oh-test-paused': LifecycleState.PAUSED,
        }
        async with async_session_maker() as db_session:
            for sandbox_id, state in rows.items():
                db_session.add(
                    StoredSandbox(
                        id=sandbox_id,
                        backend=DOCKER_BACKEND,
                        created_by_user_id=OWNER_ID,
                        sandbox_spec_id='test-image:latest',
                        lifecycle_state=state,
                        state_changed_at=now,
                        last_active_at=now,
                    )
                )
                harness.containers[sandbox_id] = FakeContainer(
                    sandbox_id,
                    'running' if state == LifecycleState.RUNNING else 'exited',
                )
            await db_session.commit()
        # Not an error the provider handles, so it reaches the shutdown pause.
        harness.containers['oh-test-broken'].fail_with = RuntimeError('daemon gone')

        @contextlib.asynccontextmanager
        async def _services():
            async with async_session_maker() as db_session:
                yield (
                    db_session,
                    harness.service(db_session),
                    _no_conversations_info_service(),
                )
                await db_session.commit()

        with (
            patch.object(
                tasks,
                '_managed_backends',
                return_value=[DockerSandboxServiceInjector()],
            ),
            patch.object(tasks, '_services', _services),
        ):
            await tasks.pause_running_sandboxes(DOCKER_BACKEND)

        assert {
            sandbox_id: container.status
            for sandbox_id, container in harness.containers.items()
        } == {
            'oh-test-a': 'exited',
            'oh-test-b': 'exited',
            'oh-test-broken': 'running',
            'oh-test-paused': 'exited',
        }
        looked_up = [c.args[0] for c in harness.client.containers.get.call_args_list]
        assert 'oh-test-paused' not in looked_up
        async with async_session_maker() as db_session:
            result = await db_session.execute(
                select(StoredSandbox.id, StoredSandbox.lifecycle_state)
            )
            assert dict(result.all()) == {
                'oh-test-a': LifecycleState.PAUSED,
                'oh-test-b': LifecycleState.PAUSED,
                'oh-test-broken': LifecycleState.RUNNING,
                'oh-test-paused': LifecycleState.PAUSED,
            }

    async def test_pauses_sandboxes_at_the_same_time(self, async_session_maker):
        # Each stop blocks until the other one starts, so only parallel pauses finish.
        barrier = threading.Barrier(2, timeout=5)

        class MeetingContainer(FakeContainer):
            def stop(self, timeout=None):
                barrier.wait()
                super().stop(timeout)

        harness = DockerHarness()
        await _seed_running(
            async_session_maker, harness, ['oh-test-a', 'oh-test-b'], MeetingContainer
        )

        await _pause_running(async_session_maker, harness)

        assert {c.status for c in harness.containers.values()} == {'exited'}

    @pytest.mark.parametrize(
        'error',
        [APIError('stop refused'), RuntimeError('daemon gone')],
        ids=['refused', 'unexpected'],
    )
    async def test_logs_each_sandbox_it_could_not_pause(
        self, async_session_maker, caplog, error
    ):
        harness = DockerHarness()
        await _seed_running(
            async_session_maker, harness, ['oh-test-ok', 'oh-test-stuck']
        )
        harness.containers['oh-test-stuck'].fail_with = error

        with caplog.at_level(logging.WARNING, logger=tasks._logger.name):
            await _pause_running(async_session_maker, harness)

        failed = [
            record.sandbox_id
            for record in caplog.records
            if record.getMessage() == 'sandbox_lifecycle.pause_failed'
        ]
        assert failed == ['oh-test-stuck']

    async def test_leaves_running_sandboxes_of_other_backends_alone(
        self, async_session_maker
    ):
        harness = DockerHarness()
        await _seed_running(async_session_maker, harness, ['oh-test-docker'])
        await _seed_running(
            async_session_maker, harness, ['oh-test-e2b'], backend='e2b'
        )

        service_sessions = await _pause_running(async_session_maker, harness)

        # One session lists the running rows, then one per Docker sandbox.
        assert service_sessions == 2
        assert harness.containers['oh-test-docker'].status == 'exited'
        assert harness.containers['oh-test-e2b'].status == 'running'


async def _seed_running(
    async_session_maker,
    harness,
    sandbox_ids,
    container_cls=FakeContainer,
    backend=DOCKER_BACKEND,
):
    now = datetime.now(UTC)
    async with async_session_maker() as db_session:
        for sandbox_id in sandbox_ids:
            db_session.add(
                StoredSandbox(
                    id=sandbox_id,
                    backend=backend,
                    created_by_user_id=OWNER_ID,
                    sandbox_spec_id='test-image:latest',
                    lifecycle_state=LifecycleState.RUNNING,
                    state_changed_at=now,
                    last_active_at=now,
                )
            )
            harness.containers[sandbox_id] = container_cls(sandbox_id, 'running')
        await db_session.commit()


async def _pause_running(async_session_maker, harness) -> int:
    """Run the shutdown pause. Returns how many service sessions it opened."""
    opened = 0

    @contextlib.asynccontextmanager
    async def _services():
        nonlocal opened
        opened += 1
        async with async_session_maker() as db_session:
            yield (
                db_session,
                harness.service(db_session),
                _no_conversations_info_service(),
            )
            await db_session.commit()

    with (
        patch.object(
            tasks, '_managed_backends', return_value=[DockerSandboxServiceInjector()]
        ),
        patch.object(tasks, '_services', _services),
    ):
        await tasks.pause_running_sandboxes(DOCKER_BACKEND)
    return opened
