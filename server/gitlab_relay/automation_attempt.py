"""Serialize authorization, lease issuance and retirement for one Automation run."""

from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from server.auth.access_levels import AUTOMATION_ATTEMPT_ROLE
from storage.api_key import ApiKey
from storage.api_key_store import ApiKeyStore
from storage.brokered_sandbox_allocation import BrokeredSandboxAllocation
from storage.database import a_session_maker
from storage.gitlab_relay_lease import GitLabRelayLease
from storage.user import User

# ApiKey.expires_at is stored as naive UTC. The fixed sentinel is checked
# before consulting a replica's clock.
_RETIRED_AT = datetime(1970, 1, 1)
_ATTEMPT_KEY_PREFIX = ApiKeyStore.make_system_key_name('gitlab-automation-')


class AutomationAuthorizationRetired(ValueError):
    """The launch authorization is absent, expired or already retired."""


def _key_name(run_id: UUID) -> str:
    return f'{_ATTEMPT_KEY_PREFIX}{run_id}'


def is_automation_attempt_key(name: str | None) -> bool:
    return name is not None and name.startswith(_ATTEMPT_KEY_PREFIX)


async def enforce_attempt_scope(
    request: Request, key_name: str | None, user_id: str, org_id: UUID | None
) -> None:
    """Allow only fresh launch and same-run polling, attachment and cleanup.

    The dedicated launch route checks the service key and the run bearer
    against its body. Polling must remain scoped even for legacy attempt keys
    whose token_role was originally NULL.
    """
    denied = HTTPException(403, 'Run credential does not authorize this request')
    if org_id is None or not is_automation_attempt_key(key_name):
        raise denied
    assert key_name is not None
    try:
        run_id = UUID(key_name.removeprefix(_ATTEMPT_KEY_PREFIX))
    except ValueError:
        raise denied from None
    route = request.scope.get('route')
    if not isinstance(route, APIRoute):
        raise denied

    operation = request.method, route.path
    if operation == ('POST', '/api/v1/app-conversations/brokered-automation'):
        return
    if operation == ('GET', '/api/v1/app-conversations'):
        ids = request.query_params.getlist('ids')
        try:
            if len(ids) == 1 and UUID(ids[0]) == run_id:
                return
        except ValueError:
            pass
        raise denied
    if operation == ('GET', '/api/v1/app-conversations/start-tasks'):
        ids = request.query_params.getlist('ids')
        if len(ids) != 1:
            raise denied
        try:
            task_id = UUID(ids[0])
        except ValueError:
            raise denied from None
        # Import here to keep the conversation service independent of auth
        # initialization.
        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationStartRequest,
        )
        from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
            StoredAppConversationStartTask,
        )

        async with a_session_maker() as session:
            task = await session.get(StoredAppConversationStartTask, task_id)
        if (
            task is None
            or task.deleted_at is not None
            or task.created_by_user_id != user_id
        ):
            raise denied
        # The JSON column returns the stored data on reads.
        try:
            start = AppConversationStartRequest.model_validate(task.request)
        except ValidationError:
            raise denied from None
        intent = start.brokered_automation
        if intent is not None and intent.run_id == run_id:
            return
        raise denied

    if operation == ('GET', '/api/v1/sandboxes'):
        ids = request.query_params.getlist('id')
        if len(ids) != 1:
            raise denied
        sandbox_id = ids[0]
    elif operation in (
        ('DELETE', '/api/v1/sandboxes/{sandbox_id}'),
        ('POST', '/api/v1/sandboxes/{sandbox_id}/pause'),
    ):
        sandbox_id = request.path_params.get('sandbox_id')
    else:
        raise denied
    async with a_session_maker() as session:
        allocation = await session.get(BrokeredSandboxAllocation, run_id)
        if (
            allocation is not None
            and str(allocation.user_id) == user_id
            and allocation.org_id == org_id
            and sandbox_id
            and allocation.sandbox_id == sandbox_id
        ):
            return
    raise denied


async def lock_automation_owner(session: AsyncSession, user_id: UUID) -> None:
    # The owner row exists before the first attempt, unlike a per-run key.
    await session.execute(select(User.id).where(User.id == user_id).with_for_update())


async def _lock_attempt(
    session: AsyncSession, user_id: UUID, org_id: UUID, run_id: UUID
) -> ApiKey | None:
    await lock_automation_owner(session, user_id)
    return await session.scalar(
        select(ApiKey).where(
            ApiKey.user_id == str(user_id),
            ApiKey.org_id == org_id,
            ApiKey.name == _key_name(run_id),
        )
    )


async def authorize_attempt(user_id: UUID, org_id: UUID, run_id: UUID) -> str:
    async with a_session_maker() as session, session.begin():
        record = await _lock_attempt(session, user_id, org_id, run_id)
        now = datetime.now(UTC).replace(tzinfo=None)
        if record is not None:
            if (
                record.expires_at is None
                or record.expires_at == _RETIRED_AT
                or record.expires_at <= now
            ):
                raise AutomationAuthorizationRetired()
            return record.key
        key = ApiKeyStore.get_instance().generate_api_key()
        session.add(
            ApiKey(
                key=key,
                user_id=str(user_id),
                org_id=org_id,
                name=_key_name(run_id),
                expires_at=now + timedelta(minutes=10),
                token_role=AUTOMATION_ATTEMPT_ROLE,
            )
        )
        return key


async def require_active_attempt(
    session: AsyncSession, user_id: UUID, org_id: UUID, run_id: UUID
) -> ApiKey:
    record = await _lock_attempt(session, user_id, org_id, run_id)
    if (
        record is None
        or record.expires_at is None
        or record.expires_at == _RETIRED_AT
        or record.expires_at <= datetime.now(UTC).replace(tzinfo=None)
    ):
        raise AutomationAuthorizationRetired()
    return record


async def verify_attempt_bearer(
    user_id: UUID, org_id: UUID, run_id: UUID, authorization: str
) -> None:
    scheme, _, bearer = authorization.partition(' ')
    if scheme.lower() != 'bearer' or not bearer:
        raise AutomationAuthorizationRetired()
    async with a_session_maker() as session, session.begin():
        record = await require_active_attempt(session, user_id, org_id, run_id)
        if not compare_digest(record.key.encode(), bearer.encode()):
            raise AutomationAuthorizationRetired()


async def retire_attempt(user_id: UUID, org_id: UUID, run_id: UUID) -> None:
    async with a_session_maker() as session, session.begin():
        record = await _lock_attempt(session, user_id, org_id, run_id)
        now = datetime.now(UTC)
        if record is None:
            # Keep an expired marker so a late authorization request cannot
            # reopen this attempt. No key material leaves this operation.
            session.add(
                ApiKey(
                    key=ApiKeyStore.get_instance().generate_api_key(),
                    user_id=str(user_id),
                    org_id=org_id,
                    name=_key_name(run_id),
                    expires_at=_RETIRED_AT,
                    token_role=AUTOMATION_ATTEMPT_ROLE,
                )
            )
        else:
            record.expires_at = _RETIRED_AT
        await session.execute(
            update(GitLabRelayLease)
            .where(
                GitLabRelayLease.user_id == user_id,
                GitLabRelayLease.org_id == org_id,
                GitLabRelayLease.conversation_id == run_id,
                GitLabRelayLease.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )


async def is_automation_attempt(user_id: UUID, org_id: UUID, run_id: UUID) -> bool:
    async with a_session_maker() as session:
        return (
            await session.scalar(
                select(ApiKey.id).where(
                    ApiKey.user_id == str(user_id),
                    ApiKey.org_id == org_id,
                    ApiKey.name == _key_name(run_id),
                )
            )
            is not None
        )
