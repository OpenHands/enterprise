import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.auth.terms_of_service import (
    current_terms_in_force,
    has_accepted_current_tos,
)
from server.constants import DEPLOYMENT_MODE
from server.logger import logger
from server.services.email_service import EmailService
from storage.budget_lock import lock_team_budget
from storage.database import a_session_maker
from storage.lite_llm_manager import LiteLlmManager
from storage.promotional_credit_adjustment import PromotionalCreditAdjustment
from storage.user import User

ENABLE_PROMOTIONAL_CREDITS = os.getenv(
    'ENABLE_PROMOTIONAL_CREDITS', 'true'
).lower() in ('true', '1')
PROMOTIONAL_CREDITS_USD = float(os.getenv('PROMOTIONAL_CREDITS_USD', '100'))
_FREE_TIER_BUDGET = 0.0

PENDING = 'pending'
APPLIED = 'applied'
NOT_APPLIED = 'not_applied'
NEEDS_REVIEW = 'needs_review'


def is_promotional_credits_enabled() -> bool:
    return DEPLOYMENT_MODE == 'cloud' and ENABLE_PROMOTIONAL_CREDITS


def is_promotional_credits_offered() -> bool:
    """Whether acceptance grants credits: the program is on and terms are in force."""
    return is_promotional_credits_enabled() and current_terms_in_force() is not None


def _credits_available(used: float) -> float:
    return max(PROMOTIONAL_CREDITS_USD - used, 0.0)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _same_cap(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) < 0.005


class CreditSyncError(Exception):
    """The grant is recorded but the credits do not match it yet."""


class _NeedsReview(Exception):
    pass


async def _personal_cap(user_id: str) -> tuple[float | None, float, bool]:
    """Return (cap, spend, free_tier). Free-tier cap is 0; unlimited is None."""
    team_info = await LiteLlmManager.get_user_team_info(user_id, user_id)
    budget = LiteLlmManager.get_budget_from_team_info(team_info, user_id, user_id)
    if budget is None:
        raise RuntimeError('Personal workspace budget is unavailable')
    max_budget, spend = budget
    if max_budget is None and await LiteLlmManager.is_free_tier_team(user_id):
        return _FREE_TIER_BUDGET, spend, True
    return max_budget, spend, False


def _needs_change(user: User) -> bool:
    granted = user.promotional_credits_granted_at is not None
    return not granted and _credits_available(user.promotional_credits_used) > 0


def _plan(user: User, cap: float | None, spend: float, free_tier: bool):
    if cap is None:
        logger.info(
            'promotional_credits:unlimited_budget_skipped',
            extra={'user_id': str(user.id)},
        )
        return None
    return PromotionalCreditAdjustment(
        user_id=user.id,
        kind='grant',
        status=PENDING,
        previous_cap=cap,
        target_cap=max(spend, cap) + _credits_available(user.promotional_credits_used),
        spend=spend,
        from_free_tier=free_tier,
    )


def _apply(user: User, adjustment: PromotionalCreditAdjustment) -> bool:
    """Apply a grant adjustment to the user; return True if a grant was newly applied."""
    if adjustment.kind != 'grant':
        return False
    newly_applied = user.promotional_credits_granted_at is None
    user.promotional_credits_granted_at = _now()
    user.promotional_credits_spend_at_grant = adjustment.spend
    user.promotional_credits_from_free_tier = adjustment.from_free_tier
    adjustment.status = APPLIED
    adjustment.resolved_at = _now()
    return newly_applied


@asynccontextmanager
async def _personal_budget_lock(user_id: str):
    # Mutual exclusion only: work inside commits on its own, and a pending
    # adjustment left by a crash is settled on the next sync.
    async with a_session_maker() as lock_session:
        await lock_team_budget(lock_session, user_id)
        yield
        await lock_session.commit()


class PromotionalCreditsService:
    @staticmethod
    async def grant_credits_for_acceptance(user_id: str) -> None:
        """Apply the promotional grant after a cloud user accepts the terms.

        Idempotent: a user who already has the grant is left alone. Any failure
        to reach LiteLLM raises CreditSyncError; the caller is expected to
        suppress it so terms acceptance still succeeds, and the budget
        maintenance job retries the pending adjustment.
        """
        if not is_promotional_credits_offered():
            return
        async with _personal_budget_lock(user_id):
            granted_before = await PromotionalCreditsService._granted_at(user_id)
            if granted_before is not None:
                return
            await PromotionalCreditsService._sync_credits(user_id)
            granted_after = await PromotionalCreditsService._granted_at(user_id)
        if granted_before is None and granted_after is not None:
            await PromotionalCreditsService._send_grant_email(user_id)

    @staticmethod
    async def _granted_at(user_id: str) -> datetime | None:
        async with a_session_maker() as session:
            return await session.scalar(
                select(User.promotional_credits_granted_at).where(
                    User.id == uuid.UUID(user_id)
                )
            )

    @staticmethod
    async def _send_grant_email(user_id: str) -> None:
        try:
            async with a_session_maker() as session:
                row = (
                    await session.execute(
                        select(
                            User.email, User.promotional_credits_spend_at_grant
                        ).where(User.id == uuid.UUID(user_id))
                    )
                ).first()
            if not row or not row[0]:
                return
            email, _spend_at_grant = row
            await asyncio.to_thread(
                EmailService.send_promotional_credits_email,
                email,
                PROMOTIONAL_CREDITS_USD,
            )
        except Exception:
            logger.exception(
                'promotional_credits:grant_email_failed',
                extra={'user_id': user_id},
            )

    @staticmethod
    async def sync_unsettled_users(limit: int = 500) -> int:
        """Retry users whose grant is pending or missing; return how many settled."""
        if not is_promotional_credits_enabled():
            return 0
        pending = select(PromotionalCreditAdjustment.user_id).where(
            PromotionalCreditAdjustment.status == PENDING
        )
        blocked = select(PromotionalCreditAdjustment.user_id).where(
            PromotionalCreditAdjustment.status == NEEDS_REVIEW
        )
        async with a_session_maker() as session:
            user_ids = (
                await session.scalars(
                    select(User.id)
                    .where(
                        or_(
                            User.id.in_(pending),
                            and_(
                                User.accepted_tos.is_not(None),
                                User.promotional_credits_granted_at.is_(None),
                                User.promotional_credits_used < PROMOTIONAL_CREDITS_USD,
                            ),
                        ),
                        User.id.not_in(blocked),
                    )
                    .order_by(User.id)
                    .limit(limit)
                )
            ).all()
        synced = 0
        for user_id in user_ids:
            try:
                granted_before = await PromotionalCreditsService._granted_at(
                    str(user_id)
                )
                async with _personal_budget_lock(str(user_id)):
                    await PromotionalCreditsService._sync_credits(str(user_id))
                granted_after = await PromotionalCreditsService._granted_at(
                    str(user_id)
                )
                if granted_before is None and granted_after is not None:
                    await PromotionalCreditsService._send_grant_email(str(user_id))
                synced += 1
            except CreditSyncError:
                continue
        return synced

    @staticmethod
    async def _sync_credits(user_id: str) -> None:
        """Move the credits to match the accepted terms; call with the budget lock held."""
        try:
            for _ in range(2):
                if not await PromotionalCreditsService._step(user_id):
                    return
        except _NeedsReview as exc:
            raise CreditSyncError(user_id) from exc
        except Exception as exc:
            logger.exception(
                'promotional_credits:credit_sync_failed', extra={'user_id': user_id}
            )
            raise CreditSyncError(user_id) from exc

    @staticmethod
    async def _step(user_id: str) -> bool:
        """Settle an earlier adjustment or make the next one; return True to continue."""
        uid = uuid.UUID(user_id)
        async with a_session_maker() as session:
            user = await session.get(User, uid)
            if user is None:
                return False
            earlier = await session.scalar(
                select(PromotionalCreditAdjustment)
                .where(
                    PromotionalCreditAdjustment.user_id == uid,
                    PromotionalCreditAdjustment.status.in_((PENDING, NEEDS_REVIEW)),
                )
                .order_by(PromotionalCreditAdjustment.id.desc())
                .limit(1)
            )
            if earlier is not None and earlier.status == NEEDS_REVIEW:
                raise _NeedsReview()
            if earlier is None and not _needs_change(user):
                return False
            cap, spend, free_tier = await _personal_cap(user_id)
            if earlier is not None:
                return await PromotionalCreditsService._settle(
                    session, user, earlier, cap
                )
            adjustment = _plan(user, cap, spend, free_tier)
            if adjustment is None:
                return False
            session.add(adjustment)
            target = adjustment.target_cap
            if target is None or _same_cap(adjustment.previous_cap, target):
                _apply(user, adjustment)
                await session.commit()
                return False
            await session.commit()
            adjustment_id = adjustment.id
        await LiteLlmManager.update_team_and_users_budget(user_id, target)
        await PromotionalCreditsService._finish(user_id, adjustment_id)
        return False

    @staticmethod
    async def _settle(
        session: AsyncSession,
        user: User,
        adjustment: PromotionalCreditAdjustment,
        cap: float | None,
    ) -> bool:
        if _same_cap(cap, adjustment.target_cap):
            _apply(user, adjustment)
        elif _same_cap(cap, adjustment.previous_cap):
            adjustment.status = NOT_APPLIED
            adjustment.resolved_at = _now()
        else:
            adjustment.status = NEEDS_REVIEW
            await session.commit()
            logger.error(
                'promotional_credits:adjustment_needs_review',
                extra={
                    'user_id': str(user.id),
                    'adjustment_id': adjustment.id,
                    'cap': cap,
                },
            )
            raise _NeedsReview()
        await session.commit()
        logger.info(
            'promotional_credits:adjustment_settled',
            extra={
                'user_id': str(user.id),
                'adjustment_id': adjustment.id,
                'status': adjustment.status,
            },
        )
        return True

    @staticmethod
    async def _finish(user_id: str, adjustment_id: int) -> None:
        async with a_session_maker() as session:
            adjustment = await session.get(PromotionalCreditAdjustment, adjustment_id)
            user = await session.get(User, uuid.UUID(user_id))
            if adjustment is None or user is None:
                return
            _apply(user, adjustment)
            await session.commit()
        logger.info(
            'promotional_credits:credits_adjusted',
            extra={
                'user_id': user_id,
                'kind': adjustment.kind,
                'previous_cap': adjustment.previous_cap,
                'target_cap': adjustment.target_cap,
            },
        )

    @staticmethod
    async def has_accepted_current_terms(user_id: str) -> bool:
        async with a_session_maker() as session:
            accepted_tos = await session.scalar(
                select(User.accepted_tos).where(User.id == uuid.UUID(user_id))
            )
        return has_accepted_current_tos(accepted_tos)
