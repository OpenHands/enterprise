"""The Runtime API pod-identity contract: one fresh pinned pod, or deny."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from server.gitlab_relay.config import POD_IDENTITY_CAPABILITY
from server.gitlab_relay.runtime_identity import (
    PodIdentity,
    PodIdentityUnavailable,
    capabilities_declare_pod_identity,
    lookup_pod_identity,
    parse_pod_identity,
    runtime_declares_pod_identity,
)

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


def _pod(**overrides):
    pod = {
        'uid': 'pod-uid-1',
        'ip': '10.0.0.7',
        'phase': 'Running',
        'ready': True,
        'admission_pinned': True,
    }
    pod.update(overrides)
    return pod


def _answer(pods=None, **overrides):
    answer = {
        'capability': POD_IDENTITY_CAPABILITY,
        'session_id': 'sb-1',
        'observed_at': (NOW - timedelta(seconds=2)).isoformat(),
        'pods': [_pod()] if pods is None else pods,
    }
    answer.update(overrides)
    return answer


def test_one_pinned_running_pod_is_the_identity():
    assert parse_pod_identity('sb-1', _answer(), now=NOW) == PodIdentity(
        sandbox_id='sb-1', pod_uid='pod-uid-1', pod_ip='10.0.0.7'
    )


def test_terminated_pods_beside_the_eligible_one_are_ignored():
    pods = [_pod(uid='old', ip='10.0.0.1', phase='Succeeded'), _pod()]

    identity = parse_pod_identity('sb-1', _answer(pods=pods), now=NOW)

    assert identity.pod_uid == 'pod-uid-1'


@pytest.mark.parametrize(
    'answer',
    [
        _answer(capability='other/v1'),
        _answer(session_id='sb-2'),
        _answer(observed_at=None),
        _answer(observed_at='2026-12-05T11:59:00'),  # no zone
        _answer(observed_at=(NOW - timedelta(seconds=31)).isoformat()),
        _answer(observed_at=(NOW + timedelta(seconds=31)).isoformat()),
        _answer(pods=[]),
        _answer(pods=[_pod(), _pod(uid='pod-uid-2', ip='10.0.0.8')]),
        _answer(pods=[_pod(admission_pinned=False)]),
        _answer(pods=[_pod(ready=False)]),
        _answer(pods=[_pod(phase='Pending')]),
        _answer(pods=[_pod(ip='')]),
        _answer(pods=[_pod(uid=None)]),
        _answer(pods='not-a-list'),
        'not-a-dict',
    ],
    ids=[
        'capability',
        'session',
        'no-time',
        'naive-time',
        'stale',
        'future',
        'no-pod',
        'ambiguous',
        'not-pinned',
        'not-ready',
        'not-running',
        'no-ip',
        'no-uid',
        'malformed-pods',
        'malformed',
    ],
)
def test_anything_else_denies(answer):
    with pytest.raises(PodIdentityUnavailable):
        parse_pod_identity('sb-1', answer, now=NOW)


def test_capabilities_must_list_pod_identity():
    assert capabilities_declare_pod_identity(
        {'capabilities': ['x', POD_IDENTITY_CAPABILITY]}
    )
    assert not capabilities_declare_pod_identity({'capabilities': ['x']})
    assert not capabilities_declare_pod_identity({'capabilities': 'x'})
    assert not capabilities_declare_pod_identity(None)


async def test_runtime_without_the_endpoint_declares_nothing():
    with patch(
        'server.gitlab_relay.runtime_identity._with_remote_sandbox_service',
        new=AsyncMock(return_value=None),
    ):
        assert not await runtime_declares_pod_identity()


async def test_capability_lookup_failure_declares_nothing():
    with patch(
        'server.gitlab_relay.runtime_identity._with_remote_sandbox_service',
        new=AsyncMock(side_effect=RuntimeError('runtime api down')),
    ):
        assert not await runtime_declares_pod_identity()


async def test_other_backends_have_no_pod_identity():
    with patch(
        'server.gitlab_relay.runtime_identity._with_remote_sandbox_service',
        new=AsyncMock(side_effect=PodIdentityUnavailable('backend')),
    ):
        with pytest.raises(PodIdentityUnavailable):
            await lookup_pod_identity('sb-1')


async def test_a_sandbox_without_pod_denies():
    with patch(
        'server.gitlab_relay.runtime_identity._with_remote_sandbox_service',
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(PodIdentityUnavailable):
            await lookup_pod_identity('sb-1')


async def test_lookup_errors_deny():
    with patch(
        'server.gitlab_relay.runtime_identity._with_remote_sandbox_service',
        new=AsyncMock(side_effect=OSError('connection reset')),
    ):
        with pytest.raises(PodIdentityUnavailable):
            await lookup_pod_identity('sb-1')
