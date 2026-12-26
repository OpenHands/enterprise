"""The job that keeps a tested template built for every OpenSandbox spec.

OpenSandbox and the agent server are fakes. The tables are real.
"""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from opensandbox.exceptions import SandboxApiException
from opensandbox.models.templates import TemplatePhase
from pydantic import SecretStr
from sqlalchemy import update

from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox import opensandbox_templates
from openhands.app_server.sandbox.opensandbox_api import OpenSandboxApi
from openhands.app_server.sandbox.opensandbox_sandbox_spec_service import (
    OpenSandboxSandboxSpecService,
)
from openhands.app_server.sandbox.opensandbox_spec_store import (
    DEFAULT_SPEC_NAME,
    StoredOpenSandboxSpec,
    StoredOpenSandboxTemplate,
    TemplateState,
    list_templates,
)
from openhands.app_server.sandbox.opensandbox_templates import OpenSandboxTemplates
from openhands.app_server.sandbox.sandbox_spec_service import get_agent_server_image
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey

HOUR = timedelta(hours=1)


class FakeOpenSandbox:
    """The template half of the lifecycle API, and the sandboxes of the tests."""

    def __init__(self):
        self.requests = {}
        self.phases = {}
        self.messages = {}
        self.create_error = None
        self.sandbox_errors = []
        self.killed = []

    @property
    def ids(self):
        return list(self.phases)

    async def create_template(self, request):
        if self.create_error:
            raise self.create_error
        template_id = f'tpl-{len(self.requests) + 1}'
        self.requests[template_id] = request
        self.phases[template_id] = TemplatePhase.SUCCEEDED
        return SimpleNamespace(template_id=template_id)

    async def get_template(self, template_id):
        status = SimpleNamespace(
            phase=self.phases[template_id], message=self.messages.get(template_id)
        )
        return SimpleNamespace(template_id=template_id, status=status)

    async def list_templates(self, filter):
        return SimpleNamespace(
            template_infos=[SimpleNamespace(template_id=i) for i in self.phases],
            pagination=SimpleNamespace(has_next_page=False),
        )

    async def delete_template(self, template_id):
        del self.phases[template_id]

    async def create_from_template(self, template_id, **kwargs):
        if self.sandbox_errors:
            raise self.sandbox_errors.pop(0)

        async def kill():
            self.killed.append(template_id)

        return SimpleNamespace(id='sbx-1', kill=kill, close=AsyncMock())


class FakeAgentServer:
    init_status = 200

    async def get(self, url, **kwargs):
        return SimpleNamespace(status_code=200, json=lambda: {'state': 'dormant'})

    async def post(self, url, **kwargs):
        signed = 'Authorization' in (kwargs.get('headers') or {})
        return SimpleNamespace(
            status_code=self.init_status if signed else 401, text='init answer'
        )


def _templates(secret: str = 'app-secret') -> OpenSandboxTemplates:
    return OpenSandboxTemplates(
        api=OpenSandboxApi('osb:80', 'http', 'key'),
        publish='oci://registry.example.com/templates',
        sandbox_url_pattern='https://{sandbox_id}-{port}.example.com',
        jwt_service=JwtService(keys=[EncryptionKey(key=SecretStr(secret))]),
    )


@pytest.fixture
def server():
    fake = FakeOpenSandbox()

    @asynccontextmanager
    async def manager(self):
        yield fake

    with (
        patch.object(OpenSandboxApi, 'manager', manager),
        patch.object(opensandbox_templates, 'Sandbox', fake),
        patch.object(opensandbox_templates, 'SYNC_SECONDS', 0),
    ):
        yield fake


@pytest.fixture
def agent_server():
    return FakeAgentServer()


@pytest.fixture
def run_sync(async_session_maker, server, agent_server):
    @asynccontextmanager
    async def session():
        async with async_session_maker() as db_session:
            yield db_session
            await db_session.commit()

    @asynccontextmanager
    async def client(state):
        yield agent_server

    async def run(templates=None):
        with (
            patch.object(opensandbox_templates, '_db_session', session),
            patch.object(
                opensandbox_templates,
                'get_opensandbox_templates',
                return_value=templates or _templates(),
            ),
            patch('openhands.app_server.config.get_httpx_client', client),
        ):
            await opensandbox_templates.sync(0)

    return run


@pytest.fixture
async def session(async_session_maker):
    async with async_session_maker() as db_session:
        yield db_session


async def _default_spec(session, templates=None):
    service = OpenSandboxSandboxSpecService(
        db_session=session, templates=templates or _templates()
    )
    return await service.get_default_sandbox_spec()


async def _age(session, template_id: str, by: timedelta) -> None:
    await session.execute(
        update(StoredOpenSandboxTemplate)
        .where(StoredOpenSandboxTemplate.id == template_id)
        .values(
            created_at=datetime.now(UTC) - by, state_changed_at=datetime.now(UTC) - by
        )
    )
    await session.commit()


async def _edit_default(session, **values) -> None:
    await session.execute(
        update(StoredOpenSandboxSpec)
        .where(StoredOpenSandboxSpec.name == DEFAULT_SPEC_NAME)
        .values(**values)
    )
    await session.commit()


async def test_a_new_install_gets_a_default_template(run_sync, server, session):
    with pytest.raises(SandboxError, match='not built yet'):
        await _default_spec(session)

    await run_sync()

    spec = await _default_spec(session)
    assert (spec.id, spec.template_id) == ('default', 'tpl-1')
    assert spec.image == get_agent_server_image()
    request = server.requests['tpl-1']
    assert request.image == get_agent_server_image()
    assert request.format == 'overlaybd'
    assert request.entrypoint[-1].startswith('echo 1400 > /sys/class/net/eth0/mtu')
    # The template trusts the app's public key, and holds no secret.
    assert request.env['OH_DEFERRED_INIT'] == '1'
    assert json.loads(request.env['OH_AUTH_PUBLIC_KEYS_0_PUBLIC_KEY']).keys() == {
        'kty',
        'crv',
        'x',
    }
    # The sandbox of the test is gone.
    assert server.killed == ['tpl-1']


async def test_a_template_is_built_once(run_sync, server):
    await run_sync()
    await run_sync()

    assert server.ids == ['tpl-1']


async def test_an_edit_builds_a_new_template(run_sync, server, session):
    await run_sync()
    await _edit_default(session, memory='8Gi')
    server.sandbox_errors = [SandboxApiException('no node has room', status_code=429)]

    # Until the new template has passed its test, the old one stays in use.
    await run_sync()
    assert server.requests['tpl-2'].resource_limits['memory'] == '8Gi'
    assert (await _default_spec(session)).template_id == 'tpl-1'

    await run_sync()
    session.expire_all()
    assert (await _default_spec(session)).template_id == 'tpl-2'


async def test_a_new_environment_needs_no_build(run_sync, server, session):
    await run_sync()
    await _edit_default(session, environment={'A': 'b'})
    await run_sync()

    assert server.ids == ['tpl-1']
    assert (await _default_spec(session)).initial_env == {'A': 'b'}


async def test_an_upgrade_builds_a_new_template(run_sync, server):
    await run_sync()
    with patch.object(
        opensandbox_templates, 'get_agent_server_image', return_value='agent-server:new'
    ):
        await run_sync()

    assert server.requests['tpl-2'].image == 'agent-server:new'


async def test_releases_of_a_rolling_deploy_keep_their_own_templates(
    run_sync, server, session
):
    old, new = _templates('old-secret'), _templates('new-secret')
    for templates in (old, new, old, new):
        await run_sync(templates)

    assert server.ids == ['tpl-1', 'tpl-2']
    assert (await _default_spec(session, old)).template_id == 'tpl-1'
    assert (await _default_spec(session, new)).template_id == 'tpl-2'


async def test_a_failed_build_is_reported_and_not_repeated(run_sync, server, session):
    await run_sync()
    await _edit_default(session, image='example.com/missing:1')
    server.phases['tpl-2'] = TemplatePhase.FAILED
    server.messages['tpl-2'] = 'Error (exit code 1)'
    with patch.object(
        FakeOpenSandbox,
        'create_template',
        AsyncMock(return_value=SimpleNamespace(template_id='tpl-2')),
    ) as create:
        await run_sync()
        await run_sync()

    create.assert_awaited_once()
    [failed, ready] = await list_templates(session)
    assert failed.state == TemplateState.FAILED
    assert 'Error (exit code 1)' in failed.error
    assert 'tpl-2-build-1' in failed.error
    assert (await _default_spec(session)).template_id == ready.id == 'tpl-1'


async def test_a_template_that_refuses_the_app_is_not_used(
    run_sync, server, agent_server, session
):
    agent_server.init_status = 401

    await run_sync()

    [template] = await list_templates(session)
    assert template.state == TemplateState.FAILED
    assert "this app server's public key" in template.error
    assert (await _default_spec(session)).template_id is None
    assert server.killed == ['tpl-1', 'tpl-1']


async def test_a_build_that_never_ends_fails(run_sync, server, session):
    server.sandbox_errors = [SandboxApiException('busy', status_code=503)] * 9
    await run_sync()
    await _age(session, 'tpl-1', opensandbox_templates.BUILD_TIMEOUT)

    await run_sync()

    [template] = await list_templates(session)
    assert (template.state, template.error) == (
        TemplateState.FAILED,
        'The build took too long.',
    )


async def test_one_bad_spec_does_not_stop_the_others(run_sync, server, session):
    session.add(StoredOpenSandboxSpec(name='other'))
    await session.commit()
    server.create_error = SandboxApiException('invalid image', status_code=400)
    await run_sync()
    assert server.ids == []

    server.create_error = None
    await run_sync()
    assert server.ids == ['tpl-1', 'tpl-2']


async def test_a_template_opensandbox_lost_is_built_again(run_sync, server, session):
    await run_sync()
    server.phases.clear()

    await run_sync()

    assert server.ids == ['tpl-2']
    assert (await _default_spec(session)).template_id == 'tpl-2'


async def test_replaced_templates_are_deleted_after_a_while(run_sync, server, session):
    await run_sync()
    await _age(session, 'tpl-1', 5 * HOUR)
    await _edit_default(session, cpu='4')
    await run_sync()
    # A start may have just picked the old one.
    assert server.ids == ['tpl-1', 'tpl-2']

    await _age(session, 'tpl-2', 2 * HOUR)
    await run_sync()
    assert server.ids == ['tpl-2']


async def test_the_templates_of_a_deleted_spec_are_deleted(run_sync, server, session):
    session.add(StoredOpenSandboxSpec(name='other'))
    await session.commit()
    await run_sync()
    other = next(t.id for t in await list_templates(session, 'other'))

    await session.delete(await session.get(StoredOpenSandboxSpec, 'other'))
    await session.commit()
    await run_sync()

    assert other not in server.ids
    assert len(server.ids) == 1


async def test_a_rebuild_starts_one_more_build(server, session):
    templates = _templates()
    session.add(StoredOpenSandboxSpec(name='mine'))
    await session.flush()

    first = await templates.ensure_build(session, 'mine')
    assert await templates.ensure_build(session, 'mine', rebuild=True) is first
    first.state = TemplateState.READY
    assert await templates.ensure_build(session, 'mine') is first
    second = await templates.ensure_build(session, 'mine', rebuild=True)

    assert (first.id, second.id) == ('tpl-1', 'tpl-2')
    assert await templates.ensure_build(session, 'gone') is None
