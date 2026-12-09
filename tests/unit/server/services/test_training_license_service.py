import asyncio
import contextlib
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select

from server.auth import terms_of_service
from server.services import training_license_service
from server.services.training_license_service import (
    CreditSyncError,
    TrainingLicenseService,
    is_training_license_enabled,
    is_training_license_offered,
)
from storage.training_credit_adjustment import TrainingCreditAdjustment
from storage.training_license_consent import TrainingLicenseConsent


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
    with patch.object(training_license_service, 'a_session_maker', async_session_maker):
        yield async_session_maker


@pytest.fixture
def budget():
    fake = FakeBudget()
    manager = training_license_service.LiteLlmManager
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


async def _consent_rows(session_maker, user_id) -> int:
    async with session_maker() as session:
        return await session.scalar(
            select(func.count()).where(TrainingLicenseConsent.user_id == user_id)
        )


@pytest.mark.asyncio
async def test_opting_in_adds_credits_and_opting_out_removes_them(
    db, budget, create_user
):
    user = create_user()
    user_id = str(user.id)
    budget.spend = 2.5

    opted_in = await TrainingLicenseService.record_choice(user_id, True, 'settings')
    assert opted_in.opted_in and opted_in.credits_granted

    opted_out = await TrainingLicenseService.record_choice(user_id, False, 'settings')
    assert not opted_out.opted_in and not opted_out.credits_granted

    again = await TrainingLicenseService.record_choice(user_id, True, 'settings')
    assert again.credits_granted
    assert budget.updates == [102.5, 0.0, 102.5]
    assert await _consent_rows(db, user.id) == 3


@pytest.mark.asyncio
async def test_opting_out_keeps_purchased_credits(db, budget, create_user):
    user_id = str(create_user().id)

    await TrainingLicenseService.record_choice(user_id, True, 'settings')
    budget.spend = 30.0
    budget.max_budget += 50.0
    await TrainingLicenseService.record_choice(user_id, False, 'settings')

    assert budget.updates == [100.0, 80.0]
    assert budget.max_budget - budget.spend == 50.0


@pytest.mark.asyncio
async def test_opting_out_after_using_the_credits_removes_nothing(
    db, budget, create_user
):
    user_id = str(create_user().id)

    await TrainingLicenseService.record_choice(user_id, True, 'settings')
    budget.max_budget += 50.0
    budget.spend = 120.0
    current = await TrainingLicenseService.record_choice(user_id, False, 'settings')

    assert budget.updates == [100.0]
    assert not current.credits_granted

    again = await TrainingLicenseService.record_choice(user_id, True, 'settings')
    assert again.opted_in and not again.credits_granted
    assert again.credit_amount == 0
    assert budget.updates == [100.0]


@pytest.mark.asyncio
async def test_opting_in_again_restores_only_the_unspent_credits(
    db, budget, create_user
):
    user_id = str(create_user().id)

    await TrainingLicenseService.record_choice(user_id, True, 'settings')
    budget.spend = 30.0
    out = await TrainingLicenseService.record_choice(user_id, False, 'settings')
    back = await TrainingLicenseService.record_choice(user_id, True, 'settings')

    assert out.credit_amount == 70.0
    assert back.credits_granted and back.credit_amount == 70.0
    assert budget.updates == [100.0, 0.0, 100.0]


@pytest.mark.asyncio
async def test_using_up_the_credits_ends_the_free_tier(db, budget, create_user):
    user_id = str(create_user().id)

    await TrainingLicenseService.record_choice(user_id, True, 'settings')
    budget.spend = 100.0
    await TrainingLicenseService.record_choice(user_id, False, 'settings')
    await TrainingLicenseService.record_choice(user_id, True, 'settings')

    assert budget.updates == [100.0]
    assert budget.max_budget == 100.0


@pytest.mark.asyncio
async def test_a_paid_workspace_stays_paid_after_opting_out(db, budget, create_user):
    user_id = str(create_user().id)
    budget.max_budget = budget.spend = 20.0

    await TrainingLicenseService.record_choice(user_id, True, 'settings')
    await TrainingLicenseService.record_choice(user_id, False, 'settings')

    assert budget.updates == [120.0, 20.0]
    assert budget.max_budget == 20.0


@pytest.mark.asyncio
async def test_an_unlimited_workspace_gets_no_budget(db, budget, create_user):
    user_id = str(create_user().id)
    budget.unlimited = True

    current = await TrainingLicenseService.record_choice(user_id, True, 'settings')

    assert current.opted_in and not current.credits_granted
    assert budget.updates == []


@pytest.mark.asyncio
async def test_opting_out_without_credits_records_only_the_choice(
    db, budget, create_user
):
    user = create_user()

    current = await TrainingLicenseService.record_choice(
        str(user.id), False, 'settings'
    )

    assert not current.opted_in and not current.credits_granted
    assert budget.updates == []
    assert await _consent_rows(db, user.id) == 1


@pytest.mark.asyncio
async def test_a_failed_grant_is_retried_on_the_next_opt_in(db, budget, create_user):
    user_id = str(create_user().id)
    budget.fail_next = 1

    with pytest.raises(CreditSyncError):
        await TrainingLicenseService.record_choice(user_id, True, 'settings')
    failed = await TrainingLicenseService.get_status(user_id)
    retried = await TrainingLicenseService.record_choice(user_id, True, 'settings')

    assert failed.opted_in and not failed.credits_granted
    assert retried.credits_granted
    assert budget.updates == [100.0]


@pytest.mark.asyncio
async def test_unknown_budget_grants_nothing(db, budget, create_user):
    user_id = str(create_user().id)
    with patch.object(
        training_license_service.LiteLlmManager,
        'get_budget_from_team_info',
        lambda *args: None,
    ):
        with pytest.raises(CreditSyncError):
            await TrainingLicenseService.record_choice(user_id, True, 'settings')

    current = await TrainingLicenseService.get_status(user_id)
    assert current.opted_in and not current.credits_granted
    assert budget.updates == []


async def _adjustments(session_maker, user_id) -> list[tuple[str, str]]:
    async with session_maker() as session:
        rows = (
            await session.scalars(
                select(TrainingCreditAdjustment)
                .where(TrainingCreditAdjustment.user_id == user_id)
                .order_by(TrainingCreditAdjustment.id)
            )
        ).all()
    return [(row.kind, row.status) for row in rows]


@contextlib.asynccontextmanager
async def _unsaved_finish():
    with (
        patch.object(
            TrainingLicenseService,
            '_finish',
            AsyncMock(side_effect=RuntimeError('database unavailable')),
        ),
        pytest.raises(CreditSyncError),
    ):
        yield


@pytest.mark.asyncio
async def test_a_change_applied_but_not_saved_is_not_applied_again(
    db, budget, create_user
):
    user = create_user()
    user_id = str(user.id)
    budget.max_budget = 50.0

    async with _unsaved_finish():
        await TrainingLicenseService.record_choice(user_id, True, 'settings')
    unsaved = await TrainingLicenseService.get_status(user_id)
    retried = await TrainingLicenseService.record_choice(user_id, True, 'settings')

    assert not unsaved.credits_granted and retried.credits_granted
    assert budget.updates == [150.0]

    async with _unsaved_finish():
        await TrainingLicenseService.record_choice(user_id, False, 'settings')
    retried = await TrainingLicenseService.record_choice(user_id, False, 'settings')

    assert not retried.credits_granted
    assert budget.updates == [150.0, 50.0]
    assert budget.max_budget == 50.0
    assert await _adjustments(db, user.id) == [
        ('grant', 'applied'),
        ('revoke', 'applied'),
    ]


@pytest.mark.asyncio
async def test_a_change_that_never_reached_litellm_is_planned_again(
    db, budget, create_user
):
    user = create_user()
    budget.fail_next = 1

    with pytest.raises(CreditSyncError):
        await TrainingLicenseService.record_choice(str(user.id), True, 'settings')
    budget.spend = 10.0
    retried = await TrainingLicenseService.record_choice(str(user.id), True, 'settings')

    assert retried.credits_granted
    assert budget.updates == [110.0]
    assert await _adjustments(db, user.id) == [
        ('grant', 'not_applied'),
        ('grant', 'applied'),
    ]


@pytest.mark.asyncio
async def test_an_unexplained_cap_is_left_for_review(db, budget, create_user):
    user = create_user()
    user_id = str(user.id)

    async with _unsaved_finish():
        await TrainingLicenseService.record_choice(user_id, True, 'settings')
    budget.max_budget += 20.0
    for opted_in in (True, False):
        with pytest.raises(CreditSyncError):
            await TrainingLicenseService.record_choice(user_id, opted_in, 'settings')

    assert not (await TrainingLicenseService.get_status(user_id)).credits_granted
    assert budget.updates == [100.0]
    assert budget.max_budget == 120.0
    assert await _adjustments(db, user.id) == [('grant', 'needs_review')]


@pytest.mark.asyncio
async def test_a_later_choice_waits_for_the_change_in_progress(db, budget, create_user):
    user_id = str(create_user().id)
    budget.gate = asyncio.Event()

    opt_in = asyncio.create_task(
        TrainingLicenseService.record_choice(user_id, True, 'settings')
    )
    await asyncio.wait_for(budget.entered.wait(), 5)
    opt_out = asyncio.create_task(
        TrainingLicenseService.record_choice(user_id, False, 'settings')
    )
    await asyncio.sleep(0.3)
    assert not opt_out.done()

    budget.gate.set()
    await asyncio.gather(opt_in, opt_out)

    current = await TrainingLicenseService.get_status(user_id)
    assert not current.opted_in and not current.credits_granted
    assert budget.updates == [100.0, 0.0]


@pytest.fixture
def enabled():
    with (
        patch.object(training_license_service, 'DEPLOYMENT_MODE', 'cloud'),
        patch.object(training_license_service, 'ENABLE_TRAINING_LICENSE_OPT_IN', True),
    ):
        yield


@pytest.mark.asyncio
async def test_the_budget_job_retries_credits_that_did_not_follow_the_choice(
    db, budget, create_user, enabled
):
    failed = str(create_user().id)
    settled = str(create_user().id)
    reviewed = str(create_user().id)
    await TrainingLicenseService.record_choice(settled, True, 'settings')
    async with _unsaved_finish():
        await TrainingLicenseService.record_choice(reviewed, True, 'settings')
    budget.max_budget = 999.0
    with pytest.raises(CreditSyncError):
        await TrainingLicenseService.record_choice(reviewed, True, 'settings')
    budget.max_budget = None
    budget.fail_next = 1
    with pytest.raises(CreditSyncError):
        await TrainingLicenseService.record_choice(failed, True, 'settings')
    updates_before = list(budget.updates)

    assert await TrainingLicenseService.sync_unsettled_users() == 1

    assert (await TrainingLicenseService.get_status(failed)).credits_granted
    assert budget.updates == updates_before + [100.0]
    assert await TrainingLicenseService.sync_unsettled_users() == 0


@pytest.mark.asyncio
async def test_the_budget_job_does_nothing_when_disabled(db, budget, create_user):
    user_id = str(create_user().id)
    budget.fail_next = 1
    with pytest.raises(CreditSyncError):
        await TrainingLicenseService.record_choice(user_id, True, 'settings')

    assert await TrainingLicenseService.sync_unsettled_users() == 0
    assert budget.updates == []


@pytest.mark.asyncio
async def test_imports_for_one_person_wait_for_each_other(db, budget, create_user):
    user = create_user(email='member@example.com')
    budget.gate = asyncio.Event()

    first = asyncio.create_task(
        TrainingLicenseService.import_opt_in('member@example.com', 'freetokens')
    )
    await asyncio.wait_for(budget.entered.wait(), 5)
    second = asyncio.create_task(
        TrainingLicenseService.import_opt_in('member@example.com', 'freetokens')
    )
    await asyncio.sleep(0.3)
    assert not second.done()

    budget.gate.set()
    assert await asyncio.gather(first, second) == [
        ('recorded', True),
        ('already_recorded', True),
    ]
    assert await _consent_rows(db, user.id) == 1
    assert budget.updates == [100.0]


LAUNCH = datetime(2026, 12, 15, 14, 0)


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

    assert is_training_license_offered() is offered


@pytest.mark.asyncio
async def test_only_an_acceptance_of_the_current_terms_counts(
    db, create_user, monkeypatch
):
    monkeypatch.setattr(terms_of_service, 'datetime', _AtLaunch)
    monkeypatch.setattr(
        terms_of_service, 'TOS_EFFECTIVE_AT', LAUNCH - timedelta(hours=1)
    )
    stale = create_user(accepted_tos=LAUNCH - timedelta(days=30))
    current = create_user(accepted_tos=LAUNCH - timedelta(minutes=5))
    never = create_user()

    assert not await TrainingLicenseService.has_accepted_current_terms(str(stale.id))
    assert await TrainingLicenseService.has_accepted_current_terms(str(current.id))
    assert not await TrainingLicenseService.has_accepted_current_terms(str(never.id))


@pytest.mark.parametrize(
    ('mode', 'flag', 'expected'),
    [('cloud', True, True), ('cloud', False, False), ('self_hosted', True, False)],
)
def test_enabled_only_on_cloud_with_the_flag(mode, flag, expected):
    with (
        patch.object(training_license_service, 'DEPLOYMENT_MODE', mode),
        patch.object(training_license_service, 'ENABLE_TRAINING_LICENSE_OPT_IN', flag),
    ):
        assert is_training_license_enabled() is expected


@pytest.mark.asyncio
async def test_importing_an_outside_opt_in_records_it_once(db, budget, create_user):
    user = create_user(email='member@example.com')
    opted_in_at = datetime(2026, 12, 9, 10, 30)

    first = await TrainingLicenseService.import_opt_in(
        'Member@Example.com ', 'freetokens', opted_in_at
    )
    again = await TrainingLicenseService.import_opt_in(
        'member@example.com', 'freetokens', opted_in_at
    )

    assert first == ('recorded', True)
    assert again == ('already_recorded', True)
    assert budget.updates == [100.0]
    async with db() as session:
        rows = (
            await session.scalars(
                select(TrainingLicenseConsent).where(
                    TrainingLicenseConsent.user_id == user.id
                )
            )
        ).all()
    assert [(r.opted_in, r.source, r.created_at) for r in rows] == [
        (True, 'freetokens', opted_in_at)
    ]


@pytest.mark.asyncio
async def test_an_import_does_not_override_a_later_opt_out(db, budget, create_user):
    user = create_user(email='member@example.com')
    await TrainingLicenseService.record_choice(str(user.id), False, 'settings')

    result = await TrainingLicenseService.import_opt_in(
        'member@example.com', 'freetokens', datetime(2020, 1, 1)
    )
    rerun = await TrainingLicenseService.import_opt_in(
        'member@example.com', 'freetokens', datetime(2020, 1, 1)
    )

    assert result == ('recorded', False)
    assert rerun == ('already_recorded', False)
    assert budget.updates == []
    assert not (await TrainingLicenseService.get_status(str(user.id))).opted_in


@pytest.mark.asyncio
async def test_importing_needs_exactly_one_matching_person(db, budget, create_user):
    create_user(email='twice@example.com')
    create_user(email='twice@example.com')

    assert await TrainingLicenseService.import_opt_in(
        'nobody@example.com', 'freetokens'
    ) == ('no_account', False)
    assert await TrainingLicenseService.import_opt_in(
        'twice@example.com', 'freetokens'
    ) == ('ambiguous', False)
    assert budget.updates == []
