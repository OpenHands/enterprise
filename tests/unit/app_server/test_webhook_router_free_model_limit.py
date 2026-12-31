from contextlib import asynccontextmanager
from typing import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.agent_server.models import ConversationInfo
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    SQLAppConversationInfoService,
)
from openhands.app_server.event_callback.webhook_router import (
    on_conversation_update,
    on_event,
)
from openhands.app_server.user.specifiy_user_context import SpecifyUserContext
from openhands.sdk import Agent
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.event import ConversationStateUpdateEvent, ObservationEvent
from openhands.sdk.llm import LLM, RouterLLM
from openhands.sdk.tool.builtins import SwitchLLMObservation

SCHEDULE = 'server.services.free_model_conversation_limit.schedule_record_conversation'


@asynccontextmanager
async def _event_callback_service(state, request=None):
    yield AsyncMock()


@pytest.fixture
async def service(async_engine) -> AsyncGenerator[SQLAppConversationInfoService, None]:
    session_maker = async_sessionmaker(
        async_engine, class_=AsyncSession, expire_on_commit=False
    )
    async with session_maker() as db_session:
        yield SQLAppConversationInfoService(
            db_session=db_session, user_context=SpecifyUserContext(user_id=None)
        )


@pytest.fixture
def sandbox_record():
    sandbox = MagicMock()
    sandbox.id = 'sandbox_free_model_test'
    sandbox.created_by_user_id = 'user_123'
    sandbox.session_api_key = None
    return sandbox


def _conversation_info(agent) -> ConversationInfo:
    return ConversationInfo.model_validate(
        {
            'id': str(uuid4()),
            'workspace': {'kind': 'LocalWorkspace', 'working_dir': '/tmp'},
            'persistence_dir': '/tmp/persist',
            'agent': agent.model_dump(mode='json'),
            'execution_status': 'running',
        }
    )


async def _post(info: ConversationInfo, sandbox_record, service, title: str | None):
    existing = AppConversationInfo(
        id=info.id,
        title=title,
        sandbox_id=sandbox_record.id,
        created_by_user_id=sandbox_record.created_by_user_id,
    )
    with (
        patch(
            'openhands.app_server.event_callback.webhook_router.valid_conversation',
            return_value=existing,
        ),
        patch(
            'openhands.app_server.event_callback.webhook_router.get_event_callback_service',
            _event_callback_service,
        ),
    ):
        await on_conversation_update(
            conversation_info=info,
            sandbox_record=sandbox_record,
            app_conversation_info_service=service,
        )


@pytest.mark.parametrize(
    'title',
    [None, 'Started through the app server'],
    ids=['created-on-agent-server', 'already-saved'],
)
@pytest.mark.asyncio
async def test_webhook_records_llm_conversations(service, sandbox_record, title):
    agent = Agent(llm=LLM(model='openhands/deepseek-v4.1-flash', usage_id='agent'))
    info = _conversation_info(agent)

    with patch(SCHEDULE) as schedule:
        await _post(info, sandbox_record, service, title)

    schedule.assert_called_once()
    conversation_id, sandbox, llm = schedule.call_args.args
    assert conversation_id == info.id
    assert sandbox is sandbox_record
    assert llm.model == 'openhands/deepseek-v4.1-flash'


@pytest.mark.asyncio
async def test_webhook_does_not_record_acp_conversations(service, sandbox_record):
    info = _conversation_info(ACPAgent(acp_command=['my-acp']))

    with patch(SCHEDULE) as schedule:
        await _post(info, sandbox_record, service, None)

    schedule.assert_not_called()


@pytest.mark.asyncio
async def test_webhook_records_a_switch_made_by_the_agent(service, sandbox_record):
    info = AppConversationInfo(
        id=uuid4(),
        sandbox_id=sandbox_record.id,
        created_by_user_id=sandbox_record.created_by_user_id,
        llm_model='openhands/deepseek-v4.1-flash',
    )
    event = ObservationEvent(
        source='environment',
        tool_name='switch_llm',
        tool_call_id='call-1',
        action_id='action-1',
        observation=SwitchLLMObservation(
            profile_name='free', active_model='openhands/deepseek-v4.1-flash'
        ),
    )

    with patch(
        'server.services.free_model_conversation_limit.schedule_record_switched_model'
    ) as schedule:
        await on_event(
            background_tasks=MagicMock(),
            conversation_id=info.id,
            events=[event.model_dump(mode='json')],
            app_conversation_info=info,
            sandbox_record=sandbox_record,
            app_conversation_info_service=service,
            event_service=AsyncMock(),
        )

    schedule.assert_called_once_with(
        info.id, sandbox_record, 'openhands/deepseek-v4.1-flash'
    )


@pytest.mark.parametrize(
    ('key', 'value', 'enforced'),
    [
        ('execution_status', 'running', True),
        ('execution_status', 'finished', False),
        ('stats', {}, False),
    ],
)
@pytest.mark.asyncio
async def test_webhook_checks_the_limit_when_a_conversation_runs(
    service, sandbox_record, key, value, enforced
):
    info = AppConversationInfo(
        id=uuid4(),
        sandbox_id=sandbox_record.id,
        created_by_user_id=sandbox_record.created_by_user_id,
        llm_model='openhands/deepseek-v4.1-flash',
    )
    event = ConversationStateUpdateEvent(key=key, value=value)

    with (
        patch(
            'server.services.free_model_conversation_limit.schedule_enforce_on_run'
        ) as schedule,
        patch(
            'openhands.app_server.event_callback.webhook_router._sync_live_conversation_stats',
            AsyncMock(),
        ),
        patch(
            'openhands.app_server.event_callback.webhook_router._track_conversation_terminal',
            AsyncMock(),
        ),
    ):
        await on_event(
            background_tasks=MagicMock(),
            conversation_id=info.id,
            events=[event.model_dump(mode='json')],
            app_conversation_info=info,
            sandbox_record=sandbox_record,
            app_conversation_info_service=service,
            event_service=AsyncMock(),
        )

    if enforced:
        schedule.assert_called_once_with(info.id, sandbox_record, info.llm_model)
    else:
        schedule.assert_not_called()


@pytest.mark.parametrize(
    ('active_route', 'models'),
    [
        ('free', ['openhands/deepseek-v4.1-flash']),
        ('paid', ['openhands/claude-sonnet-4-6']),
        (None, ['openhands/claude-sonnet-4-6', 'openhands/deepseek-v4.1-flash']),
    ],
)
@pytest.mark.asyncio
async def test_webhook_looks_through_a_model_router(
    service, sandbox_record, active_route, models
):
    llm = RouterLLM(
        usage_id='default',
        llms_for_routing={
            'paid': LLM(model='openhands/claude-sonnet-4-6', usage_id='paid'),
            'free': LLM(model='openhands/deepseek-v4.1-flash', usage_id='free'),
        },
        last_selected_route_name=active_route,
    )
    info = _conversation_info(Agent(llm=llm))

    with patch(SCHEDULE) as schedule:
        await _post(info, sandbox_record, service, None)

    assert [call.args[2].model for call in schedule.call_args_list] == models
    saved = await service.get_app_conversation_info(info.id)
    assert saved.llm_model == models[0]
