"""Serialize authorization, lease issuance and retirement for one Automation run."""

from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from storage.api_key import ApiKey
from storage.api_key_store import ApiKeyStore
from storage.database import a_session_maker
from storage.gitlab_relay_lease import GitLabRelayLease
from storage.user import User

# ApiKey.expires_at is stored as naive UTC. The fixed sentinel is checked
# before consulting a replica's clock.
_RETIRED_AT = datetime(1970, 1, 1)


class AutomationAuthorizationRetired(ValueError):
    """The launch authorization is absent, expired or already retired."""


def _key_name(run_id: UUID) -> str:
    return ApiKeyStore.make_system_key_name(f'gitlab-automation-{run_id}')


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
