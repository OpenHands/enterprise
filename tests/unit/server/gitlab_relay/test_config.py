"""Brokered GitLab settings: off by default, fail closed when malformed."""

import uuid

import pytest

from server.gitlab_relay import config


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (
        'GITLAB_RELAY_ENABLED',
        'GITLAB_RELAY_DIRECT_LISTENER',
        'GITLAB_RELAY_BASE_URL',
        'GITLAB_RELAY_ENFORCED_ORG_IDS',
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize('value', ['true', 'TRUE', '1'])
def test_flag_accepts_true_and_1(monkeypatch, value):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', value)
    monkeypatch.setenv('GITLAB_RELAY_DIRECT_LISTENER', value)

    assert config.is_gitlab_relay_enabled()
    assert config.relay_direct_listener_declared()


@pytest.mark.parametrize('value', ['', 'false', '0', 'yes', 'on'])
def test_flag_is_off_otherwise(monkeypatch, value):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', value)

    assert not config.is_gitlab_relay_enabled()


def test_flag_is_off_by_default():
    assert not config.is_gitlab_relay_enabled()
    assert not config.relay_direct_listener_declared()


def test_base_url_is_https_without_credentials(monkeypatch):
    monkeypatch.setenv(
        'GITLAB_RELAY_BASE_URL', 'https://relay.internal:8443/api/git-relay/gitlab/'
    )

    assert config.gitlab_relay_base_url() == (
        'https://relay.internal:8443/api/git-relay/gitlab'
    )


@pytest.mark.parametrize(
    'value',
    [
        'http://relay.internal/api/git-relay/gitlab',
        'https://user:secret@relay.internal/api/git-relay/gitlab',
        'https://relay.internal/api/git-relay/gitlab?token=x',
        'https://relay.internal/api/git-relay/gitlab#x',
        'relay.internal',
    ],
)
def test_unusable_base_url_is_none(monkeypatch, value):
    monkeypatch.setenv('GITLAB_RELAY_BASE_URL', value)

    assert config.gitlab_relay_base_url() is None


def test_enforcement_lists_org_ids(monkeypatch):
    enforced, other = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', f' {enforced} ,')

    assert config.is_broker_enforced_for_org(enforced)
    assert not config.is_broker_enforced_for_org(other)
    assert not config.is_broker_enforced_for_org(None)


@pytest.mark.parametrize(
    'value', ['*', '00000000-0000-0000-0000-000000000001,not-a-uuid']
)
def test_star_or_malformed_enforcement_covers_every_org(monkeypatch, value):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', '1')
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', value)

    assert config.is_broker_enforced_for_org(uuid.uuid4())
    assert config.is_broker_enforced_for_org(None)


def test_enforcement_is_off_with_the_beta_off(monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', '*')

    assert not config.is_broker_enforced_for_org(uuid.uuid4())
