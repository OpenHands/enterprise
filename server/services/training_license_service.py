import asyncio
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import func, select

from server.constants import DEPLOYMENT_MODE
from server.logger import logger
from storage.database import a_session_maker
from storage.lite_llm_manager import LiteLlmManager
from storage.training_license_consent import TrainingLicenseConsent
from storage.user import ACCOUNT_TYPE_HUMAN, User

ENABLE_TRAINING_LICENSE_OPT_IN = os.getenv(
    'ENABLE_TRAINING_LICENSE_OPT_IN', 'false'
).lower() in ('true', '1')
TRAINING_LICENSE_CREDITS_USD = float(os.getenv('TRAINING_LICENSE_CREDITS_USD', '100'))
_FREE_TIER_BUDGET = 0.0
_NO_BALANCE_USD = 0.01
_SWEEP_CONCURRENCY = 8


def is_training_license_enabled() -> bool:
    return DEPLOYMENT_MODE == 'cloud' and ENABLE_TRAINING_LICENSE_OPT_IN


def _credits_available(used: float) -> float:
    return max(TRAINING_LICENSE_CREDITS_USD - used, 0.0)


def _close_grant(user: User, spend: float) -> float:
    """Count what was spent of the held credits, clear the grant, return the rest."""
    held = _credits_available(user.training_credits_used)
    used = min(max(spend - (user.training_credits_spend_at_grant or 0.0), 0.0), held)
    user.training_credits_granted_at = None
    user.training_credits_spend_at_grant = None
    user.training_credits_from_free_tier = None
    user.training_credits_used += used
    return held - used


@dataclass
class TrainingLicenseStatus:
    opted_in: bool
    credits_granted: bool
    credit_amount: float


class TrainingLicenseService:
    @staticmethod
    async def get_status(user_id: str) -> TrainingLicenseStatus:
        async with a_session_maker() as session:
            opted_in = await session.scalar(
                select(TrainingLicenseConsent.opted_in)
                .where(TrainingLicenseConsent.user_id == uuid.UUID(user_id))
                .order_by(
                    TrainingLicenseConsent.created_at.desc(),
                    TrainingLicenseConsent.id.desc(),
                )
                .limit(1)
            )
            credits = (
                await session.execute(
                    select(
                        User.training_credits_granted_at, User.training_credits_used
                    ).where(User.id == uuid.UUID(user_id))
                )
            ).first()
        granted_at, used = credits if credits else (None, 0.0)
        return TrainingLicenseStatus(
            opted_in=bool(opted_in),
            credits_granted=granted_at is not None,
            credit_amount=_credits_available(used or 0.0),
        )

    @staticmethod
    async def record_choice(
        user_id: str,
        opted_in: bool,
        source: str,
        recorded_at: datetime | None = None,
    ) -> TrainingLicenseStatus:
        async with a_session_maker() as session:
            consent = TrainingLicenseConsent(
                user_id=uuid.UUID(user_id), opted_in=opted_in, source=source
            )
            consent.created_at = recorded_at or datetime.now(timezone.utc).replace(
                tzinfo=None
            )
            session.add(consent)
            await session.commit()
        logger.info(
            'training_license:choice_recorded',
            extra={'user_id': user_id, 'opted_in': opted_in, 'source': source},
        )
        return await TrainingLicenseService._sync_credits(user_id)

    @staticmethod
    async def _sync_credits(user_id: str) -> TrainingLicenseStatus:
        current = await TrainingLicenseService.get_status(user_id)
        if current.opted_in and not current.credits_granted:
            await TrainingLicenseService.grant_credits(user_id)
        elif not current.opted_in and current.credits_granted:
            await TrainingLicenseService.revoke_credits(user_id)
        else:
            return current
        return await TrainingLicenseService.get_status(user_id)

    @staticmethod
    async def _personal_budget(user_id: str) -> tuple[float | None, float]:
        team_info = await LiteLlmManager.get_user_team_info(user_id, user_id)
        budget = LiteLlmManager.get_budget_from_team_info(team_info, user_id, user_id)
        if budget is None:
            raise RuntimeError('Personal workspace budget is unavailable')
        return budget

    @staticmethod
    async def grant_credits(user_id: str) -> bool:
        """Add the opt-in credits not yet used to the personal workspace budget."""
        async with a_session_maker() as session:
            user = await session.scalar(
                select(User).where(User.id == uuid.UUID(user_id)).with_for_update()
            )
            if user is None or user.training_credits_granted_at is not None:
                return False
            amount = _credits_available(user.training_credits_used)
            if amount <= 0:
                return False
            try:
                max_budget, spend = await TrainingLicenseService._personal_budget(
                    user_id
                )
                was_free_tier = await LiteLlmManager.is_free_tier_team(user_id)
                if max_budget is None and not was_free_tier:
                    await session.rollback()
                    logger.info(
                        'training_license:unlimited_budget_skipped',
                        extra={'user_id': user_id},
                    )
                    return False
                baseline = max(spend, max_budget if max_budget is not None else spend)
                new_max_budget = baseline + amount
                await LiteLlmManager.update_team_and_users_budget(
                    user_id, new_max_budget
                )
            except Exception:
                await session.rollback()
                logger.exception(
                    'training_license:credit_grant_failed', extra={'user_id': user_id}
                )
                return False
            user.training_credits_granted_at = datetime.now(timezone.utc).replace(
                tzinfo=None
            )
            user.training_credits_spend_at_grant = spend
            user.training_credits_from_free_tier = was_free_tier
            await session.commit()
        logger.info(
            'training_license:credits_granted',
            extra={
                'user_id': user_id,
                'amount': amount,
                'previous_max_budget': max_budget,
                'new_max_budget': new_max_budget,
            },
        )
        return True

    @staticmethod
    async def revoke_credits(user_id: str) -> bool:
        """Remove what is left of the opt-in credits, counting them as spent first."""
        async with a_session_maker() as session:
            user = await session.scalar(
                select(User).where(User.id == uuid.UUID(user_id)).with_for_update()
            )
            if user is None or user.training_credits_granted_at is None:
                return False
            try:
                max_budget, spend = await TrainingLicenseService._personal_budget(
                    user_id
                )
                was_free_tier = user.training_credits_from_free_tier
                unused = _close_grant(user, spend)
                new_max_budget = max_budget
                if max_budget is not None:
                    new_max_budget = max(spend, max_budget - unused)
                    if was_free_tier and new_max_budget - spend < _NO_BALANCE_USD:
                        new_max_budget = _FREE_TIER_BUDGET
                    if new_max_budget != max_budget:
                        await LiteLlmManager.update_team_and_users_budget(
                            user_id, new_max_budget
                        )
            except Exception:
                await session.rollback()
                logger.exception(
                    'training_license:credit_revoke_failed', extra={'user_id': user_id}
                )
                return False
            await session.commit()
        logger.info(
            'training_license:credits_revoked',
            extra={
                'user_id': user_id,
                'unused': unused,
                'previous_max_budget': max_budget,
                'new_max_budget': new_max_budget,
            },
        )
        return True

    @staticmethod
    async def return_spent_free_tier_users() -> int:
        """Put free-tier users whose opt-in credits ran out back on the free tier."""
        async with a_session_maker() as session:
            user_ids = (
                await session.scalars(
                    select(User.id).where(
                        User.training_credits_granted_at.is_not(None),
                        User.training_credits_from_free_tier.is_(True),
                    )
                )
            ).all()
        limit = asyncio.Semaphore(_SWEEP_CONCURRENCY)

        async def check(user_id: UUID) -> bool:
            async with limit:
                return await TrainingLicenseService._return_to_free_tier_if_spent(
                    str(user_id)
                )

        return sum(await asyncio.gather(*(check(user_id) for user_id in user_ids)))

    @staticmethod
    async def _return_to_free_tier_if_spent(user_id: str) -> bool:
        async with a_session_maker() as session:
            user = await session.scalar(
                select(User).where(User.id == uuid.UUID(user_id)).with_for_update()
            )
            if (
                user is None
                or user.training_credits_granted_at is None
                or not user.training_credits_from_free_tier
            ):
                return False
            try:
                max_budget, spend = await TrainingLicenseService._personal_budget(
                    user_id
                )
                if max_budget is None or max_budget - spend >= _NO_BALANCE_USD:
                    await session.rollback()
                    return False
                _close_grant(user, spend)
                await LiteLlmManager.update_team_and_users_budget(
                    user_id, _FREE_TIER_BUDGET
                )
            except Exception:
                await session.rollback()
                logger.exception(
                    'training_license:free_tier_return_failed',
                    extra={'user_id': user_id},
                )
                return False
            await session.commit()
        logger.info(
            'training_license:returned_to_free_tier', extra={'user_id': user_id}
        )
        return True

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
            user_id = user_ids[0]
            already_imported = await session.scalar(
                select(TrainingLicenseConsent.id)
                .where(
                    TrainingLicenseConsent.user_id == user_id,
                    TrainingLicenseConsent.source == source,
                )
                .limit(1)
            )
        if already_imported is not None:
            current = await TrainingLicenseService._sync_credits(str(user_id))
            return 'already_recorded', current.credits_granted
        current = await TrainingLicenseService.record_choice(
            str(user_id), True, source, recorded_at=opted_in_at
        )
        return 'recorded', current.credits_granted

    @staticmethod
    async def org_holds_training_credits(org_id: UUID) -> bool:
        async with a_session_maker() as session:
            granted_at = await session.scalar(
                select(User.training_credits_granted_at).where(User.id == org_id)
            )
        return granted_at is not None
