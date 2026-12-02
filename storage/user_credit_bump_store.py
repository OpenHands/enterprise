from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from storage.user_credit_bump import UserCreditBump


@dataclass
class UserCreditBumpStore:
    db_session: AsyncSession

    async def count_successful_for_user(self, user_id: UUID) -> int:
        return (
            await self.db_session.scalar(
                select(func.count(UserCreditBump.id)).where(
                    UserCreditBump.target_user_id == user_id,
                    UserCreditBump.status == UserCreditBump.STATUS_SUCCEEDED,
                )
            )
            or 0
        )

    async def latest_successful_for_user(self, user_id: UUID) -> UserCreditBump | None:
        result = await self.db_session.execute(
            select(UserCreditBump)
            .where(
                UserCreditBump.target_user_id == user_id,
                UserCreditBump.status == UserCreditBump.STATUS_SUCCEEDED,
            )
            .order_by(
                UserCreditBump.completed_at.desc().nullslast(),
                UserCreditBump.id.desc(),
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def successful_counts_for_users(
        self, user_ids: Sequence[UUID]
    ) -> dict[UUID, int]:
        if not user_ids:
            return {}
        result = await self.db_session.execute(
            select(UserCreditBump.target_user_id, func.count(UserCreditBump.id))
            .where(
                UserCreditBump.target_user_id.in_(user_ids),
                UserCreditBump.status == UserCreditBump.STATUS_SUCCEEDED,
            )
            .group_by(UserCreditBump.target_user_id)
        )
        return {
            user_id: count for user_id, count in result.all() if user_id is not None
        }

    async def create_pending(
        self,
        *,
        target_user_id: UUID,
        target_user_email: str | None,
        team_id: str,
        requested_by_user_id: str | None,
        budget_increment: float,
        previous_budget: float | None,
        new_budget: float | None,
        reason: str | None,
        resolution_source: str | None,
    ) -> UserCreditBump:
        bump = UserCreditBump(
            target_user_id=target_user_id,
            target_user_email=target_user_email,
            team_id=team_id,
            requested_by_user_id=requested_by_user_id,
            budget_increment=budget_increment,
            previous_budget=previous_budget,
            new_budget=new_budget,
            reason=reason,
            resolution_source=resolution_source,
            status=UserCreditBump.STATUS_PENDING,
        )
        self.db_session.add(bump)
        await self.db_session.flush()
        await self.db_session.refresh(bump)
        return bump

    async def mark_completed(
        self,
        bump: UserCreditBump,
        *,
        status: str,
        member_count: int,
        error_message: str | None = None,
    ) -> UserCreditBump:
        bump.status = status
        bump.member_count = member_count
        bump.error_message = error_message
        bump.completed_at = datetime.now(UTC)
        await self.db_session.flush()
        await self.db_session.refresh(bump)
        return bump
