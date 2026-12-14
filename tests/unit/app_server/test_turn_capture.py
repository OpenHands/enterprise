import uuid
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from openhands.app_server.turn_capture import turn_capture_env

TERMS_AT = datetime(2026, 12, 11, 17, 0)
BROKER = 'https://runtime.example.com'
CAPTURE_ON = {'TURN_CAPTURE_ENABLED': '1', 'TURN_CAPTURE_BROKER_URL': BROKER}


@pytest.fixture
def capture_configured(monkeypatch, async_session_maker):
    monkeypatch.setenv('TURN_CAPTURE_BROKER_URL', BROKER)
    with (
        patch('storage.database.a_session_maker', async_session_maker),
        patch('server.auth.terms_of_service.TOS_EFFECTIVE_AT', TERMS_AT),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('accepted_tos', 'expected'),
    [
        (TERMS_AT + timedelta(minutes=1), CAPTURE_ON),
        (TERMS_AT - timedelta(minutes=1), {}),
        (None, {}),
    ],
)
async def test_capture_only_for_users_who_accepted_the_current_terms(
    capture_configured, create_user, accepted_tos, expected
):
    user = create_user(accepted_tos=accepted_tos)

    assert await turn_capture_env(str(user.id)) == expected


@pytest.mark.asyncio
async def test_no_capture_while_no_terms_are_in_force(capture_configured, create_user):
    user = create_user(accepted_tos=TERMS_AT + timedelta(minutes=1))

    with patch('server.auth.terms_of_service.TOS_EFFECTIVE_AT', None):
        assert await turn_capture_env(str(user.id)) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'user_id', [None, 'not-a-uuid', '00000000-0000-4000-8000-000000000001']
)
async def test_no_capture_for_a_missing_or_unknown_user(capture_configured, user_id):
    assert await turn_capture_env(user_id) == {}


@pytest.mark.asyncio
async def test_a_failed_lookup_starts_without_capture(monkeypatch):
    monkeypatch.setenv('TURN_CAPTURE_BROKER_URL', BROKER)
    failing = MagicMock(side_effect=OSError('database unavailable'))

    with (
        patch('storage.database.a_session_maker', failing),
        patch('server.auth.terms_of_service.TOS_EFFECTIVE_AT', TERMS_AT),
    ):
        assert await turn_capture_env(str(uuid.uuid4())) == {}
    failing.assert_called_once()


@pytest.mark.asyncio
async def test_no_lookup_without_a_broker(monkeypatch):
    monkeypatch.delenv('TURN_CAPTURE_BROKER_URL', raising=False)

    with patch('storage.database.a_session_maker') as session_maker:
        assert await turn_capture_env(str(uuid.uuid4())) == {}
    session_maker.assert_not_called()
