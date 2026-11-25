"""App-owned record of the sandboxes every backend creates.

Ownership lives here because it drives an authorization decision:
``session_auth.validate_session_key`` reads ``created_by_user_id`` off the
sandbox, and ``sandbox_router`` uses it to pick whose secrets, provider tokens
and unmasked ``llm_api_key`` to release.
"""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import (
    CheckConstraint,
    Index,
    Select,
    String,
    Uuid,
    func,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from openhands.app_server.errors import AuthError
from openhands.app_server.sandbox.sandbox_models import SandboxStartedBy
from openhands.app_server.user.specifiy_user_context import ADMIN
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.utils.sql_utils import Base, StoredSecretStr, UtcDateTime

REMOTE_BACKEND = 'remote'
DOCKER_BACKEND = 'docker'
E2B_BACKEND = 'e2b'
K8S_AGENT_SANDBOX_BACKEND = 'k8s-agent-sandbox'
OPENSANDBOX_BACKEND = 'opensandbox'

# The header a sandbox's webhook spec carries its webhook key in. Not
# ``X-Session-API-Key``: the agent server overwrites that one with the session
# key whenever it holds one.
CALLBACK_KEY_HEADER = 'X-Callback-Key'


class SandboxGitLabAccess(StrEnum):
    """How a sandbox reaches GitLab (OHE-4328). Fixed when the row is created.

    ``direct``: the sandbox gets the owner's GitLab credentials as before.
    Every row older than the column is ``direct``. ``brokered``: it never
    holds a GitLab credential; its git reaches one project through the GitLab
    relay. A database trigger refuses any change of the value, so a direct
    sandbox can never be promoted in place, nor a brokered one demoted.
    """

    DIRECT = 'direct'
    BROKERED = 'brokered'


class LifecycleState(StrEnum):
    """What the app last did to a sandbox, or saw it do.

    It is not the live status, which only the provider knows.
    """

    RUNNING = 'running'
    PAUSED = 'paused'


def hash_session_api_key(session_api_key: str) -> str:
    """Hash a session API key using SHA-256."""
    return hashlib.sha256(session_api_key.encode()).hexdigest()


def generate_callback_key() -> str:
    """A random webhook key for one sandbox.

    It is a separate random value from the session API key, so the two are
    never equal or derived from one another.
    """
    return secrets.token_urlsafe(32)


def hash_callback_key(callback_key: str) -> str:
    """Hash a webhook key using SHA-256.

    The prefix keeps the hash of a webhook key from ever matching the hash of
    the same string used as a session API key.
    """
    return hashlib.sha256(f'callback:{callback_key}'.encode()).hexdigest()


class StoredSandbox(Base):
    """A sandbox the app created, and who it belongs to.

    Every backend shares this table. It keeps the name ``v1_remote_sandbox``
    because renaming a live table breaks app servers still running the
    previous release during a deploy.

    ``backend`` keeps each backend's rows apart, so a deployment that switches
    ``RUNTIME`` does not read one backend's rows through another's provider.
    Rows written without one are the remote backend's.

    ``session_api_key`` is the key itself, encrypted at rest, for backends
    that cannot read a key back from the provider. The hash serves the indexed
    lookup on the webhook path.

    ``lifecycle_state``, ``state_changed_at`` and ``last_active_at`` record
    when a sandbox last started, resumed or paused, and when its agent was last
    seen working. ``ManagedSandboxService`` keeps them current for every
    backend except remote. runtime-api tracks its own.
    """

    __tablename__ = 'v1_remote_sandbox'
    __table_args__ = (
        CheckConstraint(
            "gitlab_access IN ('direct', 'brokered')",
            name='ck_v1_remote_sandbox_gitlab_access',
        ),
        Index(
            'ix_v1_remote_sandbox_backend_lifecycle_state',
            'backend',
            'lifecycle_state',
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    backend: Mapped[str] = mapped_column(String, server_default=REMOTE_BACKEND)
    created_by_user_id: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )
    # Immutable launch context. NULL legacy rows must never infer it from the owner.
    credential_org_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    # What started the sandbox, as ``SandboxStartedBy.value``. NULL for rows
    # older than the column; conversation grouping treats those as before.
    started_by: Mapped[str | None] = mapped_column(String, nullable=True)
    # The Agent Profile the sandbox was started with. NULL when the start
    # resolved no profile, and for rows older than the column. A launch that
    # shares sandboxes joins only one whose value equals its own.
    agent_profile_id: Mapped[str | None] = mapped_column(String, nullable=True)
    sandbox_spec_id: Mapped[str] = mapped_column(String, index=True)
    # The image the sandbox was launched with, when the spec ID is not the image
    # (config-name specs keep their ID across an image bump). NULL when the ID is
    # the image, or the row is older than the column.
    sandbox_image: Mapped[str | None] = mapped_column(String, nullable=True)
    # ``SandboxGitLabAccess.value``, immutable (see the enum).
    gitlab_access: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default=SandboxGitLabAccess.DIRECT.value,
        server_default=SandboxGitLabAccess.DIRECT.value,
    )
    session_api_key_hash: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )
    session_api_key: Mapped[SecretStr | None] = mapped_column(
        StoredSecretStr, nullable=True
    )
    # Hash of the key the sandbox presents on the webhook endpoints
    # (``X-Callback-Key``). NULL for a sandbox that authenticates its webhooks
    # with its session key: rows older than the column, and sandboxes whose
    # runtime did not take a webhook spec. The key itself is never stored.
    callback_key_hash: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )
    # Access level of the credentials the sandbox holds (``api_keys.token_role``
    # names). Fixed at start. NULL is full access, which every earlier sandbox has.
    sandbox_permission_level: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, server_default=func.now(), index=True
    )
    lifecycle_state: Mapped[str] = mapped_column(
        String, server_default=LifecycleState.RUNNING.value
    )
    state_changed_at: Mapped[datetime] = mapped_column(
        UtcDateTime, server_default=func.now()
    )
    last_active_at: Mapped[datetime] = mapped_column(
        UtcDateTime, server_default=func.now()
    )


def sandbox_started_by(stored_sandbox: StoredSandbox) -> SandboxStartedBy | None:
    """What started a stored sandbox, or None for a row older than the column."""
    value = stored_sandbox.started_by
    return SandboxStartedBy(value) if value else None


def mark_running(stored_sandbox: StoredSandbox) -> None:
    """Record that a sandbox has just started or resumed.

    Its agent counts as active from this moment.
    """
    now = datetime.now(UTC)
    stored_sandbox.lifecycle_state = LifecycleState.RUNNING
    stored_sandbox.state_changed_at = now
    stored_sandbox.last_active_at = now


def mark_paused(stored_sandbox: StoredSandbox) -> None:
    """Record that a sandbox is paused.

    A row that already says paused keeps the time it was paused at.
    """
    if stored_sandbox.lifecycle_state != LifecycleState.PAUSED:
        stored_sandbox.lifecycle_state = LifecycleState.PAUSED
        stored_sandbox.state_changed_at = datetime.now(UTC)


@dataclass
class StoredSandboxPage:
    """One page of stored sandboxes, newest first."""

    items: list[StoredSandbox]
    next_page_id: str | None


async def require_user_id(user_context: UserContext) -> str:
    """Return the caller's user id, or raise ``AuthError`` when there is none."""
    user_id = await user_context.get_user_id()
    if not user_id:
        raise AuthError('User authentication required')
    return user_id


async def secure_select(
    user_context: UserContext, backend: str
) -> Select[tuple[StoredSandbox]]:
    """Select over one backend's sandboxes that the caller may see.

    A user sees only their own rows. ``ADMIN`` sees every row, because session
    key auth, webhooks and the integration callbacks read sandboxes across
    users. Any other caller without a user id is refused.
    """
    query = select(StoredSandbox).where(StoredSandbox.backend == backend)
    if user_context == ADMIN:
        return query
    user_id = await require_user_id(user_context)
    return query.where(StoredSandbox.created_by_user_id == user_id)


async def get_stored_sandbox(
    db_session: AsyncSession,
    user_context: UserContext,
    backend: str,
    sandbox_id: str,
    for_update: bool = False,
) -> StoredSandbox | None:
    """Get a sandbox by id, or None when the caller may not see it.

    With ``for_update`` the row stays locked until the transaction ends. Every
    transition takes this lock, so two transitions of one sandbox run one after
    the other, across app servers.
    """
    stmt = await secure_select(user_context, backend)
    stmt = stmt.where(StoredSandbox.id == sandbox_id)
    if for_update:
        # A row already in the session is read again once locked, so the
        # caller never acts on values from before the lock.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    result = await db_session.execute(stmt)
    return result.scalar_one_or_none()


async def lock_stored_sandbox_if_free(
    db_session: AsyncSession, backend: str, sandbox_id: str
) -> StoredSandbox | None:
    """Lock a sandbox's row for the lifecycle worker, without waiting.

    Returns None when the row is gone, or when a transition holds its lock.
    Either way the worker leaves the sandbox alone until its next pass.
    """
    stmt = (
        select(StoredSandbox)
        .where(StoredSandbox.backend == backend, StoredSandbox.id == sandbox_id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    result = await db_session.execute(stmt)
    return result.scalar_one_or_none()


async def get_stored_sandbox_by_session_api_key(
    db_session: AsyncSession,
    user_context: UserContext,
    backend: str,
    session_api_key: str,
) -> StoredSandbox | None:
    """Get a sandbox by session API key, on the hash index."""
    stmt = await secure_select(user_context, backend)
    stmt = stmt.where(
        StoredSandbox.session_api_key_hash == hash_session_api_key(session_api_key)
    )
    result = await db_session.execute(stmt)
    return result.scalar_one_or_none()


async def get_stored_sandbox_by_callback_key(
    db_session: AsyncSession,
    user_context: UserContext,
    backend: str,
    callback_key: str,
) -> StoredSandbox | None:
    """Get a sandbox by its webhook key, on the hash index."""
    stmt = await secure_select(user_context, backend)
    stmt = stmt.where(
        StoredSandbox.callback_key_hash == hash_callback_key(callback_key)
    )
    result = await db_session.execute(stmt)
    return result.scalar_one_or_none()


async def search_stored_sandboxes(
    db_session: AsyncSession,
    user_context: UserContext,
    backend: str,
    page_id: str | None,
    limit: int,
) -> StoredSandboxPage:
    """Page over the caller's sandboxes, newest first.

    ``page_id`` is an offset. One extra row is read to decide whether there is
    a next page.
    """
    try:
        offset = int(page_id) if page_id is not None else 0
    except ValueError:
        offset = 0

    stmt = await secure_select(user_context, backend)
    stmt = (
        stmt.order_by(StoredSandbox.created_at.desc()).offset(offset).limit(limit + 1)
    )
    result = await db_session.execute(stmt)
    rows = list(result.scalars().all())

    has_more = len(rows) > limit
    if has_more:
        rows = rows[:limit]
    return StoredSandboxPage(
        items=rows,
        next_page_id=str(offset + limit) if has_more else None,
    )


async def get_credential_org_id(user_context: UserContext) -> UUID | None:
    """Capture the launch org from authenticated or integration context."""
    resolver_org_id = getattr(user_context, 'resolver_org_id', None)
    if resolver_org_id is not None:
        return resolver_org_id
    get_org_id = getattr(user_context, 'get_effective_org_id', None)
    if get_org_id is None:
        # Unclaimed-repository and no-repository resolver runs have no explicit
        # resolver org. Capture their authenticated default instead of creating
        # a new unbound sandbox. Auth validation errors must propagate.
        resolver_auth = getattr(user_context, 'saas_user_auth', None)
        get_org_id = getattr(resolver_auth, 'get_effective_org_id', None)
    return await get_org_id() if get_org_id is not None else None
