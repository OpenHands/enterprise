"""The organization gate of brokered GitLab (OHE-4328)."""

import uuid
from unittest.mock import AsyncMock

import pytest

from server.gitlab_relay import org_gate
from server.gitlab_relay.org_gate import (
    RuleSnapshot,
    gitlab_relay_allowed_for_org,
    org_allowed,
)

ORG = uuid.uuid4()
OTHER = uuid.uuid4()


def _include(**kw):
    return RuleSnapshot(effect='include', **kw)


def _exclude(**kw):
    return RuleSnapshot(effect='exclude', **kw)


def _allowed(rules, enabled=True, org_id=str(ORG)):
    return org_allowed(enabled=enabled, org_id=org_id, rules=rules)


@pytest.mark.parametrize('org_id', [None, ''])
def test_no_org_is_denied(org_id):
    assert not _allowed([_include(org_id=str(ORG))], org_id=org_id)


def test_the_switch_off_denies_a_targeted_org():
    assert not _allowed([_include(org_id=str(ORG))], enabled=False)


def test_the_switch_alone_enables_nobody():
    assert not _allowed([])


@pytest.mark.parametrize(
    'rule',
    [
        _include(),
        _include(percentage=100.0),
        _include(email_pattern='%@example.com'),
        _include(user_id='u-1'),
        _include(org_id=str(OTHER)),
        _include(org_id=str(ORG), user_id='u-1'),
        _include(org_id=str(ORG), email_pattern='%@example.com'),
        _include(org_id=str(ORG), percentage=100.0),
    ],
)
def test_only_an_org_only_include_for_this_org_grants(rule):
    assert not _allowed([rule])


def test_a_targeted_org_is_allowed():
    assert _allowed([_include(org_id=str(ORG))])


@pytest.mark.parametrize('exclude', [_exclude(org_id=str(ORG)), _exclude()])
def test_an_exclude_for_the_org_or_everyone_wins(exclude):
    assert not _allowed([_include(org_id=str(ORG)), exclude])
    assert not _allowed([exclude, _include(org_id=str(ORG))])


def test_an_exclude_for_another_org_does_not_apply():
    assert _allowed([_include(org_id=str(ORG)), _exclude(org_id=str(OTHER))])


def test_an_unknown_effect_denies():
    assert not _allowed(
        [_include(org_id=str(ORG)), RuleSnapshot(effect='allow', org_id=str(ORG))]
    )


def test_org_ids_are_compared_as_given():
    assert not _allowed([_include(org_id=str(ORG).upper())])


@pytest.fixture
def snapshot(monkeypatch):
    loader = AsyncMock(return_value=(True, [_include(org_id=str(ORG))]))
    monkeypatch.setattr(org_gate, '_load_flag_snapshot', loader)
    return loader


async def test_a_targeted_org_is_allowed_from_the_database(snapshot):
    assert await gitlab_relay_allowed_for_org(ORG) is True


async def test_every_check_reads_the_database_again(snapshot):
    assert await gitlab_relay_allowed_for_org(ORG) is True
    snapshot.return_value = (False, [_include(org_id=str(ORG))])
    assert await gitlab_relay_allowed_for_org(ORG) is False
    snapshot.return_value = (True, [])
    assert await gitlab_relay_allowed_for_org(ORG) is False
    assert snapshot.await_count == 3


async def test_another_org_is_denied(snapshot):
    assert await gitlab_relay_allowed_for_org(OTHER) is False


async def test_no_org_is_denied_without_a_read(snapshot):
    assert await gitlab_relay_allowed_for_org(None) is False
    snapshot.assert_not_awaited()


async def test_no_flag_row_denies(snapshot):
    snapshot.return_value = None
    assert await gitlab_relay_allowed_for_org(ORG) is False


async def test_a_read_error_denies(snapshot):
    snapshot.side_effect = RuntimeError('database unavailable')
    assert await gitlab_relay_allowed_for_org(ORG) is False
