"""Several sandbox providers at once: one active, the others keep-only."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from openhands.app_server.config import config_from_env, get_sandbox_service
from openhands.app_server.sandbox.docker_sandbox_service import (
    DockerSandboxServiceInjector,
)
from openhands.app_server.sandbox.docker_sandbox_spec_service import (
    DockerSandboxSpecServiceInjector,
)
from openhands.app_server.sandbox.dynamic_remote_sandbox_spec_service import (
    DynamicRemoteSandboxSpecService,
)
from openhands.app_server.sandbox.e2b_sandbox_service import (
    E2BSandboxService,
    E2BSandboxServiceInjector,
)
from openhands.app_server.sandbox.remote_sandbox_service import (
    RemoteSandboxService,
    RemoteSandboxServiceInjector,
)
from openhands.app_server.sandbox.routing_sandbox_service import (
    RoutingSandboxService,
    RoutingSandboxSpecService,
    active_provider,
    provider_of,
    spec_service_of,
)
from openhands.app_server.sandbox.sandbox_models import (
    SandboxInfo,
    SandboxPage,
    SandboxRecord,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_service import SandboxService
from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from openhands.app_server.services.db_session_injector import DB_SESSION_ATTR
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.specifiy_user_context import ADMIN, USER_CONTEXT_ATTR

OWNER_ID = 'user-1'


@dataclass
class FakeProvider(SandboxService):
    """A provider that keeps its sandboxes in a dict and records each call."""

    name: str
    sandboxes: dict[str, SandboxStatus] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    created_at: dict[str, datetime] = field(default_factory=dict)

    def _info(self, sandbox_id: str) -> SandboxInfo | None:
        status = self.sandboxes.get(sandbox_id)
        if status is None:
            return None
        return SandboxInfo(
            id=sandbox_id,
            created_by_user_id=OWNER_ID,
            sandbox_spec_id=f'{self.name}-spec',
            status=status,
            session_api_key=f'key-{sandbox_id}',
            created_at=self.created_at.get(
                sandbox_id, datetime(2026, 1, 1, tzinfo=UTC)
            ),
        )

    async def search_sandboxes(
        self, page_id: str | None = None, limit: int = 100
    ) -> SandboxPage:
        start = int(page_id or 0)
        ids = list(self.sandboxes)
        items = [self._info(sandbox_id) for sandbox_id in ids[start : start + limit]]
        more = start + limit < len(ids)
        return SandboxPage(
            items=items, next_page_id=str(start + limit) if more else None
        )

    async def get_sandbox(self, sandbox_id: str) -> SandboxInfo | None:
        return self._info(sandbox_id)

    async def get_sandbox_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxInfo | None:
        return self._info(session_api_key.removeprefix('key-'))

    async def get_sandbox_record_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxRecord | None:
        return await self.get_sandbox_record(session_api_key.removeprefix('key-'))

    async def get_sandbox_record_by_callback_key(
        self, callback_key: str
    ) -> SandboxRecord | None:
        return await self.get_sandbox_record(callback_key.removeprefix('callback-'))

    async def get_sandbox_record(self, sandbox_id: str) -> SandboxRecord | None:
        if sandbox_id not in self.sandboxes:
            return None
        return SandboxRecord(id=sandbox_id, created_by_user_id=OWNER_ID)

    async def start_sandbox(self, *args: Any, **kwargs: Any) -> SandboxInfo:
        sandbox_id = f'{self.name}-new'
        self.calls.append(('start', sandbox_id))
        self.sandboxes[sandbox_id] = SandboxStatus.RUNNING
        info = self._info(sandbox_id)
        assert info
        return info

    async def resume_sandbox(self, sandbox_id: str) -> bool:
        self.calls.append(('resume', sandbox_id))
        self.sandboxes[sandbox_id] = SandboxStatus.RUNNING
        return True

    async def pause_sandbox(self, sandbox_id: str) -> bool:
        self.calls.append(('pause', sandbox_id))
        self.sandboxes[sandbox_id] = SandboxStatus.PAUSED
        return True

    async def delete_sandbox(self, sandbox_id: str) -> bool:
        self.calls.append(('delete', sandbox_id))
        return self.sandboxes.pop(sandbox_id, None) is not None


@pytest.fixture
async def db_session(async_session_maker):
    async with async_session_maker() as session:
        yield session


@pytest.fixture
async def providers(db_session):
    """Two running sandboxes on the new provider, two on the old one."""
    new = FakeProvider(
        'new', {'n1': SandboxStatus.RUNNING, 'n2': SandboxStatus.RUNNING}
    )
    old = FakeProvider('old', {'o1': SandboxStatus.RUNNING, 'o2': SandboxStatus.PAUSED})
    for day, (provider, backend, sandbox_id) in enumerate(
        [
            (old, 'remote', 'o1'),
            (old, 'remote', 'o2'),
            (new, 'opensandbox', 'n1'),
            (new, 'opensandbox', 'n2'),
        ],
        start=1,
    ):
        provider.created_at[sandbox_id] = datetime(2026, 1, day, tzinfo=UTC)
        db_session.add(
            StoredSandbox(
                id=sandbox_id,
                backend=backend,
                created_by_user_id=OWNER_ID,
                sandbox_spec_id='spec',
            )
        )
    await db_session.flush()
    return new, old


def _router(providers, db_session, limit: int = 10, user_context=None):
    new, old = providers
    return RoutingSandboxService(
        active=new,
        others={'remote': old},
        db_session=db_session,
        user_context=user_context or AsyncMock(),
        max_num_sandboxes=limit,
    )


async def test_new_sandboxes_start_on_the_active_provider(providers, db_session):
    new, old = providers

    sandbox = await _router(providers, db_session).start_sandbox()

    assert sandbox.id == 'new-new'
    assert old.calls == []


@pytest.mark.parametrize(
    ('method', 'call'),
    [
        ('pause_sandbox', 'pause'),
        ('delete_sandbox', 'delete'),
        ('resume_sandbox', 'resume'),
    ],
)
async def test_an_old_sandbox_stays_on_its_provider(
    providers, db_session, method, call
):
    new, old = providers

    assert await getattr(_router(providers, db_session), method)('o2')

    assert old.calls == [(call, 'o2')]
    assert new.calls == []


async def test_finds_the_provider_of_each_sandbox(providers, db_session):
    new, old = providers
    router = _router(providers, db_session)

    assert await provider_of(router, 'o1') is old
    assert await provider_of(router, 'n1') is new
    assert await provider_of(router, 'no-such-sandbox') is new
    assert active_provider(router) is new
    # A deployment with one provider has no router.
    assert await provider_of(new, 'n1') is new
    assert active_provider(new) is new


async def test_search_covers_every_provider(providers, db_session):
    router = _router(providers, db_session)
    ids, page_id = [], None
    while True:
        page = await router.search_sandboxes(page_id=page_id, limit=1)
        ids += [sandbox.id for sandbox in page.items]
        page_id = page.next_page_id
        if page_id is None:
            break

    assert ids == ['n1', 'n2', 'o1', 'o2']


async def test_batch_get_keeps_the_order_asked_for(providers, db_session):
    found = await _router(providers, db_session).batch_get_sandboxes(
        ['o1', 'missing', 'n2', 'o2']
    )

    assert [sandbox and sandbox.id for sandbox in found] == ['o1', None, 'n2', 'o2']


@pytest.mark.parametrize('sandbox_id', ['o1', 'n1'])
async def test_a_key_works_whichever_provider_has_the_sandbox(
    providers, db_session, sandbox_id
):
    router = _router(providers, db_session)

    sandbox = await router.get_sandbox_by_session_api_key(f'key-{sandbox_id}')
    by_session = await router.get_sandbox_record_by_session_api_key(f'key-{sandbox_id}')
    by_callback = await router.get_sandbox_record_by_callback_key(
        f'callback-{sandbox_id}'
    )

    assert sandbox and sandbox.id == sandbox_id
    assert by_session and by_session.id == sandbox_id
    assert by_callback and by_callback.id == sandbox_id
    assert await router.get_sandbox_by_session_api_key('key-unknown') is None


async def test_the_running_limit_counts_every_provider(providers, db_session):
    """Three run and the limit is three, so the oldest is paused to make room."""
    new, old = providers

    await _router(providers, db_session, limit=3).start_sandbox()

    assert old.calls == [('pause', 'o1')]
    assert new.calls == [('start', 'new-new')]


async def test_resuming_an_old_sandbox_makes_room_on_the_new_provider(
    providers, db_session
):
    new, old = providers

    await _router(providers, db_session, limit=2).resume_sandbox('o2')

    assert old.calls == [('pause', 'o1'), ('resume', 'o2')]
    assert new.calls == [('pause', 'n1')]


async def test_resuming_a_running_sandbox_pauses_nothing(providers, db_session):
    new, old = providers

    await _router(providers, db_session, limit=1).resume_sandbox('o1')

    assert [call for call, _ in new.calls + old.calls] == ['resume']


async def test_the_worker_is_not_held_to_a_users_limit(providers, db_session):
    new, old = providers

    router = _router(providers, db_session, limit=1, user_context=ADMIN)
    await router.resume_sandbox('o2')

    assert old.calls == [('resume', 'o2')]
    assert new.calls == []


async def test_only_an_old_sandboxs_own_spec_comes_from_its_provider(
    providers, db_session
):
    active, other = AsyncMock(), AsyncMock()
    specs = RoutingSandboxSpecService(active, {'remote': other}, db_session)

    await specs.get_default_sandbox_spec()
    await specs.search_sandbox_specs()
    await specs.get_sandbox_spec('spec')
    await specs.resolve_existing_sandbox_spec('spec', 'n1')
    assert other.mock_calls == []

    await specs.resolve_existing_sandbox_spec('spec', 'o1')
    other.resolve_existing_sandbox_spec.assert_awaited_once_with('spec', 'o1')
    active.resolve_existing_sandbox_spec.assert_awaited_once_with('spec', 'n1')


def _specs_with_old_groups(db_session, group: str | None = None):
    """The old provider knows ``old-spec``; the new one knows only ``new-spec``."""
    active, other = AsyncMock(), AsyncMock()
    active.is_sandbox_spec_accessible.return_value = True
    active.has_egress_groups.return_value = False
    active.get_sandbox_spec.side_effect = lambda spec_id: (
        SimpleNamespace(egress_group=None) if spec_id == 'new-spec' else None
    )
    other.has_egress_groups.return_value = group is not None
    other.get_sandbox_spec.side_effect = lambda spec_id: (
        SimpleNamespace(egress_group=group) if spec_id == 'old-spec' else None
    )
    return RoutingSandboxSpecService(active, {'remote': other}, db_session)


@pytest.mark.parametrize(
    ('group', 'spec_id', 'accessible'),
    [
        # A profile that names an old spec gets the default spec instead.
        (None, 'old-spec', True),
        (None, 'removed-spec', True),
        # The default has no network limits, so these are refused.
        ('restricted', 'old-spec', False),
        ('restricted', 'removed-spec', False),
        ('restricted', 'new-spec', True),
    ],
)
async def test_a_new_sandbox_never_loses_an_egress_group(
    db_session, group, spec_id, accessible
):
    specs = _specs_with_old_groups(db_session, group)

    assert await specs.is_sandbox_spec_accessible(spec_id) is accessible
    assert await specs.has_egress_groups() is (group is not None)


async def test_finds_the_specs_of_an_old_sandbox(providers, db_session):
    active, other = AsyncMock(), AsyncMock()
    specs = RoutingSandboxSpecService(active, {'remote': other}, db_session)

    assert await spec_service_of(specs, 'o1') is other
    assert await spec_service_of(specs, 'n1') is active
    assert await spec_service_of(active, 'n1') is active


async def test_the_configured_providers_work_together(
    providers, db_session, monkeypatch
):
    """The real services, built from the env the way a request builds them."""
    monkeypatch.setenv('RUNTIME', 'e2b')
    monkeypatch.setenv('E2B_API_KEY', 'key')
    monkeypatch.setenv('ADDITIONAL_RUNTIMES', 'remote')
    monkeypatch.setenv('SANDBOX_API_KEY', 'key')
    monkeypatch.setenv('SANDBOX_REMOTE_RUNTIME_API_URL', 'http://runtime-api')
    monkeypatch.delenv('OH_SANDBOX_KIND', raising=False)
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    setattr(state, DB_SESSION_ATTR, db_session)

    with patch(
        'openhands.app_server.config.get_global_config', return_value=config_from_env()
    ):
        async with get_sandbox_service(state) as service:
            assert isinstance(service, RoutingSandboxService)
            assert isinstance(active_provider(service), E2BSandboxService)
            old = await provider_of(service, 'o1')
            assert isinstance(old, RemoteSandboxService)
            # Each provider reads its own specs.
            assert isinstance(old.sandbox_spec_service, DynamicRemoteSandboxSpecService)


class TestConfig:
    @pytest.fixture(autouse=True)
    def env(self, monkeypatch):
        for name in ('OH_SANDBOX_KIND', 'ADDITIONAL_RUNTIMES'):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv('RUNTIME', 'e2b')
        monkeypatch.setenv('SANDBOX_API_KEY', 'key')
        monkeypatch.setenv('SANDBOX_REMOTE_RUNTIME_API_URL', 'http://runtime-api')

    def test_one_provider_by_default(self):
        config = config_from_env()

        assert config.additional_sandboxes == {}
        assert config.sandbox_providers == [config.sandbox]

    def test_additional_runtimes_keep_their_sandboxes(self, monkeypatch):
        monkeypatch.setenv('ADDITIONAL_RUNTIMES', 'remote, docker,')

        config = config_from_env()

        assert [type(injector) for injector in config.sandbox_providers] == [
            E2BSandboxServiceInjector,
            RemoteSandboxServiceInjector,
            DockerSandboxServiceInjector,
        ]
        assert list(config.additional_sandboxes) == ['remote', 'docker']
        # Each one reads its own specs, not the active provider's.
        assert isinstance(
            config.additional_sandboxes['docker']._sandbox_spec,
            DockerSandboxSpecServiceInjector,
        )

    @pytest.mark.parametrize(
        ('runtime', 'additional', 'message'),
        [
            ('e2b', 'e2b', 'both RUNTIME and in ADDITIONAL_RUNTIMES'),
            ('e2b', 'process', "does not support 'process'"),
            ('process', 'docker', 'RUNTIME=process does not support'),
        ],
    )
    def test_refuses_a_setup_it_cannot_route(
        self, monkeypatch, runtime, additional, message
    ):
        monkeypatch.setenv('RUNTIME', runtime)
        monkeypatch.setenv('ADDITIONAL_RUNTIMES', additional)

        with pytest.raises(ValueError, match=message):
            config_from_env()
