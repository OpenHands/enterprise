"""Database operations for Cyber: domains, authorizations, security tests, findings.

Every method is scoped by ``org_id`` and never trusts an id from a caller on
its own. Each opens its own session and commits what it changes.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from server.cyber.safety.verification import VERIFICATION_LIFETIME, CheckOutcome
from storage.cyber import (
    ACTIVE_RUN_STATUSES,
    DOMAIN_LAPSED,
    DOMAIN_VERIFIED,
    FINDING_OPEN,
    FIX_STARTING,
    RUN_RUNNING,
    RUN_STARTING,
    CyberAuthorization,
    CyberDomain,
    CyberFinding,
    CyberFixRun,
    CyberRun,
)
from storage.database import a_session_maker


class CyberNotFoundError(Exception):
    """Nothing with that id in the organization."""


class CyberDomainExistsError(Exception):
    """The organization already has that hostname."""


class CyberStore:
    # --- domains ---

    async def list_domains(self, org_id: UUID) -> list[CyberDomain]:
        async with a_session_maker() as session:
            rows = await session.scalars(
                select(CyberDomain)
                .where(CyberDomain.org_id == org_id)
                .order_by(CyberDomain.created_at, CyberDomain.hostname)
            )
            return list(rows)

    async def get_domain(self, org_id: UUID, domain_id: UUID) -> CyberDomain:
        async with a_session_maker() as session:
            domain = await session.scalar(
                select(CyberDomain).where(
                    CyberDomain.org_id == org_id, CyberDomain.id == domain_id
                )
            )
        if domain is None:
            raise CyberNotFoundError('No such domain.')
        return domain

    async def add_domain(
        self, org_id: UUID, user_id: UUID, hostname: str, token: str
    ) -> CyberDomain:
        domain = CyberDomain(
            id=uuid4(),
            org_id=org_id,
            hostname=hostname,
            token=token,
            created_by_user_id=user_id,
        )
        async with a_session_maker() as session:
            session.add(domain)
            try:
                await session.commit()
            except IntegrityError as error:
                raise CyberDomainExistsError(
                    f'{hostname} was already added.'
                ) from error
            await session.refresh(domain)
        return domain

    async def record_check(
        self,
        org_id: UUID,
        domain_id: UUID,
        outcome: CheckOutcome,
        *,
        at: datetime,
        local_test: bool = False,
    ) -> CyberDomain:
        """Store the result of a lookup made at ``at``.

        Found: the domain is verified for another ``VERIFICATION_LIFETIME``.
        Not found: a verified domain lapses. No answer: only the attempt is
        recorded, because nothing was learned about the record.
        """
        values: dict = {'last_checked_at': at, 'last_check_result': outcome.value}
        if outcome is CheckOutcome.FOUND:
            values.update(
                status=DOMAIN_VERIFIED,
                verified_at=func.coalesce(CyberDomain.verified_at, at),
                expires_at=at + VERIFICATION_LIFETIME,
                local_test=local_test,
            )
        async with a_session_maker() as session:
            if outcome is CheckOutcome.NOT_FOUND:
                await session.execute(
                    update(CyberDomain)
                    .where(
                        CyberDomain.org_id == org_id,
                        CyberDomain.id == domain_id,
                        CyberDomain.status == DOMAIN_VERIFIED,
                    )
                    .values(status=DOMAIN_LAPSED)
                )
            await session.execute(
                update(CyberDomain)
                .where(CyberDomain.org_id == org_id, CyberDomain.id == domain_id)
                .values(**values)
            )
            await session.commit()
        return await self.get_domain(org_id, domain_id)

    async def delete_domain(self, org_id: UUID, domain_id: UUID) -> CyberDomain:
        domain = await self.get_domain(org_id, domain_id)
        async with a_session_maker() as session:
            await session.execute(
                delete(CyberDomain).where(
                    CyberDomain.org_id == org_id, CyberDomain.id == domain_id
                )
            )
            await session.commit()
        return domain

    # --- authorizations ---

    async def add_authorization(
        self, domain: CyberDomain, user_id: UUID, text_version: str
    ) -> CyberAuthorization:
        record = CyberAuthorization(
            id=uuid4(),
            org_id=domain.org_id,
            domain_id=domain.id,
            hostname=domain.hostname,
            user_id=user_id,
            text_version=text_version,
        )
        async with a_session_maker() as session:
            session.add(record)
            await session.commit()
            await session.refresh(record)
        return record

    async def latest_authorization(
        self, org_id: UUID, user_id: UUID, hostname: str, text_version: str
    ) -> CyberAuthorization | None:
        """This person's confirmation for the hostname, in the current wording."""
        async with a_session_maker() as session:
            return await session.scalar(
                select(CyberAuthorization)
                .where(
                    CyberAuthorization.org_id == org_id,
                    CyberAuthorization.user_id == user_id,
                    CyberAuthorization.hostname == hostname,
                    CyberAuthorization.text_version == text_version,
                )
                .order_by(CyberAuthorization.confirmed_at.desc())
                .limit(1)
            )

    async def authorized_hostnames(
        self, org_id: UUID, user_id: UUID, text_version: str
    ) -> set[str]:
        async with a_session_maker() as session:
            rows = await session.scalars(
                select(CyberAuthorization.hostname).where(
                    CyberAuthorization.org_id == org_id,
                    CyberAuthorization.user_id == user_id,
                    CyberAuthorization.text_version == text_version,
                )
            )
            return set(rows)

    # --- security tests ---

    async def create_run(
        self,
        *,
        domain: CyberDomain,
        user_id: UUID,
        conversation_id: UUID,
        authorization_id: UUID,
        gateway_token_digest: str,
    ) -> CyberRun:
        run = CyberRun(
            id=uuid4(),
            org_id=domain.org_id,
            domain_id=domain.id,
            hostname=domain.hostname,
            user_id=user_id,
            conversation_id=conversation_id,
            authorization_id=authorization_id,
            gateway_token_digest=gateway_token_digest,
            local_test=domain.local_test,
        )
        async with a_session_maker() as session:
            session.add(run)
            await session.commit()
            await session.refresh(run)
        return run

    async def get_run(self, org_id: UUID, run_id: UUID) -> CyberRun:
        async with a_session_maker() as session:
            run = await session.scalar(
                select(CyberRun).where(CyberRun.org_id == org_id, CyberRun.id == run_id)
            )
        if run is None:
            raise CyberNotFoundError('No such security test.')
        return run

    async def get_run_for_conversation(
        self, org_id: UUID, conversation_id: UUID
    ) -> CyberRun | None:
        async with a_session_maker() as session:
            return await session.scalar(
                select(CyberRun).where(
                    CyberRun.org_id == org_id,
                    CyberRun.conversation_id == conversation_id,
                )
            )

    async def get_run_by_conversation(self, conversation_id: UUID) -> CyberRun | None:
        """The security test of a conversation, in any organization.

        For a caller that is identified by the conversation alone; it must
        check for itself that the test is the caller's.
        """
        async with a_session_maker() as session:
            return await session.scalar(
                select(CyberRun).where(CyberRun.conversation_id == conversation_id)
            )

    async def get_run_by_gateway_token(self, token_digest: str) -> CyberRun | None:
        """The security test a gateway credential belongs to, in any organization."""
        async with a_session_maker() as session:
            return await session.scalar(
                select(CyberRun).where(CyberRun.gateway_token_digest == token_digest)
            )

    async def mark_run_running(
        self, run_id: UUID, sandbox_id: str, at: datetime
    ) -> None:
        """Only a test that is still starting begins; one that was stopped stays stopped."""
        async with a_session_maker() as session:
            await session.execute(
                update(CyberRun)
                .where(CyberRun.id == run_id, CyberRun.status == RUN_STARTING)
                .values(status=RUN_RUNNING, sandbox_id=sandbox_id, started_at=at)
            )
            await session.commit()

    async def end_run(
        self,
        run_id: UUID,
        status: str,
        *,
        at: datetime,
        stop_reason: str | None = None,
    ) -> bool:
        """End a test that has not ended yet. Whether this call ended it."""
        async with a_session_maker() as session:
            result = await session.execute(
                update(CyberRun)
                .where(CyberRun.id == run_id, CyberRun.status.in_(ACTIVE_RUN_STATUSES))
                .values(status=status, stop_reason=stop_reason, ended_at=at)
            )
            await session.commit()
            return bool(result.rowcount)

    async def set_run_phase(self, run_id: UUID, phase: str) -> None:
        async with a_session_maker() as session:
            await session.execute(
                update(CyberRun)
                .where(CyberRun.id == run_id, CyberRun.status.in_(ACTIVE_RUN_STATUSES))
                .values(phase=phase)
            )
            await session.commit()

    async def add_run_requests(self, run_id: UUID, allowed: int, refused: int) -> None:
        async with a_session_maker() as session:
            await session.execute(
                update(CyberRun)
                .where(CyberRun.id == run_id)
                .values(
                    requests_allowed=CyberRun.requests_allowed + allowed,
                    requests_refused=CyberRun.requests_refused + refused,
                )
            )
            await session.commit()

    async def ended_run_ids(self, run_ids: Sequence[UUID]) -> set[UUID]:
        """Which of these tests are no longer active."""
        if not run_ids:
            return set()
        async with a_session_maker() as session:
            active = await session.scalars(
                select(CyberRun.id).where(
                    CyberRun.id.in_(run_ids), CyberRun.status.in_(ACTIVE_RUN_STATUSES)
                )
            )
            return set(run_ids) - set(active)

    # --- findings ---

    async def add_finding(self, run: CyberRun, **fields: str) -> CyberFinding:
        finding = CyberFinding(id=uuid4(), org_id=run.org_id, run_id=run.id, **fields)
        async with a_session_maker() as session:
            session.add(finding)
            await session.commit()
            await session.refresh(finding)
        return finding

    async def list_findings(
        self, org_id: UUID, run_id: UUID | None = None
    ) -> list[CyberFinding]:
        """An organization's findings, or one test's, oldest first."""
        conditions = [CyberFinding.org_id == org_id]
        if run_id is not None:
            conditions.append(CyberFinding.run_id == run_id)
        async with a_session_maker() as session:
            rows = await session.scalars(
                select(CyberFinding)
                .where(*conditions)
                .order_by(CyberFinding.created_at, CyberFinding.id)
            )
            return list(rows)

    async def count_open_findings(self, org_id: UUID) -> int:
        async with a_session_maker() as session:
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(CyberFinding)
                    .where(
                        CyberFinding.org_id == org_id,
                        CyberFinding.status == FINDING_OPEN,
                    )
                )
                or 0
            )

    async def get_finding(self, org_id: UUID, finding_id: UUID) -> CyberFinding:
        async with a_session_maker() as session:
            finding = await session.scalar(
                select(CyberFinding).where(
                    CyberFinding.org_id == org_id, CyberFinding.id == finding_id
                )
            )
        if finding is None:
            raise CyberNotFoundError('No such finding.')
        return finding

    async def set_finding_status(
        self, org_id: UUID, finding_id: UUID, status: str
    ) -> CyberFinding:
        async with a_session_maker() as session:
            await session.execute(
                update(CyberFinding)
                .where(CyberFinding.org_id == org_id, CyberFinding.id == finding_id)
                .values(status=status)
            )
            await session.commit()
        return await self.get_finding(org_id, finding_id)

    # --- fixes ---

    async def create_fix_run(
        self,
        finding: CyberFinding,
        *,
        user_id: UUID,
        conversation_id: UUID,
        repository: str,
        base_branch: str | None,
    ) -> CyberFixRun:
        fix_run = CyberFixRun(
            id=uuid4(),
            org_id=finding.org_id,
            finding_id=finding.id,
            user_id=user_id,
            conversation_id=conversation_id,
            repository=repository,
            base_branch=base_branch,
            status=FIX_STARTING,
        )
        async with a_session_maker() as session:
            session.add(fix_run)
            await session.commit()
            await session.refresh(fix_run)
        return fix_run

    async def get_fix_run_for_conversation(
        self, conversation_id: UUID
    ) -> CyberFixRun | None:
        async with a_session_maker() as session:
            return await session.scalar(
                select(CyberFixRun).where(
                    CyberFixRun.conversation_id == conversation_id
                )
            )

    async def update_fix_run(self, fix_run_id: UUID, **values) -> None:
        async with a_session_maker() as session:
            await session.execute(
                update(CyberFixRun)
                .where(CyberFixRun.id == fix_run_id)
                .values(updated_at=func.now(), **values)
            )
            await session.commit()

    async def pull_request_numbers(
        self, conversation_ids: Sequence[UUID]
    ) -> dict[UUID, int]:
        """The pull request each of these conversations opened, when it did."""
        # Imported here: the conversation table's module imports much of the app.
        from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
            StoredConversationMetadata,
        )

        if not conversation_ids:
            return {}
        async with a_session_maker() as session:
            rows = await session.execute(
                select(
                    StoredConversationMetadata.conversation_id,
                    StoredConversationMetadata.pr_number,
                ).where(
                    StoredConversationMetadata.conversation_id.in_(
                        [str(conversation_id) for conversation_id in conversation_ids]
                    )
                )
            )
            return {
                UUID(conversation_id): numbers[-1]
                for conversation_id, numbers in rows
                if numbers
            }

    async def latest_fix_runs(
        self, org_id: UUID, finding_ids: Sequence[UUID]
    ) -> dict[UUID, CyberFixRun]:
        """The most recent fix of each finding, for those that have one."""
        if not finding_ids:
            return {}
        async with a_session_maker() as session:
            rows = await session.scalars(
                select(CyberFixRun)
                .where(
                    CyberFixRun.org_id == org_id,
                    CyberFixRun.finding_id.in_(finding_ids),
                )
                .order_by(CyberFixRun.created_at)
            )
            return {fix_run.finding_id: fix_run for fix_run in rows}
