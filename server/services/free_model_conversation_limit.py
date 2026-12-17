"""Per-user daily limit on conversations that run on a free model with the managed key."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import ScalarSelect, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.config import get_sandbox_service
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.sandbox.sandbox_store import (
    StoredSandbox,
    get_credential_org_id,
)
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.specifiy_user_context import (
    USER_CONTEXT_ATTR,
    SpecifyUserContext,
)
from server.logger import logger
from server.services.daily_sandbox_quota_service import EXEMPT_LIMIT
from storage.database import a_session_maker
from storage.lite_llm_manager import LiteLlmManager
from storage.org import Org
from storage.saas_settings_store import managed_llm_key_config_from_model
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas
from storage.user import User

if TYPE_CHECKING:
    from openhands.app_server.sandbox.sandbox_models import SandboxRecord
    from openhands.app_server.user.user_context import UserContext
    from openhands.sdk.llm import LLM

LIMIT_ENV_VAR = 'OH_DAILY_FREE_MODEL_CONVERSATION_LIMIT'
LIMIT_REACHED_CODE = 'daily_free_model_conversation_limit_reached'

_background: set[asyncio.Task] = set()
_pausing: set[str] = set()


def configured_limit() -> int | None:
    """Read the limit; unset or blank turns it off."""
    raw = os.getenv(LIMIT_ENV_VAR)
    if raw is None or not raw.strip():
        return None
    return int(raw)


def _today_start() -> datetime:
    return datetime.combine(datetime.now(UTC).date(), datetime.min.time(), tzinfo=UTC)


def _next_reset() -> datetime:
    return _today_start() + timedelta(days=1)


def _log_event(
    event: str, user_id: str, limit: int, used: int, **extra: object
) -> None:
    logger.warning(
        f'free_model_conversation_limit:{event}',
        extra={
            'user_id': user_id,
            'limit': limit,
            'used': used,
            'reset_at': _next_reset().isoformat(),
            **extra,
        },
    )


class DailyFreeModelConversationLimitReached(HTTPException):
    def __init__(self, limit: int, used: int):
        reset_at = _next_reset()
        self.limit = limit
        self.used = used
        self.reset_at = reset_at
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                'code': LIMIT_REACHED_CODE,
                'error': 'DAILY_FREE_MODEL_CONVERSATION_LIMIT_REACHED',
                'message': (
                    f'Daily limit of {limit} conversations on free models reached. '
                    'It resets at 00:00 UTC. To continue now, choose another '
                    'model or use your own LLM API key.'
                ),
                'limit': limit,
                'used': used,
                'reset_at': reset_at.isoformat(),
            },
        )


def _uses_managed_key(llm: LLM) -> bool:
    return bool(llm.model) and (
        managed_llm_key_config_from_model(
            llm.model, llm.base_url, getattr(llm, 'provider_connection_id', None)
        )
        is not None
    )


async def _runs_free_model(session: AsyncSession, model: str) -> bool:
    # The proxy serves a free model under any provider prefix, so match the suffix.
    free_models = await LiteLlmManager._resolve_free_llm_models(session)
    return any(model == free or model.endswith(f'/{free}') for free in free_models)


async def _is_exempt(session: AsyncSession, user_id: str, org_id: UUID | None) -> bool:
    user_limit = await session.scalar(
        select(User.daily_sandbox_limit).where(User.id == UUID(user_id))
    )
    if user_limit == EXEMPT_LIMIT:
        return True
    if org_id is None:
        return False
    org_limit = await session.scalar(
        select(Org.daily_sandbox_limit).where(Org.id == org_id)
    )
    return org_limit == EXEMPT_LIMIT


async def count_today(session: AsyncSession, user_id: str) -> int:
    """Count the user's conversations on a free managed model since 00:00 UTC."""
    count = await session.scalar(
        select(func.count()).where(
            StoredConversationMetadataSaas.user_id == UUID(user_id),
            StoredConversationMetadataSaas.free_model_counted_at >= _today_start(),
        )
    )
    return count or 0


async def _count_today_until(
    session: AsyncSession, user_id: str, counted_at: ScalarSelect
) -> int:
    """Count the user's conversations counted today up to ``counted_at``."""
    count = await session.scalar(
        select(func.count()).where(
            StoredConversationMetadataSaas.user_id == UUID(user_id),
            StoredConversationMetadataSaas.free_model_counted_at >= _today_start(),
            StoredConversationMetadataSaas.free_model_counted_at <= counted_at,
        )
    )
    return count or 0


async def check_can_start(
    user_id: str | None, user_context: UserContext, llm: LLM
) -> None:
    """Raise HTTP 429 when the user has no free-model conversations left today."""
    limit = configured_limit()
    if limit is None or not user_id or not _uses_managed_key(llm):
        return
    async with a_session_maker() as session:
        if not await _runs_free_model(session, llm.model):
            return
        org_id = await get_credential_org_id(user_context)
        if await _is_exempt(session, user_id, org_id):
            return
        used = await count_today(session, user_id)
    if used >= limit:
        _log_event('start_refused', user_id, limit, used)
        raise DailyFreeModelConversationLimitReached(limit, used)


async def check_can_resume(sandbox_id: str, user_id: str | None) -> None:
    """Raise HTTP 429 while the sandbox holds a conversation past today's limit."""
    limit = configured_limit()
    if limit is None or not user_id:
        return
    latest_counted_at = (
        select(func.max(StoredConversationMetadataSaas.free_model_counted_at))
        .join(
            StoredConversationMetadata,
            StoredConversationMetadata.conversation_id
            == StoredConversationMetadataSaas.conversation_id,
        )
        .where(
            StoredConversationMetadata.sandbox_id == sandbox_id,
            StoredConversationMetadataSaas.user_id == UUID(user_id),
        )
        .scalar_subquery()
    )
    async with a_session_maker() as session:
        if await _count_today_until(session, user_id, latest_counted_at) <= limit:
            return
        org_id = await session.scalar(
            select(StoredSandbox.credential_org_id).where(
                StoredSandbox.id == sandbox_id
            )
        )
        if await _is_exempt(session, user_id, org_id):
            return
        used = await count_today(session, user_id)
    _log_event('resume_refused', user_id, limit, used, sandbox_id=sandbox_id)
    raise DailyFreeModelConversationLimitReached(limit, used)


async def record_conversation(
    conversation_id: UUID, sandbox: SandboxRecord, llm: LLM
) -> None:
    """Count a free-model conversation once; pause its sandbox while over the limit."""
    limit = configured_limit()
    user_id = sandbox.created_by_user_id
    if limit is None or not user_id or not _uses_managed_key(llm):
        return
    conversation = (
        StoredConversationMetadataSaas.conversation_id == str(conversation_id),
        StoredConversationMetadataSaas.user_id == UUID(user_id),
    )
    created_today = (
        select(StoredConversationMetadata.conversation_id)
        .where(
            StoredConversationMetadata.conversation_id == str(conversation_id),
            StoredConversationMetadata.created_at >= _today_start(),
        )
        .exists()
    )
    async with a_session_maker() as session:
        if not await _runs_free_model(session, llm.model):
            return
        await session.execute(
            update(StoredConversationMetadataSaas)
            .where(
                *conversation,
                StoredConversationMetadataSaas.free_model_counted_at.is_(None),
                created_today,
            )
            .values(free_model_counted_at=datetime.now(UTC))
        )
        await session.commit()
        counted_at = (
            select(StoredConversationMetadataSaas.free_model_counted_at)
            .where(*conversation)
            .scalar_subquery()
        )
        if await _count_today_until(session, user_id, counted_at) <= limit:
            return
        if await _is_exempt(session, user_id, sandbox.credential_org_id):
            return
        used = await count_today(session, user_id)

    # A conversation created directly on an agent-server cannot be refused.
    paused = await _pause_if_running(sandbox.id, user_id)
    if paused is not None:
        _log_event(
            'sandbox_paused',
            user_id,
            limit,
            used,
            sandbox_id=sandbox.id,
            conversation_id=str(conversation_id),
            paused=paused,
        )


async def _pause_if_running(sandbox_id: str, user_id: str) -> bool | None:
    """Pause a running sandbox; None when it is not running or already being paused."""
    if sandbox_id in _pausing:
        return None
    _pausing.add(sandbox_id)
    try:
        state = InjectorState()
        setattr(state, USER_CONTEXT_ATTR, SpecifyUserContext(user_id=user_id))
        async with get_sandbox_service(state) as sandbox_service:
            info = await sandbox_service.get_sandbox(sandbox_id)
            if info is None or info.status != SandboxStatus.RUNNING:
                return None
            return await sandbox_service.pause_sandbox(sandbox_id)
    finally:
        _pausing.discard(sandbox_id)


def schedule_record_conversation(
    conversation_id: UUID, sandbox: SandboxRecord, llm: LLM
) -> None:
    """Run ``record_conversation`` without delaying the caller."""
    if configured_limit() is None or not _uses_managed_key(llm):
        return

    async def run() -> None:
        try:
            await record_conversation(conversation_id, sandbox, llm)
        except Exception:
            logger.exception(
                'free_model_conversation_limit:record_failed',
                extra={'sandbox_id': sandbox.id},
            )

    task = asyncio.create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)
