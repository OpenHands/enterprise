import uuid
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import func, select

from server.services import training_license_service
from server.services.training_license_service import (
    TrainingLicenseService,
    is_training_license_enabled,
)
from storage.training_license_consent import TrainingLicenseConsent


@pytest.fixture
def db(async_session_maker):
    with patch.object(training_license_service, 'a_session_maker', async_session_maker):
        yield async_session_maker


@pytest.fixture
def litellm():
    with (
        patch.object(
            training_license_service.LiteLlmManager,
            'get_user_team_info',
            AsyncMock(return_value={'spend': 2.5}),
        ),
        patch.object(
            training_license_service.LiteLlmManager,
            'get_budget_from_team_info',
            MagicMock(return_value=(None, 2.5)),
        ),
        patch.object(
            training_license_service.LiteLlmManager,
            'update_team_and_users_budget',
            AsyncMock(),
        ) as update,
    ):
        yield update


async def _consent_rows(session_maker, user_id) -> int:
    async with session_maker() as session:
        return await session.scalar(
            select(func.count()).where(TrainingLicenseConsent.user_id == user_id)
        )


@pytest.mark.asyncio
async def test_opting_in_grants_credits_once(db, litellm, create_user):
    user = create_user()
    user_id = str(user.id)

    first = await TrainingLicenseService.record_choice(
        user_id, True, 'terms_of_service'
    )
    await TrainingLicenseService.record_choice(user_id, False, 'settings')
    again = await TrainingLicenseService.record_choice(user_id, True, 'settings')

    assert first.opted_in and first.credits_granted
    assert again.opted_in and again.credits_granted
    litellm.assert_awaited_once_with(user_id, 102.5)
    assert await _consent_rows(db, user.id) == 3
    assert await TrainingLicenseService.org_received_training_credits(user.id)


@pytest.mark.asyncio
async def test_opting_out_records_the_choice_without_credits(db, litellm, create_user):
    user = create_user()

    current = await TrainingLicenseService.record_choice(
        str(user.id), False, 'settings'
    )

    assert not current.opted_in and not current.credits_granted
    litellm.assert_not_awaited()
    assert await _consent_rows(db, user.id) == 1
    assert not await TrainingLicenseService.org_received_training_credits(user.id)


@pytest.mark.asyncio
async def test_a_failed_grant_is_retried_on_the_next_opt_in(db, litellm, create_user):
    user = create_user()
    user_id = str(user.id)
    litellm.side_effect = [RuntimeError('LiteLLM down'), None]

    failed = await TrainingLicenseService.record_choice(user_id, True, 'settings')
    retried = await TrainingLicenseService.record_choice(user_id, True, 'settings')

    assert failed.opted_in and not failed.credits_granted
    assert retried.credits_granted
    assert litellm.await_count == 2


@pytest.mark.asyncio
async def test_unknown_budget_grants_nothing(db, litellm, create_user):
    user = create_user()
    with patch.object(
        training_license_service.LiteLlmManager,
        'get_budget_from_team_info',
        MagicMock(return_value=None),
    ):
        assert not await TrainingLicenseService.grant_credits_once(str(user.id))
    litellm.assert_not_awaited()
    assert not await TrainingLicenseService.grant_credits_once(str(uuid.uuid4()))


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
async def test_importing_an_outside_opt_in_records_it_once(db, litellm, create_user):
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
    litellm.assert_awaited_once()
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
async def test_importing_needs_exactly_one_matching_person(db, litellm, create_user):
    create_user(email='twice@example.com')
    create_user(email='twice@example.com')

    assert await TrainingLicenseService.import_opt_in(
        'nobody@example.com', 'freetokens'
    ) == ('no_account', False)
    assert await TrainingLicenseService.import_opt_in(
        'twice@example.com', 'freetokens'
    ) == ('ambiguous', False)
    litellm.assert_not_awaited()
