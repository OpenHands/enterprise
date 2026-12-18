from datetime import datetime, timedelta, timezone

import pytest

from server.auth import terms_of_service
from server.auth.terms_of_service import (
    has_accepted_current_tos,
    session_predates_current_tos,
)

NOW = datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def effective_at(monkeypatch):
    def _set(value: datetime | None) -> None:
        monkeypatch.setattr(terms_of_service, 'TOS_EFFECTIVE_AT', value)

    return _set


def test_without_an_effective_date_any_acceptance_counts(effective_at):
    effective_at(None)
    assert has_accepted_current_tos(datetime(2020, 1, 1))
    assert not has_accepted_current_tos(None)
    assert not session_predates_current_tos(0)


def test_acceptance_before_terms_in_force_is_stale(effective_at):
    effective_at(NOW - timedelta(days=1))
    assert not has_accepted_current_tos(NOW - timedelta(days=2))
    assert has_accepted_current_tos(NOW)
    assert has_accepted_current_tos(datetime.now(timezone.utc))


def test_terms_not_yet_in_force_change_nothing(effective_at):
    effective_at(NOW + timedelta(days=1))
    assert has_accepted_current_tos(NOW - timedelta(days=2))
    assert not session_predates_current_tos((NOW - timedelta(days=2)).timestamp())


def test_sessions_issued_before_terms_in_force_are_ended(effective_at):
    effective_at(NOW - timedelta(hours=1))
    before = (NOW - timedelta(hours=2)).replace(tzinfo=timezone.utc).timestamp()
    after = datetime.now(timezone.utc).timestamp()
    assert session_predates_current_tos(before)
    assert session_predates_current_tos(None)
    assert not session_predates_current_tos(after)


def test_effective_date_is_read_as_utc(monkeypatch):
    monkeypatch.setenv('TOS_EFFECTIVE_AT', '2026-12-15T09:00:00-05:00')
    assert terms_of_service._get_tos_effective_at() == datetime(2026, 12, 15, 14, 0)
    monkeypatch.setenv('TOS_EFFECTIVE_AT', '')
    assert terms_of_service._get_tos_effective_at() is None
