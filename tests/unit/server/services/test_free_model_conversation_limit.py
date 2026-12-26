import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.sandbox.sandbox_models import SandboxRecord, SandboxStatus
from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from server.services import free_model_conversation_limit as limit_module
from server.services.free_model_conversation_limit import (
    LIMIT_ENV_VAR,
    LIMIT_REACHED_CODE,
    DailyFreeModelConversationLimitReached,
    check_can_resume,
    check_can_start,
    check_can_switch,
    configured_limit,
    count_today,
    enforce_on_run,
    record_conversation,
    schedule_enforce_on_run,
    schedule_record_conversation,
    schedule_record_switched_model,
)
from server.verified_models.verified_model_service import StoredVerifiedModel
from storage.saas_settings_store import LITE_LLM_API_URL
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas
from storage.user import User

FREE = SimpleNamespace(model='openhands/deepseek-v4.1-flash', base_url=None)
FREE_ON_PROXY = SimpleNamespace(
    model='openai/deepseek-v4.1-flash', base_url=LITE_LLM_API_URL
)
PAID = SimpleNamespace(model='openhands/claude-sonnet-4-6', base_url=None)
BYOK_BASE_URL = SimpleNamespace(
    model='deepseek/deepseek-v4.1-flash', base_url='https://api.deepseek.com'
)
BYOK_CONNECTION = SimpleNamespace(
    model='openhands/deepseek-v4.1-flash',
    base_url=None,
    provider_connection_id='connection-1',
)


@pytest.fixture
async def seeded(async_session_maker: async_sessionmaker):
    async with async_session_maker() as session:
        session.add_all(
            [
                StoredVerifiedModel(
                    model_name='deepseek-v4.1-flash',
                    provider='openhands',
                    is_enabled=True,
                    is_verified=True,
                    is_free=True,
                ),
                StoredVerifiedModel(
                    model_name='claude-sonnet-4-6',
                    provider='openhands',
                    is_enabled=True,
                    is_verified=True,
                    is_free=False,
                ),
            ]
        )
        await session.commit()
    with (
        patch.object(limit_module, 'a_session_maker', async_session_maker),
        patch.dict('os.environ', {LIMIT_ENV_VAR: '3'}),
    ):
        yield


@pytest.fixture
def add_conversation(async_session_maker: async_sessionmaker):
    async def _add(
        user: User,
        org_id: uuid.UUID | None = None,
        counted_at: datetime | None = None,
        created_at: datetime | None = None,
        sandbox_id: str = 'sandbox-1',
        parent_id: str | None = None,
        llm_model: str | None = None,
    ) -> str:
        conversation_id = str(uuid.uuid4())
        async with async_session_maker() as session:
            session.add(
                StoredConversationMetadata(
                    conversation_id=conversation_id,
                    sandbox_id=sandbox_id,
                    created_at=created_at or datetime.now(UTC),
                    parent_conversation_id=parent_id,
                    llm_model=llm_model,
                )
            )
            session.add(
                StoredConversationMetadataSaas(
                    conversation_id=conversation_id,
                    user_id=user.id,
                    org_id=org_id or user.current_org_id,
                    free_model_counted_at=counted_at,
                )
            )
            await session.commit()
        return conversation_id

    return _add


def _user_context(org_id: uuid.UUID | None) -> SimpleNamespace:
    return SimpleNamespace(resolver_org_id=org_id)


def _sandbox(
    user: User, org_id: uuid.UUID | None = None, sandbox_id: str = 'sandbox-1'
) -> SandboxRecord:
    return SandboxRecord(
        id=sandbox_id,
        created_by_user_id=str(user.id),
        credential_org_id=org_id or user.current_org_id,
    )


@pytest.mark.parametrize(
    ('env', 'expected'),
    [
        ({}, None),
        ({LIMIT_ENV_VAR: ' '}, None),
        ({LIMIT_ENV_VAR: 'abc'}, None),
        ({LIMIT_ENV_VAR: '0'}, 0),
        ({LIMIT_ENV_VAR: '100'}, 100),
    ],
)
def test_configured_limit(env, expected):
    with patch.dict('os.environ', env, clear=True):
        assert configured_limit() == expected


@pytest.mark.asyncio
async def test_unset_limit_allows_and_records_nothing():
    session_maker = MagicMock(side_effect=AssertionError('no database access'))
    with (
        patch.dict('os.environ', {}, clear=True),
        patch.object(limit_module, 'a_session_maker', session_maker),
    ):
        await check_can_start(str(uuid.uuid4()), _user_context(None), FREE)
        await check_can_resume('s', str(uuid.uuid4()))
        await record_conversation(
            uuid.uuid4(), SandboxRecord(id='s', created_by_user_id='u'), FREE
        )


@pytest.mark.asyncio
async def test_under_the_limit_is_allowed(seeded, create_user, add_conversation):
    user = create_user()
    now = datetime.now(UTC)
    for _ in range(2):
        await add_conversation(user, counted_at=now)

    await check_can_start(str(user.id), _user_context(user.current_org_id), FREE)


@pytest.mark.asyncio
async def test_at_the_limit_is_refused(seeded, create_user, add_conversation):
    user = create_user()
    now = datetime.now(UTC)
    for _ in range(3):
        await add_conversation(user, counted_at=now)

    with (
        patch.object(limit_module, 'logger') as logger,
        pytest.raises(DailyFreeModelConversationLimitReached) as exc_info,
    ):
        await check_can_start(str(user.id), _user_context(user.current_org_id), FREE)

    error = exc_info.value
    logger.warning.assert_called_once_with(
        'free_model_conversation_limit:start_refused',
        extra={
            'user_id': str(user.id),
            'limit': 3,
            'used': 3,
            'reset_at': error.detail['reset_at'],
        },
    )
    assert error.status_code == 429
    assert error.detail['code'] == LIMIT_REACHED_CODE
    assert error.detail['limit'] == 3
    assert error.detail['used'] == 3
    assert '00:00 UTC' in error.detail['message']
    assert 'your own LLM API key' in error.detail['message']
    tomorrow = (now + timedelta(days=1)).date()
    assert error.detail['reset_at'] == f'{tomorrow.isoformat()}T00:00:00+00:00'


@pytest.mark.asyncio
async def test_free_model_on_the_managed_proxy_under_another_prefix_is_limited(
    seeded, create_user, add_conversation
):
    user = create_user()
    for _ in range(3):
        await add_conversation(user, counted_at=datetime.now(UTC))

    with pytest.raises(DailyFreeModelConversationLimitReached):
        await check_can_start(
            str(user.id), _user_context(user.current_org_id), FREE_ON_PROXY
        )


@pytest.mark.parametrize('llm', [PAID, BYOK_BASE_URL, BYOK_CONNECTION])
@pytest.mark.asyncio
async def test_paid_and_byok_starts_are_not_limited(
    seeded, create_user, add_conversation, llm
):
    user = create_user()
    for _ in range(5):
        await add_conversation(user, counted_at=datetime.now(UTC))

    await check_can_start(str(user.id), _user_context(user.current_org_id), llm)


@pytest.mark.asyncio
async def test_count_starts_again_at_midnight_utc(
    seeded, create_user, add_conversation, async_session_maker
):
    user = create_user()
    midnight = datetime.combine(
        datetime.now(UTC).date(), datetime.min.time(), tzinfo=UTC
    )
    for _ in range(5):
        await add_conversation(user, counted_at=midnight - timedelta(seconds=1))
    await add_conversation(user, counted_at=midnight)
    await add_conversation(user)

    async with async_session_maker() as session:
        assert await count_today(session, str(user.id)) == 1
    await check_can_start(str(user.id), _user_context(user.current_org_id), FREE)


@pytest.mark.asyncio
async def test_limit_is_per_user_across_orgs(
    seeded, create_user, create_org, add_conversation
):
    user = create_user()
    other_org = create_org()
    other_user = create_user(current_org_id=user.current_org_id)
    now = datetime.now(UTC)
    await add_conversation(user, counted_at=now)
    await add_conversation(user, org_id=other_org.id, counted_at=now)
    for _ in range(5):
        await add_conversation(other_user, counted_at=now)

    await check_can_start(str(user.id), _user_context(other_org.id), FREE)
    await add_conversation(user, org_id=other_org.id, counted_at=now)
    with pytest.raises(DailyFreeModelConversationLimitReached):
        await check_can_start(str(user.id), _user_context(user.current_org_id), FREE)


@pytest.mark.parametrize('exempt', ['user', 'org'])
@pytest.mark.asyncio
async def test_users_and_orgs_exempt_from_the_daily_quota_are_not_limited(
    seeded, create_user, create_org, add_conversation, exempt
):
    org = create_org(daily_sandbox_limit=-1 if exempt == 'org' else None)
    user = create_user(
        current_org_id=org.id, daily_sandbox_limit=-1 if exempt == 'user' else None
    )
    for _ in range(5):
        await add_conversation(user, counted_at=datetime.now(UTC))

    await check_can_start(str(user.id), _user_context(org.id), FREE)


async def _counted_at(
    session_maker: async_sessionmaker, conversation_id: str
) -> datetime | None:
    async with session_maker() as session:
        return await session.scalar(
            select(StoredConversationMetadataSaas.free_model_counted_at).where(
                StoredConversationMetadataSaas.conversation_id == conversation_id
            )
        )


@pytest.fixture
def sandbox_service():
    service = MagicMock()
    service.get_sandbox = AsyncMock(
        return_value=SimpleNamespace(status=SandboxStatus.RUNNING)
    )
    service.pause_sandbox = AsyncMock(return_value=True)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=service)
    context.__aexit__ = AsyncMock(return_value=False)
    with patch.object(limit_module, 'get_sandbox_service', return_value=context):
        yield service


@pytest.mark.asyncio
async def test_a_conversation_is_counted_once(
    seeded, create_user, add_conversation, async_session_maker, sandbox_service
):
    user = create_user()
    conversation_id = await add_conversation(user)

    await record_conversation(uuid.UUID(conversation_id), _sandbox(user), FREE)
    first = await _counted_at(async_session_maker, conversation_id)
    await record_conversation(uuid.UUID(conversation_id), _sandbox(user), FREE)

    assert first is not None
    assert await _counted_at(async_session_maker, conversation_id) == first
    sandbox_service.pause_sandbox.assert_not_called()


@pytest.mark.parametrize('llm', [PAID, BYOK_BASE_URL, BYOK_CONNECTION])
@pytest.mark.asyncio
async def test_paid_and_byok_conversations_are_not_counted(
    seeded, create_user, add_conversation, async_session_maker, sandbox_service, llm
):
    user = create_user()
    conversation_id = await add_conversation(user)

    await record_conversation(uuid.UUID(conversation_id), _sandbox(user), llm)

    assert await _counted_at(async_session_maker, conversation_id) is None


@pytest.mark.asyncio
async def test_conversation_past_the_limit_pauses_its_sandbox(
    seeded, create_user, add_conversation, sandbox_service
):
    user = create_user()
    now = datetime.now(UTC)
    for _ in range(2):
        await add_conversation(user, counted_at=now)

    third = await add_conversation(user)
    await record_conversation(uuid.UUID(third), _sandbox(user), FREE)
    sandbox_service.pause_sandbox.assert_not_called()

    fourth = await add_conversation(user)
    await record_conversation(uuid.UUID(fourth), _sandbox(user), FREE_ON_PROXY)
    sandbox_service.pause_sandbox.assert_awaited_once_with('sandbox-1')


@pytest.mark.asyncio
async def test_exempt_user_past_the_limit_keeps_its_sandbox(
    seeded, create_user, add_conversation, sandbox_service
):
    user = create_user(daily_sandbox_limit=-1)
    for _ in range(5):
        await add_conversation(user, counted_at=datetime.now(UTC))

    conversation_id = await add_conversation(user)
    await record_conversation(uuid.UUID(conversation_id), _sandbox(user), FREE)

    sandbox_service.pause_sandbox.assert_not_called()


@pytest.mark.asyncio
async def test_schedule_skips_when_unset_or_not_managed():
    sandbox = SandboxRecord(id='s', created_by_user_id='u')
    with patch.object(limit_module.asyncio, 'create_task') as create_task:
        with patch.dict('os.environ', {}, clear=True):
            schedule_record_conversation(uuid.uuid4(), sandbox, FREE)
        with patch.dict('os.environ', {LIMIT_ENV_VAR: '3'}):
            schedule_record_conversation(uuid.uuid4(), sandbox, BYOK_BASE_URL)
    create_task.assert_not_called()


def _counted(n: int, start: datetime | None = None) -> list[datetime]:
    """Distinct times earlier today, in order, before anything counted next."""
    if start is None:
        start = max(
            limit_module._today_start(), datetime.now(UTC) - timedelta(minutes=1)
        )
    return [start + timedelta(seconds=i) for i in range(n)]


@pytest.mark.asyncio
async def test_over_limit_conversation_pauses_its_sandbox_on_every_update(
    seeded, create_user, add_conversation, sandbox_service
):
    user = create_user()
    other_user = create_user()
    times = _counted(4)
    within = [
        await add_conversation(user, counted_at=at, sandbox_id='sandbox-within')
        for at in times[:3]
    ]
    others = await add_conversation(
        other_user, counted_at=times[3], sandbox_id='sandbox-other'
    )
    over = await add_conversation(user, sandbox_id='sandbox-over')

    with patch.object(limit_module, 'logger') as logger:
        await record_conversation(
            uuid.UUID(over), _sandbox(user, sandbox_id='sandbox-over'), FREE
        )
        await record_conversation(
            uuid.UUID(over), _sandbox(user, sandbox_id='sandbox-over'), FREE
        )
        for conversation_id in within:
            await record_conversation(
                uuid.UUID(conversation_id),
                _sandbox(user, sandbox_id='sandbox-within'),
                FREE,
            )
        await record_conversation(
            uuid.UUID(others), _sandbox(other_user, sandbox_id='sandbox-other'), FREE
        )

    assert sandbox_service.pause_sandbox.await_args_list == [
        call('sandbox-over'),
        call('sandbox-over'),
    ]
    assert logger.warning.call_count == 2
    logger.warning.assert_called_with(
        'free_model_conversation_limit:sandbox_paused',
        extra={
            'user_id': str(user.id),
            'limit': 3,
            'used': 4,
            'reset_at': limit_module._next_reset().isoformat(),
            'sandbox_id': 'sandbox-over',
            'conversation_id': over,
            'paused': True,
        },
    )


@pytest.mark.parametrize('status', [SandboxStatus.PAUSED, SandboxStatus.STARTING])
@pytest.mark.asyncio
async def test_over_limit_update_leaves_a_sandbox_that_is_not_running(
    seeded, create_user, add_conversation, sandbox_service, status
):
    user = create_user()
    for at in _counted(3):
        await add_conversation(user, counted_at=at)
    over = await add_conversation(user)
    sandbox_service.get_sandbox.return_value = SimpleNamespace(status=status)

    with patch.object(limit_module, 'logger') as logger:
        await record_conversation(uuid.UUID(over), _sandbox(user), FREE)

    sandbox_service.pause_sandbox.assert_not_called()
    logger.warning.assert_not_called()


@pytest.mark.asyncio
async def test_a_sandbox_already_being_paused_is_not_paused_again(
    seeded, create_user, add_conversation, sandbox_service
):
    user = create_user()
    for at in _counted(3):
        await add_conversation(user, counted_at=at)
    over = await add_conversation(user)

    with patch.object(limit_module, '_pausing', {'sandbox-1'}):
        await record_conversation(uuid.UUID(over), _sandbox(user), FREE)

    sandbox_service.pause_sandbox.assert_not_called()


@pytest.mark.asyncio
async def test_conversation_created_on_a_previous_day_is_not_counted(
    seeded, create_user, add_conversation, async_session_maker, sandbox_service
):
    user = create_user()
    for at in _counted(3):
        await add_conversation(user, counted_at=at)
    midnight = limit_module._today_start()
    old = await add_conversation(user, created_at=midnight - timedelta(seconds=1))
    new = await add_conversation(user, created_at=midnight)

    await record_conversation(uuid.UUID(old), _sandbox(user), FREE)
    assert await _counted_at(async_session_maker, old) is None
    sandbox_service.pause_sandbox.assert_not_called()

    await record_conversation(uuid.UUID(new), _sandbox(user), FREE)
    assert await _counted_at(async_session_maker, new) is not None
    sandbox_service.pause_sandbox.assert_awaited_once_with('sandbox-1')


@pytest.mark.asyncio
async def test_resume_is_refused_only_for_the_sandbox_past_the_limit(
    seeded, create_user, add_conversation
):
    user = create_user()
    other_user = create_user()
    times = _counted(4)
    await add_conversation(user, counted_at=times[0], sandbox_id='sandbox-over')
    for at in times[1:3]:
        await add_conversation(user, counted_at=at, sandbox_id='sandbox-within')
    await add_conversation(user, counted_at=times[3], sandbox_id='sandbox-over')
    await add_conversation(user, sandbox_id='sandbox-paid')
    for at in times:
        await add_conversation(other_user, counted_at=at, sandbox_id='sandbox-over')

    with (
        patch.object(limit_module, 'logger') as logger,
        pytest.raises(DailyFreeModelConversationLimitReached) as exc_info,
    ):
        await check_can_resume('sandbox-over', str(user.id))

    error = exc_info.value
    assert error.status_code == 429
    assert error.detail['code'] == LIMIT_REACHED_CODE
    assert error.detail['limit'] == 3
    assert error.detail['used'] == 4
    assert error.detail['reset_at'] == limit_module._next_reset().isoformat()
    logger.warning.assert_called_once_with(
        'free_model_conversation_limit:resume_refused',
        extra={
            'user_id': str(user.id),
            'limit': 3,
            'used': 4,
            'reset_at': error.detail['reset_at'],
            'sandbox_id': 'sandbox-over',
        },
    )
    await check_can_resume('sandbox-within', str(user.id))
    await check_can_resume('sandbox-paid', str(user.id))
    await check_can_resume('sandbox-unknown', str(user.id))


@pytest.mark.asyncio
async def test_resume_is_allowed_after_the_daily_reset(
    seeded, create_user, add_conversation
):
    user = create_user()
    yesterday = limit_module._today_start() - timedelta(hours=1)
    for at in _counted(5, yesterday):
        await add_conversation(user, counted_at=at, sandbox_id='sandbox-over')

    await check_can_resume('sandbox-over', str(user.id))


@pytest.mark.parametrize('exempt', ['user', 'org'])
@pytest.mark.asyncio
async def test_resume_is_allowed_for_exempt_users_and_orgs(
    seeded, create_user, create_org, add_conversation, async_session_maker, exempt
):
    org = create_org(daily_sandbox_limit=-1 if exempt == 'org' else None)
    user = create_user(
        current_org_id=org.id, daily_sandbox_limit=-1 if exempt == 'user' else None
    )
    async with async_session_maker() as session:
        session.add(
            StoredSandbox(
                id='sandbox-over',
                created_by_user_id=str(user.id),
                credential_org_id=org.id,
                sandbox_spec_id='spec',
            )
        )
        await session.commit()
    for at in _counted(5):
        await add_conversation(user, counted_at=at, sandbox_id='sandbox-over')

    await check_can_resume('sandbox-over', str(user.id))


@pytest.mark.asyncio
async def test_first_child_shares_the_slot_of_its_parent(
    seeded, create_user, add_conversation, async_session_maker, sandbox_service
):
    user = create_user()
    context = _user_context(user.current_org_id)
    parent = await add_conversation(user, counted_at=_counted(1)[0])
    for at in _counted(2):
        await add_conversation(user, counted_at=at)
    parent_id = uuid.UUID(parent)

    with pytest.raises(DailyFreeModelConversationLimitReached):
        await check_can_start(str(user.id), context, FREE)
    await check_can_start(str(user.id), context, FREE, parent_id)

    first = await add_conversation(user, parent_id=parent)
    await record_conversation(uuid.UUID(first), _sandbox(user), FREE)
    assert await _counted_at(async_session_maker, first) is None
    sandbox_service.pause_sandbox.assert_not_called()

    with pytest.raises(DailyFreeModelConversationLimitReached):
        await check_can_start(str(user.id), context, FREE, parent_id)
    with pytest.raises(DailyFreeModelConversationLimitReached):
        await check_can_start(str(user.id), context, FREE, uuid.UUID(first))
    second = await add_conversation(user, parent_id=parent)
    await record_conversation(uuid.UUID(second), _sandbox(user), FREE)
    assert await _counted_at(async_session_maker, second) is not None


@pytest.mark.asyncio
async def test_child_of_another_users_or_uncounted_parent_is_limited(
    seeded, create_user, add_conversation
):
    user = create_user()
    for at in _counted(3):
        await add_conversation(user, counted_at=at)
    foreign = await add_conversation(create_user(), counted_at=_counted(1)[0])
    paid = await add_conversation(user)

    for parent in (foreign, paid):
        with pytest.raises(DailyFreeModelConversationLimitReached):
            await check_can_start(
                str(user.id),
                _user_context(user.current_org_id),
                FREE,
                uuid.UUID(parent),
            )


@pytest.mark.asyncio
async def test_switch_to_a_free_model_needs_a_slot(
    seeded, create_user, add_conversation
):
    user = create_user()
    context = SimpleNamespace(
        resolver_org_id=user.current_org_id,
        get_user_id=AsyncMock(return_value=str(user.id)),
    )
    counted = [await add_conversation(user, counted_at=at) for at in _counted(3)]
    paid = uuid.UUID(await add_conversation(user))

    with pytest.raises(DailyFreeModelConversationLimitReached):
        await check_can_switch(paid, context, FREE)
    await check_can_switch(paid, context, PAID)
    await check_can_switch(paid, context, BYOK_CONNECTION)
    await check_can_switch(uuid.UUID(counted[0]), context, FREE)


@pytest.mark.parametrize('previously_counted', [False, True])
@pytest.mark.asyncio
async def test_switch_counts_a_conversation_from_an_earlier_day(
    seeded,
    create_user,
    add_conversation,
    async_session_maker,
    sandbox_service,
    previously_counted,
):
    user = create_user()
    yesterday = limit_module._today_start() - timedelta(hours=1)
    conversation_id = await add_conversation(
        user,
        created_at=yesterday,
        counted_at=yesterday if previously_counted else None,
    )

    await record_conversation(uuid.UUID(conversation_id), _sandbox(user), FREE)
    async with async_session_maker() as session:
        assert await count_today(session, str(user.id)) == 0

    await record_conversation(
        uuid.UUID(conversation_id), _sandbox(user), FREE, switched=True
    )
    async with async_session_maker() as session:
        assert await count_today(session, str(user.id)) == 1


@pytest.mark.parametrize(
    ('model', 'recorded'),
    [
        ('openhands/deepseek-v4.1-flash', True),
        ('litellm_proxy/deepseek-v4.1-flash', True),
        ('deepseek/deepseek-v4.1-flash', False),
    ],
)
@pytest.mark.asyncio
async def test_agent_switch_is_recorded_for_managed_models(
    seeded, create_user, model, recorded
):
    with patch.object(limit_module, 'record_conversation', AsyncMock()) as record:
        schedule_record_switched_model(uuid.uuid4(), _sandbox(create_user()), model)
        for task in list(limit_module._background):
            await task

    assert record.await_count == int(recorded)
    if recorded:
        assert record.await_args.args[3] is True


@pytest.mark.parametrize(
    ('other_model', 'allowed'),
    [
        ('openhands/claude-sonnet-4-6', True),
        ('openhands/deepseek-v4.1-flash', False),
        (None, False),
    ],
)
@pytest.mark.asyncio
async def test_resume_of_a_shared_sandbox_depends_on_its_other_work(
    seeded, create_user, add_conversation, other_model, allowed
):
    user = create_user()
    for at in _counted(4):
        await add_conversation(user, counted_at=at, sandbox_id='shared')
    await add_conversation(user, sandbox_id='shared', llm_model=other_model)

    if allowed:
        await check_can_resume('shared', str(user.id))
    else:
        with pytest.raises(DailyFreeModelConversationLimitReached):
            await check_can_resume('shared', str(user.id))


@pytest.mark.asyncio
async def test_a_run_past_the_limit_pauses_the_sandbox_again(
    seeded, create_user, add_conversation, async_session_maker, sandbox_service
):
    user = create_user()
    counted = [
        await add_conversation(user, counted_at=at, sandbox_id='shared')
        for at in _counted(4)
    ]
    uncounted = await add_conversation(user, sandbox_id='shared')
    sandbox = _sandbox(user, sandbox_id='shared')

    for conversation_id in [*counted[:3], uncounted]:
        await enforce_on_run(uuid.UUID(conversation_id), sandbox, FREE)
    await enforce_on_run(uuid.UUID(counted[3]), sandbox, PAID)
    sandbox_service.pause_sandbox.assert_not_called()
    assert await _counted_at(async_session_maker, uncounted) is None

    await enforce_on_run(uuid.UUID(counted[3]), sandbox, FREE)
    sandbox_service.pause_sandbox.assert_awaited_once_with('shared')


@pytest.mark.parametrize(('parent', 'paused'), [(2, False), (3, True)])
@pytest.mark.asyncio
async def test_a_run_of_an_uncounted_child_follows_its_parent(
    seeded, create_user, add_conversation, sandbox_service, parent, paused
):
    user = create_user()
    counted = [await add_conversation(user, counted_at=at) for at in _counted(4)]
    child = await add_conversation(user, parent_id=counted[parent])

    await enforce_on_run(uuid.UUID(child), _sandbox(user), FREE)

    assert sandbox_service.pause_sandbox.called is paused


@pytest.mark.parametrize('exempt', ['user', 'org'])
@pytest.mark.asyncio
async def test_a_run_of_an_exempt_user_or_org_is_not_paused(
    seeded, create_user, create_org, add_conversation, sandbox_service, exempt
):
    org = create_org(daily_sandbox_limit=-1 if exempt == 'org' else None)
    user = create_user(
        current_org_id=org.id, daily_sandbox_limit=-1 if exempt == 'user' else None
    )
    counted = [await add_conversation(user, counted_at=at) for at in _counted(4)]

    await enforce_on_run(uuid.UUID(counted[3]), _sandbox(user), FREE)

    sandbox_service.pause_sandbox.assert_not_called()


@pytest.mark.parametrize(
    ('model', 'enforced'),
    [
        ('openhands/deepseek-v4.1-flash', True),
        ('litellm_proxy/deepseek-v4.1-flash', True),
        ('deepseek/deepseek-v4.1-flash', False),
    ],
)
@pytest.mark.asyncio
async def test_a_run_is_checked_for_managed_models(
    seeded, create_user, model, enforced
):
    with patch.object(limit_module, 'enforce_on_run', AsyncMock()) as enforce:
        schedule_enforce_on_run(uuid.uuid4(), _sandbox(create_user()), model)

    assert enforce.called is enforced
