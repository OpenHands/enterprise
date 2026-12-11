import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from sqlalchemy import select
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
from storage.promotional_campaign import PromotionalCampaign
from storage.promotional_credit_grant import (
    APPLIED,
    NEEDS_REVIEW,
    NOT_APPLIED,
    PENDING,
    PromotionalCreditGrant,
)
from storage.user import User

ENABLE_PROMOTIONAL_CREDITS = os.getenv(
    'ENABLE_PROMOTIONAL_CREDITS', 'true'
).lower() in ('true', '1')
PROMOTIONAL_CREDITS_USD = float(os.getenv('PROMOTIONAL_CREDITS_USD', '100'))
DEFAULT_CAMPAIGN_NAME = os.getenv('PROMOTIONAL_CAMPAIGN_NAME', 'cloud_terms_100')
_FREE_TIER_BUDGET = 0.0


def is_promotional_credits_enabled() -> bool:
    return DEPLOYMENT_MODE == 'cloud' and ENABLE_PROMOTIONAL_CREDITS


def is_promotional_credits_offered() -> bool:
    """Whether acceptance grants credits: the program is on and terms are in force."""
    return is_promotional_credits_enabled() and current_terms_in_force() is not None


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


@asynccontextmanager
async def _personal_budget_lock(user_id: str):
    async with a_session_maker() as lock_session:
        await lock_team_budget(lock_session, user_id)
        yield
        await lock_session.commit()


async def _ensure_default_campaign(session: AsyncSession) -> PromotionalCampaign | None:
    """Get or create the default campaign row; None if the program is off."""
    if not is_promotional_credits_enabled():
        return None
    campaign = await session.scalar(
        select(PromotionalCampaign).where(
            PromotionalCampaign.name == DEFAULT_CAMPAIGN_NAME
        )
    )
    if campaign is not None:
        return campaign
    campaign = PromotionalCampaign(
        name=DEFAULT_CAMPAIGN_NAME,
        amount_usd=PROMOTIONAL_CREDITS_USD,
        active=True,
    )
    session.add(campaign)
    await session.flush()
    return campaign


async def _user_email(session: AsyncSession, user_id: uuid.UUID) -> str | None:
    return await session.scalar(select(User.email).where(User.id == user_id))


async def _grant_amount(grant_id: int) -> float:
    """The amount to grant for a campaign, from the campaign row.

    Falls back to the env default if the campaign is missing (shouldn't
    happen, but keeps a grant settleable if a campaign row is deleted
    out from under a grant).
    """
    async with a_session_maker() as session:
        amount = await session.scalar(
            select(PromotionalCampaign.amount_usd)
            .join(
                PromotionalCreditGrant,
                PromotionalCreditGrant.campaign_id == PromotionalCampaign.id,
            )
            .where(PromotionalCreditGrant.id == grant_id)
        )
    return amount if amount is not None else PROMOTIONAL_CREDITS_USD


class PromotionalCreditsService:
    @staticmethod
    async def grant_credits_for_acceptance(user_id: str) -> None:
        """Apply pending grants after a cloud user accepts the terms.

        Idempotent: grants already applied are left alone. A LiteLLM failure
        raises CreditSyncError; the caller is expected to suppress it so terms
        acceptance still succeeds, and the budget maintenance job retries.
        Also serves as the lazy backfill path: a user who accepted terms
        before this code shipped has no grant row yet, so we create one
        (eligible by default) and apply it here.
        """
        await PromotionalCreditsService._process_pending_grants(user_id)

    @staticmethod
    async def process_pending_grants(user_id: str) -> None:
        """Apply any eligible-but-ungranted campaigns for a user on login.

        Wraps ``_process_pending_grants`` so callers that are not terms
        acceptance (e.g. the login path) don't need to import the internal
        helper. Failures are suppressed: a mail/LiteLLM outage must never
        block login.
        """
        try:
            await PromotionalCreditsService._process_pending_grants(user_id)
        except CreditSyncError:
            logger.exception(
                'promotional_credits:login_grant_failed',
                extra={'user_id': user_id},
            )

    @staticmethod
    async def _process_pending_grants(user_id: str) -> None:
        if not is_promotional_credits_offered():
            return
        uid = uuid.UUID(user_id)
        async with a_session_maker() as session:
            email = await _user_email(session, uid)
            if not email:
                return
            campaign = await _ensure_default_campaign(session)
            if campaign is None:
                return
            # Lazy backfill: a user who accepted terms before this code
            # shipped has no default-campaign grant yet, so create one.
            default_grant = await session.scalar(
                select(PromotionalCreditGrant).where(
                    PromotionalCreditGrant.campaign_id == campaign.id,
                    PromotionalCreditGrant.email == email,
                )
            )
            if default_grant is None:
                session.add(
                    PromotionalCreditGrant(
                        campaign_id=campaign.id,
                        email=email,
                        eligible=True,
                        status=PENDING,
                    )
                )
                await session.flush()
            # All eligible, ungranted campaigns for this email (default +
            # any pre-seeded ones, e.g. the $17 test campaign).
            grant_ids = (
                await session.scalars(
                    select(PromotionalCreditGrant.id)
                    .where(
                        PromotionalCreditGrant.email == email,
                        PromotionalCreditGrant.eligible.is_(True),
                        PromotionalCreditGrant.granted_at.is_(None),
                        PromotionalCreditGrant.status != NEEDS_REVIEW,
                    )
                    .order_by(PromotionalCreditGrant.id)
                )
            ).all()
            await session.commit()

        for grant_id in grant_ids:
            amount = await _grant_amount(grant_id)
            async with a_session_maker() as session:
                granted_before = await session.scalar(
                    select(PromotionalCreditGrant.granted_at).where(
                        PromotionalCreditGrant.id == grant_id
                    )
                )
            if granted_before is not None:
                continue
            async with _personal_budget_lock(user_id):
                await PromotionalCreditsService._sync_grant(user_id, grant_id, amount)
            async with a_session_maker() as session:
                granted_after = await session.scalar(
                    select(PromotionalCreditGrant.granted_at).where(
                        PromotionalCreditGrant.id == grant_id
                    )
                )
            if granted_after is not None:
                await PromotionalCreditsService._send_grant_email(
                    user_id, email, amount
                )

    @staticmethod
    async def _send_grant_email(user_id: str, email: str, amount_usd: float) -> None:
        try:
            await asyncio.to_thread(
                EmailService.send_promotional_credits_email,
                email,
                amount_usd,
            )
        except Exception:
            logger.exception(
                'promotional_credits:grant_email_failed',
                extra={'user_id': user_id},
            )

    @staticmethod
    async def sync_unsettled_users(limit: int = 500) -> int:
        """Retry grants stuck in pending/needs_review; return how many settled."""
        if not is_promotional_credits_enabled():
            return 0
        async with a_session_maker() as session:
            grant_ids = (
                await session.scalars(
                    select(PromotionalCreditGrant.id)
                    .where(
                        PromotionalCreditGrant.status.in_((PENDING, NEEDS_REVIEW)),
                        PromotionalCreditGrant.eligible.is_(True),
                        PromotionalCreditGrant.granted_at.is_(None),
                    )
                    .order_by(PromotionalCreditGrant.id)
                    .limit(limit)
                )
            ).all()
        synced = 0
        for grant_id in grant_ids:
            try:
                async with a_session_maker() as session:
                    grant = await session.get(PromotionalCreditGrant, grant_id)
                    if grant is None or grant.user_id is None:
                        continue
                    user_id = str(grant.user_id)
                async with a_session_maker() as session:
                    granted_before = await session.scalar(
                        select(PromotionalCreditGrant.granted_at).where(
                            PromotionalCreditGrant.id == grant_id
                        )
                    )
                amount = await _grant_amount(grant_id)
                async with _personal_budget_lock(user_id):
                    await PromotionalCreditsService._sync_grant(
                        user_id, grant_id, amount
                    )
                async with a_session_maker() as session:
                    granted_after = await session.scalar(
                        select(PromotionalCreditGrant.granted_at).where(
                            PromotionalCreditGrant.id == grant_id
                        )
                    )
                if granted_before is None and granted_after is not None:
                    email = grant.email
                    await PromotionalCreditsService._send_grant_email(
                        user_id, email, amount
                    )
                synced += 1
            except CreditSyncError:
                continue
        return synced

    @staticmethod
    async def _sync_grant(user_id: str, grant_id: int, amount_usd: float) -> None:
        """Move the credits to match an accepted grant; call with the lock held."""
        try:
            for _ in range(2):
                if not await PromotionalCreditsService._step(
                    user_id, grant_id, amount_usd
                ):
                    return
        except _NeedsReview as exc:
            raise CreditSyncError(user_id) from exc
        except Exception as exc:
            logger.exception(
                'promotional_credits:credit_sync_failed', extra={'user_id': user_id}
            )
            raise CreditSyncError(user_id) from exc

    @staticmethod
    async def _step(user_id: str, grant_id: int, amount_usd: float) -> bool:
        """Settle an earlier grant or make the next one; return True to continue."""
        uid = uuid.UUID(user_id)
        async with a_session_maker() as session:
            grant = await session.get(PromotionalCreditGrant, grant_id)
            if grant is None:
                return False
            if not grant.eligible or grant.status == NEEDS_REVIEW:
                raise _NeedsReview()
            if grant.granted_at is not None:
                return False
            cap, spend, free_tier = await _personal_cap(user_id)
            if grant.status == PENDING and grant.target_cap is not None:
                return await PromotionalCreditsService._settle(session, grant, cap, uid)
            if cap is None:
                logger.info(
                    'promotional_credits:unlimited_budget_skipped',
                    extra={'user_id': user_id},
                )
                return False
            grant.previous_cap = cap
            grant.target_cap = max(spend, cap) + amount_usd
            grant.spend_at_grant = spend
            grant.from_free_tier = free_tier
            grant.user_id = uid
            target = grant.target_cap
            if _same_cap(grant.previous_cap, target):
                PromotionalCreditsService._apply(grant, uid)
                await session.commit()
                return False
            await session.commit()
        await LiteLlmManager.update_team_and_users_budget(user_id, target)
        await PromotionalCreditsService._finish(user_id, grant_id)
        return False

    @staticmethod
    async def _settle(
        session: AsyncSession,
        grant: PromotionalCreditGrant,
        cap: float | None,
        user_id: uuid.UUID,
    ) -> bool:
        if _same_cap(cap, grant.target_cap):
            PromotionalCreditsService._apply(grant, user_id)
        elif _same_cap(cap, grant.previous_cap):
            grant.status = NOT_APPLIED
        else:
            grant.status = NEEDS_REVIEW
            await session.commit()
            logger.error(
                'promotional_credits:grant_needs_review',
                extra={'grant_id': grant.id, 'cap': cap},
            )
            raise _NeedsReview()
        await session.commit()
        logger.info(
            'promotional_credits:grant_settled',
            extra={'grant_id': grant.id, 'status': grant.status},
        )
        return True

    @staticmethod
    def _apply(grant: PromotionalCreditGrant, user_id: uuid.UUID) -> None:
        grant.status = APPLIED
        grant.granted_at = _now()
        grant.user_id = user_id

    @staticmethod
    async def _finish(user_id: str, grant_id: int) -> None:
        uid = uuid.UUID(user_id)
        async with a_session_maker() as session:
            grant = await session.get(PromotionalCreditGrant, grant_id)
            if grant is None:
                return
            PromotionalCreditsService._apply(grant, uid)
            await session.commit()
        logger.info(
            'promotional_credits:credits_adjusted',
            extra={
                'user_id': user_id,
                'grant_id': grant_id,
                'previous_cap': grant.previous_cap,
                'target_cap': grant.target_cap,
            },
        )

    @staticmethod
    async def has_accepted_current_terms(user_id: str) -> bool:
        async with a_session_maker() as session:
            accepted_tos = await session.scalar(
                select(User.accepted_tos).where(User.id == uuid.UUID(user_id))
            )
        return has_accepted_current_tos(accepted_tos)
