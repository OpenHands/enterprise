"""Operations on GitLab relay leases and brokered sandbox rows (OHE-4328)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import exists, select, update
from sqlalchemy.sql.elements import ColumnElement

from openhands.app_server.sandbox.sandbox_store import (
    SandboxGitLabAccess,
    StoredSandbox,
)
from storage.database import a_session_maker
from storage.gitlab_relay_lease import LEASE_ACCESS_VALUES, GitLabRelayLease


def lease_digest(lease: str) -> str:
    """The SHA-256 hex digest the store keeps instead of the lease."""
    return hashlib.sha256(lease.encode()).hexdigest()


@dataclass(frozen=True)
class LeaseScope:
    """Everything a lease is bound to, except its pod."""

    user_id: UUID
    org_id: UUID
    conversation_id: UUID
    sandbox_id: str
    git_provider_id: int | None
    gitlab_host: str
    project_id: int
    project_path: str
    access: str
    provider: str = 'gitlab'
    github_app_id: int | None = None
    github_installation_id: int | None = None
    github_connection_version: datetime | None = None


@dataclass(frozen=True)
class SandboxGitLabRecord:
    """The fields of a sandbox row the GitLab policy reads."""

    sandbox_id: str
    created_by_user_id: str | None
    credential_org_id: UUID | None
    gitlab_access: str


class GitLabRelayLeaseStore:
    @staticmethod
    async def mint(
        scope: LeaseScope,
        pod_uid: str,
        ttl: timedelta,
        *,
        automation_attempt: bool = False,
    ) -> tuple[str, GitLabRelayLease]:
        """Mint a lease for ``scope`` pinned to ``pod_uid``.

        Revokes the sandbox's active lease in the same transaction, so a
        sandbox never has two. Returns the opaque value (shown once, never
        stored) and the row.
        """
        if scope.access not in LEASE_ACCESS_VALUES:
            raise ValueError('invalid lease access')
        if not pod_uid:
            raise ValueError('a lease needs a pod uid')
        value = secrets.token_urlsafe(32)
        digest = lease_digest(value)
        now = datetime.now(UTC)
        row = GitLabRelayLease(
            lease_digest=digest,
            user_id=scope.user_id,
            org_id=scope.org_id,
            conversation_id=scope.conversation_id,
            sandbox_id=scope.sandbox_id,
            git_provider_id=scope.git_provider_id,
            gitlab_host=scope.gitlab_host,
            project_id=scope.project_id,
            project_path=scope.project_path,
            access=scope.access,
            provider=scope.provider,
            github_app_id=scope.github_app_id,
            github_installation_id=scope.github_installation_id,
            github_connection_version=scope.github_connection_version,
            pod_uid=pod_uid,
            created_at=now,
            expires_at=now + ttl,
        )
        commit_started = False
        try:
            async with a_session_maker() as session:
                if automation_attempt:
                    from server.gitlab_relay.automation_attempt import (
                        require_active_attempt,
                    )

                    await require_active_attempt(
                        session, scope.user_id, scope.org_id, scope.conversation_id
                    )
                await session.execute(
                    update(GitLabRelayLease)
                    .where(
                        GitLabRelayLease.sandbox_id == scope.sandbox_id,
                        GitLabRelayLease.revoked_at.is_(None),
                    )
                    .values(revoked_at=now)
                )
                session.add(row)
                commit_started = True
                await session.commit()
                await session.refresh(row)
                session.expunge(row)
        except BaseException:
            # Close the mint transaction before cleaning up a row that
            # may have persisted before the caller received it.
            if commit_started:
                await asyncio.shield(GitLabRelayLeaseStore._revoke_unreturned(digest))
            raise
        return value, row

    @staticmethod
    async def _revoke_unreturned(digest: str) -> None:
        """Revoke a minted row whose value never reached the caller."""
        try:
            await GitLabRelayLeaseStore._revoke_active(
                GitLabRelayLease.lease_digest == digest
            )
        except Exception:
            logging.getLogger(__name__).exception(
                'gitlab_relay:unreturned_lease_revoke_failed'
            )

    @staticmethod
    async def get_active(lease: str) -> GitLabRelayLease | None:
        """The active, unexpired lease with this value, or None."""
        if not lease:
            return None
        async with a_session_maker() as session:
            row = await session.scalar(
                select(GitLabRelayLease).where(
                    GitLabRelayLease.lease_digest == lease_digest(lease),
                    GitLabRelayLease.revoked_at.is_(None),
                    GitLabRelayLease.expires_at > datetime.now(UTC),
                )
            )
            if row is not None:
                session.expunge(row)
            return row

    @staticmethod
    async def get_latest_for_sandbox(sandbox_id: str) -> GitLabRelayLease | None:
        """The sandbox's most recent lease, active or not: its project choice."""
        async with a_session_maker() as session:
            row = await session.scalar(
                select(GitLabRelayLease)
                .where(GitLabRelayLease.sandbox_id == sandbox_id)
                .order_by(GitLabRelayLease.created_at.desc())
                .limit(1)
            )
            if row is not None:
                session.expunge(row)
            return row

    @staticmethod
    async def revoke_for_sandbox(sandbox_id: str) -> int:
        """Revoke the sandbox's active lease. Returns how many were revoked."""
        return await GitLabRelayLeaseStore._revoke_active(
            GitLabRelayLease.sandbox_id == sandbox_id
        )

    @staticmethod
    async def revoke(lease_id: UUID) -> int:
        """Revoke this one lease if it is still active; 1 if it was, else 0.

        Unlike ``revoke_for_sandbox`` it leaves any other lease of the
        sandbox alone, such as one a retry or resume minted since.
        """
        return await GitLabRelayLeaseStore._revoke_active(
            GitLabRelayLease.id == lease_id
        )

    @staticmethod
    async def _revoke_active(*conditions: ColumnElement[bool]) -> int:
        """Revoke the active leases matching ``conditions``; how many."""
        async with a_session_maker() as session:
            result = await session.execute(
                update(GitLabRelayLease)
                .where(*conditions, GitLabRelayLease.revoked_at.is_(None))
                .values(revoked_at=datetime.now(UTC))
            )
            await session.commit()
            return result.rowcount or 0

    @staticmethod
    async def get_sandbox_record(sandbox_id: str) -> SandboxGitLabRecord | None:
        """The sandbox row's owner, org and GitLab mode; None when it is gone."""
        async with a_session_maker() as session:
            row = (
                await session.execute(
                    select(
                        StoredSandbox.id,
                        StoredSandbox.created_by_user_id,
                        StoredSandbox.credential_org_id,
                        StoredSandbox.gitlab_access,
                    ).where(StoredSandbox.id == sandbox_id)
                )
            ).first()
        if row is None:
            return None
        return SandboxGitLabRecord(
            sandbox_id=row[0],
            created_by_user_id=row[1],
            credential_org_id=row[2],
            gitlab_access=row[3],
        )

    @staticmethod
    async def user_has_brokered_sandbox(
        user_id: str, *, credential_org_id: UUID | None = None
    ) -> bool:
        """Whether any sandbox row of ``user_id`` is brokered.

        With ``credential_org_id``, only sandboxes whose credentials belong to
        that org count (an org-bound reference reads that org's secrets only).
        """
        conditions = [
            StoredSandbox.created_by_user_id == user_id,
            StoredSandbox.gitlab_access.in_(
                (
                    SandboxGitLabAccess.BROKERED.value,
                    SandboxGitLabAccess.BROKERED_GITHUB.value,
                )
            ),
        ]
        if credential_org_id is not None:
            conditions.append(StoredSandbox.credential_org_id == credential_org_id)
        async with a_session_maker() as session:
            return bool(await session.scalar(select(exists().where(*conditions))))
