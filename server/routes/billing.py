# billing.py - Handles all billing-related operations including credit management and Stripe integration
import typing
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from uuid import UUID

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select

from integrations import stripe_service
from openhands.analytics import get_analytics_service
from openhands.app_server.user_auth import get_user_id, reject_service_account
from server.auth.org_context import EFFECTIVE_ORG_ID
from server.constants import STRIPE_API_KEY
from server.logger import logger
from server.services.feature_flag_service import feature_flag_service
from server.utils.url_utils import get_web_url
from storage.billing_session import BillingSession
from storage.database import a_session_maker
from storage.lite_llm_manager import LiteLlmManager
from storage.org import Org
from storage.subscription_access import SubscriptionAccess
from storage.user_store import UserStore

stripe.api_key = STRIPE_API_KEY
billing_router = APIRouter(prefix='/api/billing', tags=['Billing'])


async def validate_billing_enabled() -> None:
    """Validate that the ENABLE_BILLING feature flag is enabled.

    Resolution goes through the feature flag service's default-flag pattern:
    DB row first, the registered env-var default as fallback, and the same
    fallback if evaluation errors.
    """
    if not await feature_flag_service.resolve('ENABLE_BILLING'):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                'Billing is disabled in this environment. '
                'Enable the ENABLE_BILLING feature flag (or the '
                'ENABLE_BILLING environment variable) to enable billing.'
            ),
        )


class BillingSessionType(Enum):
    DIRECT_PAYMENT = 'DIRECT_PAYMENT'
    MONTHLY_SUBSCRIPTION = 'MONTHLY_SUBSCRIPTION'


class GetCreditsResponse(BaseModel):
    credits: Decimal | None = None


class SubscriptionAccessResponse(BaseModel):
    start_at: datetime
    end_at: datetime
    created_at: datetime
    cancelled_at: datetime | None = None
    stripe_subscription_id: str | None = None


class CreateCheckoutSessionRequest(BaseModel):
    amount: int


class CreateBillingSessionResponse(BaseModel):
    redirect_url: str


class GetSessionStatusResponse(BaseModel):
    status: str
    customer_email: str


class LiteLlmUserInfo(typing.TypedDict, total=False):
    max_budget: float | None
    spend: float | None


def calculate_credits(user_info: LiteLlmUserInfo) -> float | None:
    max_budget = user_info.get('max_budget')
    if max_budget is None:
        return None
    spend = user_info.get('spend') or 0.0
    return max(max_budget - spend, 0.0)


# Endpoint to retrieve the current organization's credit balance
@billing_router.get('/credits')
async def get_credits(
    user_id: str = Depends(get_user_id),
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
) -> GetCreditsResponse:
    if not stripe_service.STRIPE_API_KEY:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Billing is not configured',
        )
    user_team_info = await LiteLlmManager.get_user_team_info(
        user_id, str(effective_org_id)
    )
    budget_info = LiteLlmManager.get_budget_from_team_info(
        user_team_info, user_id, str(effective_org_id)
    )
    if budget_info is None:
        return GetCreditsResponse(credits=Decimal('0.00'))
    max_budget, spend = budget_info
    credits = calculate_credits({'max_budget': max_budget, 'spend': spend})
    if credits is None:
        return GetCreditsResponse(credits=Decimal('0.00'))
    return GetCreditsResponse(credits=Decimal('{:.2f}'.format(credits)))


class PromoDebugResponse(BaseModel):
    user_id: str
    email: str | None
    effective_org_id: str
    deployment_mode: str
    promo_enabled: bool
    promo_offered: bool
    tos_effective_at: str | None
    tos_in_force: bool
    campaigns: list[dict]
    grants: list[dict]
    litellm_enabled: bool
    personal_cap: dict | None
    personal_team_info: dict | None


@billing_router.get('/promo-debug')
async def get_promo_debug(
    user_id: str = Depends(get_user_id),
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
) -> PromoDebugResponse:
    """Diagnostic for the promotional credits program (preview only).

    Returns the full state needed to debug why a grant did or didn't apply:
    env flags, campaign/grant rows for this user's email, and the LiteLLM
    personal-workspace cap. No secrets are returned.
    """
    import uuid as _uuid

    from server.auth.terms_of_service import TOS_EFFECTIVE_AT, current_terms_in_force
    from server.constants import DEPLOYMENT_MODE
    from server.services.promotional_credits_service import (
        ENABLE_PROMOTIONAL_CREDITS,
        _personal_cap,
        is_promotional_credits_enabled,
        is_promotional_credits_offered,
    )
    from storage.promotional_campaign import PromotionalCampaign
    from storage.promotional_credit_grant import PromotionalCreditGrant
    from storage.user import User

    uid = _uuid.UUID(user_id)
    async with a_session_maker() as session:
        email = await session.scalar(select(User.email).where(User.id == uid))
        campaigns = [
            {
                'id': c.id,
                'name': c.name,
                'amount_usd': c.amount_usd,
                'active': c.active,
            }
            for c in await session.scalars(select(PromotionalCampaign))
        ]
        grants: list[dict] = []
        if email:
            for g in await session.scalars(
                select(PromotionalCreditGrant).where(
                    PromotionalCreditGrant.email == email
                )
            ):
                grants.append(
                    {
                        'id': g.id,
                        'campaign_id': g.campaign_id,
                        'eligible': g.eligible,
                        'status': g.status,
                        'granted_at': g.granted_at.isoformat()
                        if g.granted_at
                        else None,
                        'target_cap': g.target_cap,
                        'previous_cap': g.previous_cap,
                        'user_id': str(g.user_id) if g.user_id else None,
                    }
                )

    litellm_enabled = True
    personal_cap: dict | None = None
    personal_team_info: dict | None = None
    try:
        from storage.lite_llm_manager import is_litellm_enabled

        litellm_enabled = await is_litellm_enabled()
        from storage.lite_llm_manager import LiteLlmManager

        personal_team_info_raw = await LiteLlmManager.get_user_team_info(
            user_id, user_id
        )
        personal_team_info = (
            None
            if personal_team_info_raw is None
            else {
                k: v
                for k, v in personal_team_info_raw.items()
                if k in ('spend', 'litellm_budget_table', 'max_budget_in_team')
            }
        )
        cap, spend, free_tier = await _personal_cap(user_id)
        personal_cap = {
            'cap': cap,
            'spend': spend,
            'free_tier': free_tier,
        }
    except Exception as exc:
        personal_cap = {'error': f'{type(exc).__name__}: {exc}'}

    tos_in_force = current_terms_in_force() is not None
    return PromoDebugResponse(
        user_id=user_id,
        email=email,
        effective_org_id=str(effective_org_id),
        deployment_mode=DEPLOYMENT_MODE,
        promo_enabled=is_promotional_credits_enabled(),
        promo_offered=is_promotional_credits_offered(),
        tos_effective_at=TOS_EFFECTIVE_AT.isoformat()
        if TOS_EFFECTIVE_AT
        else None,
        tos_in_force=tos_in_force,
        campaigns=campaigns,
        grants=grants,
        litellm_enabled=litellm_enabled,
        personal_cap=personal_cap,
        personal_team_info=personal_team_info,
    )


# Endpoint to retrieve user's current subscription access
@billing_router.get('/subscription-access')
async def get_subscription_access(
    user_id: str = Depends(get_user_id),
) -> SubscriptionAccessResponse | None:
    """Get details of the currently valid subscription for the user."""
    async with a_session_maker() as session:
        now = datetime.now(UTC)
        result = await session.execute(
            select(SubscriptionAccess).where(
                SubscriptionAccess.status == 'ACTIVE',
                SubscriptionAccess.user_id == user_id,
                SubscriptionAccess.start_at <= now,
                SubscriptionAccess.end_at >= now,
            )
        )
        subscription_access = result.scalar_one_or_none()
        if not subscription_access:
            return None
        return SubscriptionAccessResponse(
            start_at=subscription_access.start_at,
            end_at=subscription_access.end_at,
            created_at=subscription_access.created_at,
            cancelled_at=subscription_access.cancelled_at,
            stripe_subscription_id=subscription_access.stripe_subscription_id,
        )


# Endpoint to check if a user has entered a payment method into stripe
@billing_router.post('/has-payment-method')
async def has_payment_method(
    user_id: str = Depends(get_user_id),
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
) -> bool:
    if not user_id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED)
    return await stripe_service.has_payment_method_by_user_id(
        user_id, org_id=effective_org_id
    )


# Endpoint to create a new setup intent in stripe
@billing_router.post(
    '/create-customer-setup-session',
    dependencies=[Depends(reject_service_account)],
)
async def create_customer_setup_session(
    request: Request,
    user_id: str = Depends(get_user_id),
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
) -> CreateBillingSessionResponse:
    await validate_billing_enabled()
    customer_info = await stripe_service.find_or_create_customer_by_user_id(
        user_id, org_id=effective_org_id
    )
    if not customer_info:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Could not find or create customer for user',
        )
    base_url = get_web_url(request)
    checkout_session = await stripe.checkout.Session.create_async(
        customer=customer_info['customer_id'],
        mode='setup',
        allowed_payment_method_types=['card'],
        success_url=f'{base_url}?setup=success',
        cancel_url=f'{base_url}',
    )
    return CreateBillingSessionResponse(redirect_url=checkout_session.url)  # type: ignore[arg-type]


# Endpoint to create a new Stripe checkout session for credit purchase
@billing_router.post(
    '/create-checkout-session', dependencies=[Depends(reject_service_account)]
)
async def create_checkout_session(
    body: CreateCheckoutSessionRequest,
    request: Request,
    user_id: str = Depends(get_user_id),
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
) -> CreateBillingSessionResponse:
    await validate_billing_enabled()
    base_url = get_web_url(request)
    customer_info = await stripe_service.find_or_create_customer_by_user_id(
        user_id, org_id=effective_org_id
    )
    if not customer_info:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Could not find or create customer for user',
        )
    checkout_session = await stripe.checkout.Session.create_async(
        customer=customer_info['customer_id'],
        line_items=[
            {
                'price_data': {
                    'unit_amount': body.amount * 100,
                    'currency': 'usd',
                    'product_data': {
                        'name': 'OpenHands Credits',
                        'tax_code': 'txcd_10000000',
                    },
                    'tax_behavior': 'exclusive',
                },
                'quantity': 1,
            },
        ],
        mode='payment',
        allowed_payment_method_types=['card'],
        saved_payment_method_options={
            'payment_method_save': 'enabled',
        },
        success_url=f'{base_url}/api/billing/success?session_id={{CHECKOUT_SESSION_ID}}',
        cancel_url=f'{base_url}/api/billing/cancel?session_id={{CHECKOUT_SESSION_ID}}',
    )
    logger.info(
        'created_stripe_checkout_session',
        extra={
            'stripe_customer_id': customer_info['customer_id'],
            'user_id': user_id,
            'org_id': customer_info['org_id'],
            'amount': body.amount,
            'checkout_session_id': checkout_session.id,
        },
    )
    async with a_session_maker() as session:
        billing_session = BillingSession(
            id=checkout_session.id,
            user_id=user_id,
            org_id=customer_info['org_id'],
            price=body.amount,
            price_code='NA',
        )
        session.add(billing_session)
        await session.commit()

    return CreateBillingSessionResponse(redirect_url=checkout_session.url)  # type: ignore[arg-type]


@billing_router.get('/success')
async def success_callback(session_id: str, request: Request):
    # We can't use the auth cookie because of SameSite=strict
    async with a_session_maker() as session:
        result = await session.execute(
            select(BillingSession).where(
                BillingSession.id == session_id,
                BillingSession.status == 'in_progress',
            )
        )
        billing_session = result.scalar_one_or_none()

        if billing_session is None:
            # Hopefully this never happens - we get a redirect from stripe where the session does not exist
            logger.error(
                'session_id_not_found', extra={'checkout_session_id': session_id}
            )
            raise HTTPException(status.HTTP_400_BAD_REQUEST)

        stripe_session = stripe.checkout.Session.retrieve(session_id)
        if (
            stripe_session.status != 'complete'
            or stripe_session.payment_status != 'paid'
        ):
            # A completed Checkout session does not guarantee payment was received.
            logger.error(
                'payment_not_complete',
                extra={
                    'checkout_session_id': session_id,
                    'stripe_customer_id': stripe_session.customer,
                },
            )
            raise HTTPException(status.HTTP_400_BAD_REQUEST)

        user = await UserStore.get_user_by_id(billing_session.user_id)
        if user is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail='User not found')
        user_team_info = await LiteLlmManager.get_user_team_info(
            billing_session.user_id, str(user.current_org_id)
        )
        amount_subtotal = stripe_session.amount_subtotal or 0
        add_credits = amount_subtotal / 100
        budget_info = LiteLlmManager.get_budget_from_team_info(
            user_team_info, billing_session.user_id, str(user.current_org_id)
        )
        if budget_info is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail='Credit balance is temporarily unavailable',
            )
        max_budget, spend = budget_info

        result = await session.execute(select(Org).where(Org.id == user.current_org_id))
        org = result.scalar_one_or_none()
        budget_baseline = max(spend, max_budget if max_budget is not None else spend)
        new_max_budget = budget_baseline + add_credits

        await LiteLlmManager.update_team_and_users_budget(
            str(user.current_org_id), new_max_budget
        )

        if org:
            org.byor_export_enabled = True

        billing_session.status = 'completed'
        billing_session.price = add_credits
        billing_session.updated_at = datetime.now(UTC)
        await session.merge(billing_session)
        logger.info(
            'stripe_checkout_success',
            extra={
                'amount_subtotal': stripe_session.amount_subtotal,
                'user_id': billing_session.user_id,
                'org_id': str(user.current_org_id),
                'checkout_session_id': billing_session.id,
                'stripe_customer_id': stripe_session.customer,
            },
        )
        await session.commit()

        # Analytics: credit purchased event (fires after commit so event only fires on success)
        try:
            analytics = get_analytics_service()
            if analytics and user:
                from openhands.analytics.analytics_context import AnalyticsContext

                ctx = AnalyticsContext(
                    user_id=billing_session.user_id,
                    consented=user.user_consents_to_analytics is True,
                    org_id=str(user.current_org_id) if user.current_org_id else None,
                    user=user,
                )
                analytics.track_credit_purchased(
                    ctx=ctx,
                    amount_usd=add_credits,
                    credit_balance_before=max_budget,
                    credit_balance_after=new_max_budget,
                )
        except Exception:
            logger.exception('analytics:credit_purchased:failed', stack_info=True)

    return RedirectResponse(
        f'{get_web_url(request)}/settings/billing?checkout=success', status_code=302
    )


@billing_router.get('/cancel')
async def cancel_callback(session_id: str, request: Request):
    async with a_session_maker() as session:
        result = await session.execute(
            select(BillingSession).where(
                BillingSession.id == session_id,
                BillingSession.status == 'in_progress',
            )
        )
        billing_session = result.scalar_one_or_none()
        if billing_session:
            logger.info(
                'stripe_checkout_cancel',
                extra={
                    'user_id': billing_session.user_id,
                    'checkout_session_id': billing_session.id,
                },
            )
            billing_session.status = 'cancelled'
            billing_session.updated_at = datetime.now(UTC)
            await session.merge(billing_session)
            await session.commit()

    return RedirectResponse(
        f'{get_web_url(request)}/settings/billing?checkout=cancel', status_code=302
    )
