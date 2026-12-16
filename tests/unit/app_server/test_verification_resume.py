"""Re-applying the org verification floor to a resumed sandbox's conversations."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from openhands.app_server.sandbox import sandbox_router, verification_resume
from openhands.app_server.sandbox.verification_resume import (
    reapply_verification_requirement,
    requirement_policy_payloads,
)
from openhands.app_server.settings.verification_requirement import (
    OrgVerificationRequirement,
)
from openhands.sdk.security.confirmation_policy import (
    AlwaysConfirm,
    ConfirmRisky,
    NeverConfirm,
)
from openhands.sdk.security.llm_analyzer import LLMSecurityAnalyzer

RISKY = OrgVerificationRequirement(security_analyzer='llm')


def _conversations(*infos):
    async def _iter(*_args, **_kwargs):
        for info in infos:
            yield info

    return _iter


def _client(calls: list[tuple[str, dict]], status: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(status, json={'success': True})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_payloads_mirror_sdk_policy_building():
    analyzer, policy = requirement_policy_payloads(RISKY)
    assert analyzer['security_analyzer'] is not None
    assert policy['policy'] == ConfirmRisky().model_dump(mode='json')

    analyzer, policy = requirement_policy_payloads(
        OrgVerificationRequirement(security_analyzer='none')
    )
    assert analyzer == {'security_analyzer': None}
    assert policy['policy'] == AlwaysConfirm().model_dump(mode='json')


async def test_no_requirement_makes_no_calls():
    calls: list = []
    async with _client(calls) as client:
        with patch.object(
            verification_resume,
            'iter_sandbox_conversations',
            _conversations(
                SimpleNamespace(id=uuid4(), confirmation_policy=NeverConfirm())
            ),
        ):
            updated = await reapply_verification_requirement(
                client,
                agent_server_url='http://agent',
                session_api_key='key',
                requirement=None,
            )
    assert updated == 0
    assert calls == []


async def test_raises_only_conversations_below_floor():
    weak = SimpleNamespace(
        id=uuid4(), confirmation_policy=NeverConfirm(), security_analyzer=None
    )
    at_floor = SimpleNamespace(
        id=uuid4(),
        confirmation_policy=ConfirmRisky(),
        security_analyzer=LLMSecurityAnalyzer(),
    )
    stricter = SimpleNamespace(
        id=uuid4(), confirmation_policy=AlwaysConfirm(), security_analyzer=None
    )
    calls: list = []
    async with _client(calls) as client:
        with patch.object(
            verification_resume,
            'iter_sandbox_conversations',
            _conversations(weak, at_floor, stricter),
        ):
            updated = await reapply_verification_requirement(
                client,
                agent_server_url='http://agent/',
                session_api_key='key',
                requirement=RISKY,
            )
    assert updated == 1
    assert [path for path, _ in calls] == [
        f'/api/conversations/{weak.id}/security_analyzer',
        f'/api/conversations/{weak.id}/confirmation_policy',
    ]


async def test_agent_server_failure_is_logged_not_raised():
    weak = SimpleNamespace(
        id=uuid4(), confirmation_policy=NeverConfirm(), security_analyzer=None
    )
    calls: list = []
    async with _client(calls, status=500) as client:
        with patch.object(
            verification_resume, 'iter_sandbox_conversations', _conversations(weak)
        ):
            updated = await reapply_verification_requirement(
                client,
                agent_server_url='http://agent',
                session_api_key='key',
                requirement=RISKY,
            )
    assert updated == 0


async def test_resume_step_passes_owner_requirement_to_reapply():
    sandbox = SimpleNamespace(
        id='sandbox-1', created_by_user_id='user-1', session_api_key='session-key'
    )
    user_context = SimpleNamespace(
        get_user_info=AsyncMock(
            return_value=SimpleNamespace(org_verification_requirement=RISKY)
        )
    )
    reapply = AsyncMock(return_value=1)
    with (
        patch.object(sandbox_router, 'reapply_verification_requirement', reapply),
        patch.object(
            sandbox_router, '_get_user_context', AsyncMock(return_value=user_context)
        ) as get_owner_context,
    ):
        await sandbox_router._reapply_verification_requirement(
            sandbox, 'client', 'http://agent'
        )
    get_owner_context.assert_awaited_once_with(sandbox)
    reapply.assert_awaited_once_with(
        'client',
        agent_server_url='http://agent',
        session_api_key='session-key',
        requirement=RISKY,
        sandbox_id='sandbox-1',
    )


async def test_resume_step_failure_never_raises():
    sandbox = SimpleNamespace(
        id='sandbox-1', created_by_user_id='user-1', session_api_key='session-key'
    )
    with patch.object(
        sandbox_router,
        '_get_user_context',
        AsyncMock(side_effect=RuntimeError('owner unavailable')),
    ):
        await sandbox_router._reapply_verification_requirement(
            sandbox, 'client', 'http://agent'
        )


async def test_resume_step_skips_a_sandbox_without_owner_or_session_key():
    get_owner_context = AsyncMock()
    with patch.object(sandbox_router, '_get_user_context', get_owner_context):
        for sandbox in (
            SimpleNamespace(id='s', created_by_user_id=None, session_api_key='k'),
            SimpleNamespace(id='s', created_by_user_id='u', session_api_key=None),
        ):
            await sandbox_router._reapply_verification_requirement(
                sandbox, 'client', 'http://agent'
            )
    get_owner_context.assert_not_awaited()
