import base64
import ssl
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, sentinel
from uuid import UUID

import certifi
import pytest

from server.workspace_capture import coordinator
from server.workspace_capture.contract import SOURCE_WINDOW, Capture
from server.workspace_capture.inbox import Inbox
from server.workspace_capture.jobs import SourceJobs
from server.workspace_capture.objects import RawStore

from .conftest import PROJECT

NOW = datetime(2026, 12, 24, 9, tzinfo=UTC)


def _capture(conversation_number):
    conversation_id = UUID(int=conversation_number)
    return Capture(
        Capture.key_for(conversation_id, 'sandbox1'),
        conversation_id,
        'sandbox1',
        'runtime1',
        f'/workspace/project/{conversation_id.hex}',
        NOW - timedelta(seconds=1),
        NOW + timedelta(hours=1),
    )


@pytest.fixture
def dispatcher(monkeypatch):
    capture = _capture(1)
    inbox, store, jobs = Mock(spec=Inbox), Mock(spec=RawStore), Mock(spec=SourceJobs)
    inbox.list_page.return_value = ([capture.key], None)
    inbox.get.return_value = (capture, 7)
    jobs.active.return_value = set()
    jobs.prepare.return_value = sentinel.job
    jobs.start.return_value = True
    store.staged.return_value = False
    grant = Mock(
        return_value=SimpleNamespace(
            expires_at=capture.expires_at, sandbox_id=capture.sandbox_id
        )
    )
    now = Mock(return_value=NOW)
    stop = Event()
    monkeypatch.setattr(coordinator.policy, 'grant_for', grant)
    monkeypatch.setattr(
        coordinator, 'datetime', SimpleNamespace(now=now, min=datetime.min)
    )
    return SimpleNamespace(
        controller=coordinator.Coordinator(inbox, store, jobs, stop),
        capture=capture,
        inbox=inbox,
        store=store,
        jobs=jobs,
        grant=grant,
        now=now,
        stop=stop,
    )


def test_does_not_dispatch_while_a_job_is_active(dispatcher):
    dispatcher.jobs.active.return_value = {_capture(2).key}

    dispatcher.controller.poll()

    dispatcher.inbox.list_page.assert_not_called()
    dispatcher.jobs.start.assert_not_called()


def test_pause_dispatch_requires_explicit_grant(dispatcher):
    capture = dispatcher.capture
    paused = capture.requested_at
    key = Capture.key_for(
        capture.conversation_id, capture.sandbox_id, capture.runtime_id, paused
    )
    checkpoint = replace(capture, paused_at=paused, key=key)
    dispatcher.inbox.list_page.return_value = ([key], None)
    dispatcher.inbox.get.return_value = (checkpoint, 7)
    dispatcher.grant.return_value.pause = False
    dispatcher.controller.poll()
    dispatcher.jobs.prepare.assert_not_called()
    dispatcher.grant.return_value.pause = True
    dispatcher.controller.poll()
    dispatcher.jobs.prepare.assert_called_once_with(checkpoint)
    dispatcher.jobs.start.assert_called_once_with(sentinel.job)


def test_checks_for_active_jobs_again_before_starting(dispatcher):
    dispatcher.jobs.active.side_effect = [set(), {_capture(2).key}, set(), set()]

    dispatcher.controller.poll()
    dispatcher.jobs.start.assert_not_called()
    dispatcher.controller.poll()

    dispatcher.jobs.start.assert_called_once_with(sentinel.job)
    dispatcher.inbox.list_page.assert_called_once_with(None)


@pytest.mark.parametrize(
    'reason', ['stale', 'future', 'ungranted', 'mismatch', 'other_sandbox', 'staged']
)
def test_ignores_out_of_scope_or_already_staged_requests(dispatcher, reason):
    if reason == 'stale':
        dispatcher.now.return_value = dispatcher.capture.requested_at + SOURCE_WINDOW
    elif reason == 'future':
        dispatcher.now.return_value = dispatcher.capture.requested_at - timedelta(
            seconds=1
        )
    elif reason == 'ungranted':
        dispatcher.grant.return_value = None
    elif reason == 'other_sandbox':
        dispatcher.grant.return_value.sandbox_id = 'sandbox2'
    elif reason == 'mismatch':
        dispatcher.grant.return_value.expires_at += timedelta(seconds=1)
    else:
        dispatcher.store.staged.return_value = True

    dispatcher.controller.poll()

    dispatcher.jobs.start.assert_not_called()
    if reason != 'staged':
        dispatcher.store.staged.assert_not_called()


def test_uses_next_page_after_malformed_entries(dispatcher):
    malformed = '1' * 64
    dispatcher.inbox.list_page.side_effect = [
        ([malformed], 'cursor'),
        ([dispatcher.capture.key], None),
    ]
    dispatcher.inbox.get.side_effect = [
        ValueError('bad request'),
        (dispatcher.capture, 7),
    ]

    dispatcher.controller.poll()
    dispatcher.jobs.start.assert_not_called()
    dispatcher.controller.poll()

    assert dispatcher.inbox.list_page.call_args_list == [call(None), call('cursor')]
    dispatcher.jobs.start.assert_called_once_with(sentinel.job)


def test_starts_one_job_per_poll_and_continues_the_page(dispatcher):
    second = _capture(2)
    dispatcher.inbox.list_page.return_value = (
        [dispatcher.capture.key, second.key],
        None,
    )
    dispatcher.inbox.get.side_effect = [(dispatcher.capture, 7), (second, 8)]
    dispatcher.jobs.prepare.side_effect = [sentinel.job, sentinel.second_job]

    dispatcher.controller.poll()
    dispatcher.jobs.start.assert_called_once_with(sentinel.job)
    dispatcher.controller.poll()

    assert dispatcher.jobs.prepare.call_args_list == [
        call(dispatcher.capture),
        call(second),
    ]
    assert dispatcher.jobs.start.call_args_list == [
        call(sentinel.job),
        call(sentinel.second_job),
    ]
    dispatcher.inbox.list_page.assert_called_once_with(None)


@pytest.mark.parametrize('waiting_for', ['source', 'source_lookup', 'job_cleanup'])
def test_rechecks_deferred_requests_until_source_window(dispatcher, waiting_for):
    if waiting_for == 'source':
        dispatcher.jobs.prepare.return_value = None
    elif waiting_for == 'source_lookup':
        dispatcher.jobs.prepare.side_effect = TimeoutError
    else:
        dispatcher.jobs.start.return_value = False

    probes = []
    for seconds in range(0, 29 * 60, 5):
        dispatcher.now.return_value = NOW + timedelta(seconds=seconds)
        calls = dispatcher.jobs.prepare.call_count
        dispatcher.controller.poll()
        if dispatcher.jobs.prepare.call_count > calls:
            probes.append(seconds)

    assert probes == [0, 15, 45, *range(105, 29 * 60, 60)]
    if waiting_for == 'job_cleanup':
        assert dispatcher.jobs.start.call_count == len(probes)
    else:
        dispatcher.jobs.start.assert_not_called()

    dispatcher.jobs.prepare.return_value = sentinel.job
    dispatcher.jobs.prepare.side_effect = None
    dispatcher.jobs.start.return_value = True
    dispatcher.jobs.start.reset_mock()
    dispatcher.now.return_value = NOW + timedelta(minutes=29, seconds=45)
    dispatcher.controller.poll()

    dispatcher.jobs.start.assert_called_once_with(sentinel.job)


def test_stops_source_lookups_at_the_end_of_the_source_window(dispatcher):
    dispatcher.jobs.prepare.return_value = None
    dispatcher.controller.poll()
    dispatcher.now.return_value = dispatcher.capture.requested_at + SOURCE_WINDOW
    dispatcher.controller.poll()

    dispatcher.jobs.prepare.assert_called_once_with(dispatcher.capture)
    dispatcher.jobs.start.assert_not_called()


def test_limits_actual_create_failures(dispatcher):
    dispatcher.jobs.start.side_effect = TimeoutError
    for seconds in (0, 30, 60, 120, 240, 480, 960, 1200):
        dispatcher.now.return_value = NOW + timedelta(seconds=seconds)
        dispatcher.controller.poll()

    assert dispatcher.jobs.start.call_args_list == [call(sentinel.job)] * 6


def test_uncertain_job_create_delays_next_dispatch_and_sanitizes_errors(
    dispatcher, caplog
):
    dispatcher.jobs.start.side_effect = TimeoutError('sensitive response text')
    dispatcher.controller.poll()

    dispatcher.now.return_value += timedelta(seconds=5)
    dispatcher.controller.poll()
    dispatcher.jobs.start.assert_called_once_with(sentinel.job)
    assert dispatcher.jobs.active.call_count == 2
    assert 'TimeoutError' in caplog.text
    assert 'sensitive response text' not in caplog.text

    dispatcher.now.return_value += timedelta(seconds=30)
    dispatcher.jobs.active.return_value = {dispatcher.capture.key}
    dispatcher.controller.poll()
    dispatcher.jobs.start.assert_called_once_with(sentinel.job)


def test_checks_stop_and_authorization_before_creating(dispatcher):
    dispatcher.grant.side_effect = [dispatcher.grant.return_value, None]
    dispatcher.controller.poll()
    dispatcher.jobs.start.assert_not_called()

    dispatcher.grant.side_effect = None
    dispatcher.store.staged.side_effect = lambda _: dispatcher.stop.set() or False
    dispatcher.controller.poll()
    dispatcher.jobs.start.assert_not_called()


def test_rechecks_source_window_after_preparing_job(dispatcher):
    def prepare(_):
        dispatcher.now.return_value = dispatcher.capture.requested_at + SOURCE_WINDOW
        return sentinel.job

    dispatcher.jobs.prepare.side_effect = prepare
    dispatcher.controller.poll()

    dispatcher.jobs.prepare.assert_called_once_with(dispatcher.capture)
    dispatcher.jobs.start.assert_not_called()


def test_runtime_client_uses_fixed_cluster_verified_ca_and_refresh_hook(monkeypatch):
    ca = Path(certifi.where()).read_bytes()
    session = MagicMock()
    session.__enter__.return_value = session
    response = session.get.return_value
    response.status_code = 200
    response.json.return_value = {
        'endpoint': '192.0.2.1',
        'masterAuth': {'clusterCaCertificate': base64.b64encode(ca).decode()},
    }
    monkeypatch.setattr(coordinator, 'AuthorizedSession', Mock(return_value=session))
    credentials, request = Mock(), Mock()
    tokens = iter(['first-token', 'refreshed-token'])

    def authorize(auth_request, method, url, headers):
        assert auth_request.func is request
        assert auth_request.keywords['timeout'] == (3, 10)
        headers['authorization'] = f'Bearer {next(tokens)}'

    credentials.before_request.side_effect = authorize

    config = coordinator._runtime_config(credentials, request)

    assert session.get.call_args.args == (
        f'https://container.googleapis.com/v1/projects/{PROJECT}/locations/us-central1/clusters/staging-runtime',
    )
    assert session.get.call_args.kwargs['allow_redirects'] is False
    assert config.host == 'https://192.0.2.1'
    assert config.ca_cert_data == ca.decode()
    assert config.verify_ssl and config.retries == 0
    assert config.auth_settings()['BearerToken']['value'] == 'Bearer first-token'
    assert config.auth_settings()['BearerToken']['value'] == 'Bearer refreshed-token'

    response.json.return_value['masterAuth']['clusterCaCertificate'] = base64.b64encode(
        b'invalid PEM'
    ).decode()
    with pytest.raises(ssl.SSLError):
        coordinator._runtime_config(credentials, request)


def test_coordinator_refuses_non_staging_before_authentication(monkeypatch):
    auth = Mock()
    monkeypatch.setattr(coordinator.policy, 'enabled', lambda: False)
    monkeypatch.setattr(coordinator.google.auth, 'default', auth)

    assert coordinator.main() == 1
    auth.assert_not_called()


def test_retries_after_failed_job_ttl_without_restarting_active_or_staged(dispatcher):
    dispatcher.controller.poll()
    dispatcher.now.return_value += timedelta(minutes=4)
    dispatcher.controller.poll()
    dispatcher.jobs.start.assert_called_once()
    dispatcher.now.return_value += timedelta(minutes=2)
    dispatcher.controller.poll()
    assert dispatcher.jobs.start.call_count == 2
    dispatcher.store.staged.return_value = True
    dispatcher.now.return_value += timedelta(minutes=6)
    dispatcher.controller.poll()
    assert dispatcher.jobs.start.call_count == 2
