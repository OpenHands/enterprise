import os
import uuid
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.auth.terms_of_service import (
    current_terms_in_force,
    has_accepted_current_tos,
)
from server.constants import DEPLOYMENT_MODE
from server.logger import logger
from storage.budget_lock import lock_team_budget
from storage.database import a_session_maker
from storage.lite_llm_manager import LiteLlmManager
from storage.training_credit_adjustment import TrainingCreditAdjustment
from storage.training_license_consent import TrainingLicenseConsent
from storage.user import ACCOUNT_TYPE_HUMAN, User

ENABLE_TRAINING_LICENSE_OPT_IN = os.getenv(
    'ENABLE_TRAINING_LICENSE_OPT_IN', 'false'
).lower() in ('true', '1')
TRAINING_LICENSE_CREDITS_USD = float(os.getenv('TRAINING_LICENSE_CREDITS_USD', '100'))
_FREE_TIER_BUDGET = 0.0

PENDING = 'pending'
APPLIED = 'applied'
NOT_APPLIED = 'not_applied'
NEEDS_REVIEW = 'needs_review'


def is_training_license_enabled() -> bool:
    return DEPLOYMENT_MODE == 'cloud' and ENABLE_TRAINING_LICENSE_OPT_IN


def is_training_license_offered() -> bool:
    """Whether users can opt in: the program is on and the new terms are in force."""
    return is_training_license_enabled() and current_terms_in_force() is not None


def _credits_available(used: float) -> float:
    return max(TRAINING_LICENSE_CREDITS_USD - used, 0.0)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _same_cap(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) < 0.005


class CreditSyncError(Exception):
    """The choice is recorded but the credits do not match it yet."""


class _NeedsReview(Exception):
    pass


@dataclass
class TrainingLicenseStatus:
    opted_in: bool
    credits_granted: bool
    credit_amount: float


async def _latest_choice(session: AsyncSession, user_id: uuid.UUID) -> bool:
    opted_in = await session.scalar(
        select(TrainingLicenseConsent.opted_in)
        .where(TrainingLicenseConsent.user_id == user_id)
        .order_by(
            TrainingLicenseConsent.created_at.desc(),
            TrainingLicenseConsent.id.desc(),
        )
        .limit(1)
    )
    return bool(opted_in)


async def _personal_cap(user_id: str) -> tuple[float | None, float, bool]:
    """Return the personal cap (0 on the free tier, None if unlimited), spend and free-tier flag."""
    team_info = await LiteLlmManager.get_user_team_info(user_id, user_id)
    budget = LiteLlmManager.get_budget_from_team_info(team_info, user_id, user_id)
    if budget is None:
        raise RuntimeError('Personal workspace budget is unavailable')
    max_budget, spend = budget
    if max_budget is None and await LiteLlmManager.is_free_tier_team(user_id):
        return _FREE_TIER_BUDGET, spend, True
    return max_budget, spend, False


def _needs_change(user: User, opted_in: bool) -> bool:
    granted = user.training_credits_granted_at is not None
    if opted_in:
        return not granted and _credits_available(user.training_credits_used) > 0
    return granted


def _plan(
    user: User, opted_in: bool, cap: float | None, spend: float, free_tier: bool
) -> TrainingCreditAdjustment | None:
    if opted_in:
        if cap is None:
            logger.info(
                'training_license:unlimited_budget_skipped',
                extra={'user_id': str(user.id)},
            )
            return None
        return TrainingCreditAdjustment(
            user_id=user.id,
            kind='grant',
            status=PENDING,
            previous_cap=cap,
            target_cap=max(spend, cap) + _credits_available(user.training_credits_used),
            spend=spend,
            from_free_tier=free_tier,
        )
    held = _credits_available(user.training_credits_used)
    used = min(max(spend - (user.training_credits_spend_at_grant or 0.0), 0.0), held)
    unused = held - used
    target = cap
    if cap is not None and not free_tier:
        target = max(spend, cap - unused)
        if (
            user.training_credits_from_free_tier
            and unused >= 0.01
            and target - spend < 0.01
        ):
            target = _FREE_TIER_BUDGET
    return TrainingCreditAdjustment(
        user_id=user.id,
        kind='revoke',
        status=PENDING,
        previous_cap=cap,
        target_cap=target,
        spend=spend,
        credits_used=used,
    )


def _apply(user: User, adjustment: TrainingCreditAdjustment) -> None:
    if adjustment.kind == 'grant':
        user.training_credits_granted_at = _now()
        user.training_credits_spend_at_grant = adjustment.spend
        user.training_credits_from_free_tier = adjustment.from_free_tier
    else:
        user.training_credits_granted_at = None
        user.training_credits_spend_at_grant = None
        user.training_credits_from_free_tier = None
        user.training_credits_used += adjustment.credits_used or 0.0
    adjustment.status = APPLIED
    adjustment.resolved_at = _now()


@asynccontextmanager
async def _personal_budget_lock(user_id: str):
    # Mutual exclusion only: work inside commits on its own, and a pending
    # adjustment left by a crash is settled on the next sync.
    async with a_session_maker() as lock_session:
        await lock_team_budget(lock_session, user_id)
        yield
        await lock_session.commit()


class TrainingLicenseService:
    @staticmethod
    async def get_status(user_id: str) -> TrainingLicenseStatus:
        latest_choice = (
            select(TrainingLicenseConsent.opted_in)
            .where(TrainingLicenseConsent.user_id == User.id)
            .order_by(
                TrainingLicenseConsent.created_at.desc(),
                TrainingLicenseConsent.id.desc(),
            )
            .limit(1)
            .scalar_subquery()
        )
        async with a_session_maker() as session:
            row = (
                await session.execute(
                    select(
                        latest_choice,
                        User.training_credits_granted_at,
                        User.training_credits_used,
                    ).where(User.id == uuid.UUID(user_id))
                )
            ).first()
        opted_in, granted_at, used = row if row else (None, None, 0.0)
        return TrainingLicenseStatus(
            opted_in=bool(opted_in),
            credits_granted=granted_at is not None,
            credit_amount=_credits_available(used or 0.0),
        )

    @staticmethod
    async def has_accepted_current_terms(user_id: str) -> bool:
        async with a_session_maker() as session:
            accepted_tos = await session.scalar(
                select(User.accepted_tos).where(User.id == uuid.UUID(user_id))
            )
        return has_accepted_current_tos(accepted_tos)

    @staticmethod
    async def record_choice(
        user_id: str,
        opted_in: bool,
        source: str,
        recorded_at: datetime | None = None,
    ) -> TrainingLicenseStatus:
        """Record a choice and move the credits to match; raise CreditSyncError if they could not be."""
        async with _personal_budget_lock(user_id):
            async with a_session_maker() as session:
                consent = TrainingLicenseConsent(
                    user_id=uuid.UUID(user_id), opted_in=opted_in, source=source
                )
                consent.created_at = recorded_at or _now()
                session.add(consent)
                await session.commit()
            logger.info(
                'training_license:choice_recorded',
                extra={'user_id': user_id, 'opted_in': opted_in, 'source': source},
            )
            await TrainingLicenseService._sync_credits(user_id)
        return await TrainingLicenseService.get_status(user_id)

    @staticmethod
    async def _sync_credits(user_id: str) -> None:
        """Move the credits to match the latest choice; call with the budget lock held."""
        try:
            for _ in range(2):
                if not await TrainingLicenseService._step(user_id):
                    return
        except _NeedsReview as exc:
            raise CreditSyncError(user_id) from exc
        except Exception as exc:
            logger.exception(
                'training_license:credit_sync_failed', extra={'user_id': user_id}
            )
            raise CreditSyncError(user_id) from exc

    @staticmethod
    async def sync_unsettled_users(limit: int = 500) -> int:
        """Retry users whose credits do not match their latest choice; return how many now do."""
        if not is_training_license_enabled():
            return 0
        latest = (
            select(TrainingLicenseConsent.user_id, TrainingLicenseConsent.opted_in)
            .distinct(TrainingLicenseConsent.user_id)
            .order_by(
                TrainingLicenseConsent.user_id,
                TrainingLicenseConsent.created_at.desc(),
                TrainingLicenseConsent.id.desc(),
            )
            .subquery()
        )
        pending = select(TrainingCreditAdjustment.user_id).where(
            TrainingCreditAdjustment.status == PENDING
        )
        blocked = select(TrainingCreditAdjustment.user_id).where(
            TrainingCreditAdjustment.status == NEEDS_REVIEW
        )
        async with a_session_maker() as session:
            user_ids = (
                await session.scalars(
                    select(User.id)
                    .join(latest, latest.c.user_id == User.id)
                    .where(
                        or_(
                            User.id.in_(pending),
                            and_(
                                latest.c.opted_in.is_(True),
                                User.training_credits_granted_at.is_(None),
                                User.training_credits_used
                                < TRAINING_LICENSE_CREDITS_USD,
                            ),
                            and_(
                                latest.c.opted_in.is_(False),
                                User.training_credits_granted_at.is_not(None),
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
                async with _personal_budget_lock(str(user_id)):
                    await TrainingLicenseService._sync_credits(str(user_id))
                synced += 1
            except CreditSyncError:
                continue
        return synced

    @staticmethod
    async def _step(user_id: str) -> bool:
        """Settle an earlier adjustment or make the next one; return True to continue."""
        uid = uuid.UUID(user_id)
        async with a_session_maker() as session:
            user = await session.get(User, uid)
            if user is None:
                return False
            earlier = await session.scalar(
                select(TrainingCreditAdjustment)
                .where(
                    TrainingCreditAdjustment.user_id == uid,
                    TrainingCreditAdjustment.status.in_((PENDING, NEEDS_REVIEW)),
                )
                .order_by(TrainingCreditAdjustment.id.desc())
                .limit(1)
            )
            if earlier is not None and earlier.status == NEEDS_REVIEW:
                raise _NeedsReview()
            opted_in = await _latest_choice(session, uid)
            if earlier is None and not _needs_change(user, opted_in):
                return False
            cap, spend, free_tier = await _personal_cap(user_id)
            if earlier is not None:
                return await TrainingLicenseService._settle(session, user, earlier, cap)
            adjustment = _plan(user, opted_in, cap, spend, free_tier)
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
        await TrainingLicenseService._finish(user_id, adjustment_id)
        return False

    @staticmethod
    async def _settle(
        session: AsyncSession,
        user: User,
        adjustment: TrainingCreditAdjustment,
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
                'training_license:adjustment_needs_review',
                extra={
                    'user_id': str(user.id),
                    'adjustment_id': adjustment.id,
                    'cap': cap,
                },
            )
            raise _NeedsReview()
        await session.commit()
        logger.info(
            'training_license:adjustment_settled',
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
            adjustment = await session.get(TrainingCreditAdjustment, adjustment_id)
            user = await session.get(User, uuid.UUID(user_id))
            if adjustment is None or user is None:
                return
            _apply(user, adjustment)
            await session.commit()
        logger.info(
            'training_license:credits_adjusted',
            extra={
                'user_id': user_id,
                'kind': adjustment.kind,
                'previous_cap': adjustment.previous_cap,
                'target_cap': adjustment.target_cap,
            },
        )

    @staticmethod
    async def import_opt_in(
        email: str, source: str, opted_in_at: datetime | None = None
    ) -> tuple[str, bool]:
        """Record an opt-in collected outside the app; returns (status, credits_granted)."""
        async with a_session_maker() as session:
            user_ids = (
                await session.scalars(
                    select(User.id).where(
                        func.lower(User.email) == email.strip().lower(),
                        User.account_type == ACCOUNT_TYPE_HUMAN,
                    )
                )
            ).all()
        if len(user_ids) != 1:
            return ('no_account' if not user_ids else 'ambiguous'), False
        user_id = str(user_ids[0])
        with suppress(CreditSyncError):
            async with _personal_budget_lock(user_id):
                async with a_session_maker() as session:
                    already_imported = await session.scalar(
                        select(TrainingLicenseConsent.id)
                        .where(
                            TrainingLicenseConsent.user_id == user_ids[0],
                            TrainingLicenseConsent.source == source,
                        )
                        .limit(1)
                    )
                    if already_imported is None:
                        consent = TrainingLicenseConsent(
                            user_id=user_ids[0], opted_in=True, source=source
                        )
                        consent.created_at = opted_in_at or _now()
                        session.add(consent)
                        await session.commit()
                await TrainingLicenseService._sync_credits(user_id)
        current = await TrainingLicenseService.get_status(user_id)
        status = 'recorded' if already_imported is None else 'already_recorded'
        return status, current.credits_granted
