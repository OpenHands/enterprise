import asyncio
import contextlib
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from server.auth import terms_of_service
from server.services import promotional_credits_service
from server.services.promotional_credits_service import (
    CreditSyncError,
    PromotionalCreditsService,
    is_promotional_credits_enabled,
    is_promotional_credits_offered,
)
from storage.promotional_campaign import PromotionalCampaign
from storage.promotional_credit_grant import (
    APPLIED,
    NEEDS_REVIEW,
    PENDING,
    PromotionalCreditGrant,
)

LAUNCH = datetime(2026, 12, 15, 14, 0)


class FakeBudget:
    def __init__(self, max_budget: float | None = None, spend: float = 0.0):
        self.max_budget = max_budget
        self.spend = spend
        self.unlimited = False
        self.updates: list[float] = []
        self.fail_next = 0
        self.entered = asyncio.Event()
        self.gate: asyncio.Event | None = None

    async def is_free_tier_team(self, team_id):
        return self.max_budget is None and not self.unlimited

    async def get_user_team_info(self, user_id, org_id):
        return {'spend': self.spend}

    def get_budget_from_team_info(self, team_info, user_id, org_id):
        return self.max_budget, self.spend

    async def update_team_and_users_budget(self, org_id, max_budget):
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError('LiteLLM down')
        self.max_budget = None if max_budget == 0 else max_budget
        self.updates.append(max_budget)


@pytest.fixture
def db(async_session_maker):
    with patch.object(
        promotional_credits_service, 'a_session_maker', async_session_maker
    ):
        yield async_session_maker


@pytest.fixture
def budget():
    fake = FakeBudget()
    manager = promotional_credits_service.LiteLlmManager
    with (
        patch.object(manager, 'get_user_team_info', fake.get_user_team_info),
        patch.object(
            manager, 'get_budget_from_team_info', fake.get_budget_from_team_info
        ),
        patch.object(
            manager, 'update_team_and_users_budget', fake.update_team_and_users_budget
        ),
        patch.object(manager, 'is_free_tier_team', fake.is_free_tier_team),
    ):
        yield fake


@pytest.fixture
def enabled():
    with (
        patch.object(promotional_credits_service, 'DEPLOYMENT_MODE', 'cloud'),
        patch.object(promotional_credits_service, 'ENABLE_PROMOTIONAL_CREDITS', True),
        patch.object(terms_of_service, 'TOS_EFFECTIVE_AT', datetime(2020, 1, 1)),
    ):
        yield


async def _grant(db, email) -> PromotionalCreditGrant | None:
    async with db() as session:
        return await session.scalar(
            select(PromotionalCreditGrant).where(PromotionalCreditGrant.email == email)
        )


async def _granted_at(db, email) -> datetime | None:
    grant = await _grant(db, email)
    return grant.granted_at if grant else None


async def _campaign(db) -> PromotionalCampaign:
    async with db() as session:
        campaign = await session.scalar(select(PromotionalCampaign))
        if campaign is None:
            campaign = PromotionalCampaign(
                name='cloud_terms_100', amount_usd=100.0, active=True
            )
            session.add(campaign)
            await session.commit()
            await session.refresh(campaign)
        return campaign


@pytest.mark.asyncio
async def test_acceptance_grants_credits(db, budget, create_user, enabled):
    user = create_user(email='member@example.com')
    budget.spend = 2.5

    await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert await _granted_at(db, 'member@example.com') is not None
    assert budget.updates == [102.5]
    grant = await _grant(db, 'member@example.com')
    assert grant.status == APPLIED
    assert grant.user_id == user.id


@pytest.mark.asyncio
async def test_grant_is_idempotent(db, budget, create_user, enabled):
    user = create_user(email='member@example.com')

    await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))
    await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert budget.updates == [100.0]
    grant = await _grant(db, 'member@example.com')
    assert grant.status == APPLIED


@pytest.mark.asyncio
async def test_an_unlimited_workspace_gets_no_grant(db, budget, create_user, enabled):
    user = create_user(email='member@example.com')
    budget.unlimited = True

    await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert await _granted_at(db, 'member@example.com') is None
    assert budget.updates == []


@pytest.mark.asyncio
async def test_a_failed_grant_is_retried(db, budget, create_user, enabled):
    user = create_user(email='member@example.com')
    budget.fail_next = 1

    with pytest.raises(CreditSyncError):
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))
    assert await _granted_at(db, 'member@example.com') is None

    budget.fail_next = 0
    await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert await _granted_at(db, 'member@example.com') is not None
    assert budget.updates == [100.0]


@pytest.mark.asyncio
async def test_unknown_budget_raises_credit_sync_error(
    db, budget, create_user, enabled
):
    user = create_user(email='member@example.com')
    with patch.object(
        promotional_credits_service.LiteLlmManager,
        'get_budget_from_team_info',
        lambda *args: None,
    ):
        with pytest.raises(CreditSyncError):
            await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert await _granted_at(db, 'member@example.com') is None
    assert budget.updates == []


@contextlib.asynccontextmanager
async def _unsaved_finish():
    with (
        patch.object(
            PromotionalCreditsService,
            '_finish',
            AsyncMock(side_effect=RuntimeError('database unavailable')),
        ),
        pytest.raises(CreditSyncError),
    ):
        yield


@pytest.mark.asyncio
async def test_a_grant_applied_but_not_saved_is_not_applied_again(
    db, budget, create_user, enabled
):
    user = create_user(email='member@example.com')
    budget.max_budget = 50.0

    async with _unsaved_finish():
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))
    assert await _granted_at(db, 'member@example.com') is None

    await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert await _granted_at(db, 'member@example.com') is not None
    assert budget.updates == [150.0]
    grant = await _grant(db, 'member@example.com')
    assert grant.status == APPLIED


@pytest.mark.asyncio
async def test_a_grant_that_never_reached_litellm_is_planned_again(
    db, budget, create_user, enabled
):
    user = create_user(email='member@example.com')
    budget.fail_next = 1

    with pytest.raises(CreditSyncError):
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))
    budget.spend = 10.0
    budget.fail_next = 0

    await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert await _granted_at(db, 'member@example.com') is not None
    assert budget.updates == [110.0]
    grant = await _grant(db, 'member@example.com')
    assert grant.status == APPLIED


@pytest.mark.asyncio
async def test_an_unexplained_cap_is_left_for_review(db, budget, create_user, enabled):
    user = create_user(email='member@example.com')

    async with _unsaved_finish():
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))
    budget.max_budget += 20.0

    with pytest.raises(CreditSyncError):
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert await _granted_at(db, 'member@example.com') is None
    assert budget.updates == [100.0]
    assert budget.max_budget == 120.0
    grant = await _grant(db, 'member@example.com')
    assert grant.status == NEEDS_REVIEW


@pytest.mark.asyncio
async def test_the_budget_job_retries_grants_that_did_not_apply(
    db, budget, create_user, enabled
):
    failed = create_user(email='failed@example.com')
    settled = create_user(email='settled@example.com')
    reviewed = create_user(email='reviewed@example.com')

    await PromotionalCreditsService.grant_credits_for_acceptance(str(settled.id))
    async with _unsaved_finish():
        await PromotionalCreditsService.grant_credits_for_acceptance(str(reviewed.id))
    budget.max_budget = 999.0
    with pytest.raises(CreditSyncError):
        await PromotionalCreditsService.grant_credits_for_acceptance(str(reviewed.id))
    budget.max_budget = None
    budget.fail_next = 1
    with pytest.raises(CreditSyncError):
        await PromotionalCreditsService.grant_credits_for_acceptance(str(failed.id))
    updates_before = list(budget.updates)

    assert await PromotionalCreditsService.sync_unsettled_users() == 1

    assert await _granted_at(db, 'failed@example.com') is not None
    assert budget.updates == updates_before + [100.0]
    assert await PromotionalCreditsService.sync_unsettled_users() == 0


@pytest.mark.asyncio
async def test_sync_unsettled_does_nothing_when_disabled(db, budget, create_user):
    user = create_user(email='member@example.com')
    budget.fail_next = 1
    with patch.object(promotional_credits_service, 'ENABLE_PROMOTIONAL_CREDITS', False):
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

        assert await PromotionalCreditsService.sync_unsettled_users() == 0
    assert budget.updates == []
    assert await _granted_at(db, 'member@example.com') is None


@pytest.mark.asyncio
async def test_email_is_sent_after_a_grant(db, budget, create_user, enabled):
    user = create_user(email='member@example.com')

    with patch(
        'server.services.promotional_credits_service.EmailService.'
        'send_promotional_credits_email'
    ) as send:
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    send.assert_called_once_with('member@example.com', 100.0)


@pytest.mark.asyncio
async def test_email_is_not_resent_on_an_idempotent_grant(
    db, budget, create_user, enabled
):
    user = create_user(email='member@example.com')

    with patch(
        'server.services.promotional_credits_service.EmailService.'
        'send_promotional_credits_email'
    ) as send:
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    send.assert_called_once()


@pytest.mark.asyncio
async def test_email_failure_does_not_raise(db, budget, create_user, enabled):
    user = create_user(email='member@example.com')

    with patch(
        'server.services.promotional_credits_service.EmailService.'
        'send_promotional_credits_email',
        side_effect=RuntimeError('Resend down'),
    ):
        await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert await _granted_at(db, 'member@example.com') is not None


@pytest.mark.asyncio
async def test_login_backfill_grants_credits_to_existing_acceptor(
    db, budget, create_user, enabled
):
    """A user who accepted terms before the program shipped gets credits on next login."""
    user = create_user(email='existing@example.com')

    await PromotionalCreditsService.process_pending_grants(str(user.id))

    assert await _granted_at(db, 'existing@example.com') is not None
    assert budget.updates == [100.0]


@pytest.mark.asyncio
async def test_login_backfill_failure_is_suppressed(db, budget, create_user, enabled):
    """A LiteLLM outage during login backfill must not raise."""
    user = create_user(email='existing@example.com')
    budget.fail_next = 1

    # No exception: process_pending_grants suppresses CreditSyncError.
    await PromotionalCreditsService.process_pending_grants(str(user.id))

    assert await _granted_at(db, 'existing@example.com') is None


@pytest.mark.asyncio
async def test_a_pre_seeded_eligible_email_gets_granted_on_login(
    db, budget, create_user, enabled
):
    """Eligibility seeded by email before account exists is granted when the user logs in."""
    campaign = await _campaign(db)
    async with db() as session:
        session.add(
            PromotionalCreditGrant(
                campaign_id=campaign.id,
                email='waitlist@example.com',
                eligible=True,
                status=PENDING,
            )
        )
        await session.commit()

    user = create_user(email='waitlist@example.com')

    await PromotionalCreditsService.process_pending_grants(str(user.id))

    grant = await _grant(db, 'waitlist@example.com')
    assert grant.status == APPLIED
    assert grant.granted_at is not None
    assert grant.user_id == user.id
    assert budget.updates == [100.0]


@pytest.mark.asyncio
async def test_an_ineligible_email_is_not_granted(db, budget, create_user, enabled):
    campaign = await _campaign(db)
    async with db() as session:
        session.add(
            PromotionalCreditGrant(
                campaign_id=campaign.id,
                email='blocked@example.com',
                eligible=False,
                status=PENDING,
            )
        )
        await session.commit()

    create_user(email='blocked@example.com')

    await PromotionalCreditsService.process_pending_grants(
        str(create_user(email='blocked@example.com').id)
    )

    grant = await _grant(db, 'blocked@example.com')
    assert grant.granted_at is None
    assert budget.updates == []


@pytest.mark.asyncio
async def test_a_user_with_no_email_is_skipped(db, budget, create_user, enabled):
    user = create_user(email=None)

    await PromotionalCreditsService.grant_credits_for_acceptance(str(user.id))

    assert budget.updates == []


@pytest.mark.asyncio
async def test_the_granted_amount_comes_from_the_campaign_not_the_global(
    db, budget, create_user, enabled
):
    """A $17 campaign grants $17, not the $100 global default."""
    campaign = await _campaign(db)  # default $100 campaign exists
    async with db() as session:
        seventeen = PromotionalCampaign(
            name='cloud_test_17', amount_usd=17.0, active=True
        )
        session.add(seventeen)
        await session.flush()
        session.add(
            PromotionalCreditGrant(
                campaign_id=seventeen.id,
                email='tester@example.com',
                eligible=True,
                status=PENDING,
            )
        )
        await session.commit()
    user = create_user(email='tester@example.com')

    with patch(
        'server.services.promotional_credits_service.EmailService.'
        'send_promotional_credits_email'
    ) as send:
        await PromotionalCreditsService.process_pending_grants(str(user.id))

    # Both campaigns apply: $17 (seeded, lower id) then $100 (default, created
    # lazily). The $17 proves amount_usd is read from the campaign row, not
    # the global default; the $100 proves the default campaign still applies.
    assert budget.updates == [17.0, 117.0]
    assert send.call_count == 2
    send.assert_any_call('tester@example.com', 17.0)
    send.assert_any_call('tester@example.com', 100.0)
    grant = await _grant(db, 'tester@example.com')
    assert grant.status == APPLIED
    assert grant.target_cap == 17.0
    # The default $100 campaign grant was also created and applied.
    async with db() as session:
        default_grant = await session.scalar(
            select(PromotionalCreditGrant).where(
                PromotionalCreditGrant.email == 'tester@example.com',
                PromotionalCreditGrant.campaign_id == campaign.id,
            )
        )
    assert default_grant is not None
    assert default_grant.status == APPLIED
    assert default_grant.target_cap == 117.0


@pytest.mark.parametrize(
    ('mode', 'flag', 'expected'),
    [('cloud', True, True), ('cloud', False, False), ('self_hosted', True, False)],
)
def test_enabled_only_on_cloud_with_the_flag(mode, flag, expected):
    with (
        patch.object(promotional_credits_service, 'DEPLOYMENT_MODE', mode),
        patch.object(promotional_credits_service, 'ENABLE_PROMOTIONAL_CREDITS', flag),
    ):
        assert is_promotional_credits_enabled() is expected


class _AtLaunch(datetime):
    @classmethod
    def now(cls, tz=None):
        return LAUNCH.replace(tzinfo=tz) if tz else LAUNCH


@pytest.mark.parametrize(
    ('effective_at', 'offered'),
    [
        (None, False),
        (LAUNCH + timedelta(seconds=1), False),
        (LAUNCH, True),
        (LAUNCH - timedelta(days=1), True),
    ],
)
def test_the_offer_starts_when_the_new_terms_take_effect(
    enabled, monkeypatch, effective_at, offered
):
    monkeypatch.setattr(terms_of_service, 'datetime', _AtLaunch)
    monkeypatch.setattr(terms_of_service, 'TOS_EFFECTIVE_AT', effective_at)

    assert is_promotional_credits_offered() is offered
