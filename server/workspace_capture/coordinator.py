import base64
import ipaddress
import logging
import os
import signal
import ssl
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from threading import Event

import google.auth
import requests
from google.auth.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession, Request
from google.cloud.storage.client import Client as StorageClient
from kubernetes import client as k8s

from server.workspace_capture import policy
from server.workspace_capture.contract import SOURCE_WINDOW, Capture, destination
from server.workspace_capture.inbox import Inbox, is_fresh
from server.workspace_capture.jobs import SourceJobs
from server.workspace_capture.objects import RawStore

_logger = logging.getLogger(__name__)
_SCOPE = 'https://www.googleapis.com/auth/cloud-platform'
_TIMEOUT = (3, 10)
_POLL_SECONDS = 5
_MAX_CREATE_ATTEMPTS = 6
_INITIAL_RETRY_DELAY = timedelta(seconds=15)
_MAX_DEFER_DELAY = timedelta(minutes=1)
_JOB_RETRY_DELAY = timedelta(minutes=5)
_UNCERTAIN_CREATE_DELAY = timedelta(seconds=30)


def _runtime_config(
    credentials: Credentials, auth_request: Request
) -> k8s.Configuration:
    with AuthorizedSession(
        credentials, auth_request=auth_request, max_refresh_attempts=1
    ) as session:
        response = session.get(
            f'https://container.googleapis.com/v1/projects/{destination().project}'
            '/locations/us-central1/clusters/staging-runtime',
            params={'fields': 'endpoint,masterAuth(clusterCaCertificate)'},
            timeout=_TIMEOUT,
            allow_redirects=False,
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('Invalid staging runtime cluster response')
        cluster = response.json()

    endpoint = ipaddress.ip_address(cluster['endpoint'])
    authority = base64.b64decode(
        cluster['masterAuth']['clusterCaCertificate'], validate=True
    ).decode('ascii')
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=authority)
    host = f'[{endpoint}]' if endpoint.version == 6 else str(endpoint)
    configuration = k8s.Configuration(
        host=f'https://{host}',
        api_key={'authorization': ''},
        verify_ssl=True,
        ca_cert_data=authority,
        retries=0,
    )

    def refresh(config: k8s.Configuration) -> None:
        headers: dict[str, str] = {}
        credentials.before_request(
            partial(auth_request, timeout=_TIMEOUT), 'GET', config.host, headers
        )
        config.api_key['authorization'] = headers['authorization']

    configuration.refresh_api_key_hook = refresh  # type: ignore[assignment]
    return configuration


def _authorized(capture: Capture, now: datetime) -> bool:
    if not is_fresh(capture, now):
        return False
    grant = policy.grant_for(capture.conversation_id)
    return (
        grant is not None
        and (capture.paused_at is None or grant.pause)
        and grant.expires_at == capture.expires_at
        and grant.sandbox_id == capture.sandbox_id
    )


@dataclass(frozen=True)
class _Retry:
    attempts: int
    retry_at: datetime
    expires_at: datetime
    defer_delay: timedelta = timedelta()


class Coordinator:
    def __init__(
        self, inbox: Inbox, store: RawStore, jobs: SourceJobs, stop: Event
    ) -> None:
        self._inbox = inbox
        self._store = store
        self._jobs = jobs
        self._stop = stop
        self._page_token: str | None = None
        self._keys: deque[str] = deque()
        self._retries: dict[str, _Retry] = {}
        self._dispatch_after = datetime.min.replace(tzinfo=UTC)

    def poll(self) -> None:
        now = datetime.now(UTC)
        self._retries = {
            key: retry for key, retry in self._retries.items() if now < retry.expires_at
        }
        if self._stop.is_set() or now < self._dispatch_after or self._jobs.active():
            return
        if not self._keys:
            keys, self._page_token = self._inbox.list_page(self._page_token)
            self._keys.extend(keys)

        while self._keys and not self._stop.is_set():
            key = self._keys.popleft()
            retry = self._retries.get(key)
            if retry and (
                retry.attempts >= _MAX_CREATE_ATTEMPTS or retry.retry_at > now
            ):
                continue
            try:
                request = self._inbox.get(key)
                if request is None:
                    continue
                capture, _ = request
                if (
                    capture.key != key
                    or not _authorized(capture, datetime.now(UTC))
                    or self._store.staged(capture)
                ):
                    continue
            except ValueError:
                _logger.warning(
                    'Invalid workspace capture request or stage for %s', key
                )
                continue

            if not self._stop.is_set():
                self._dispatch(
                    capture,
                    retry
                    or _Retry(
                        0,
                        now,
                        min(capture.expires_at, capture.requested_at + SOURCE_WINDOW),
                    ),
                )
            return

    def _defer(self, key: str, retry: _Retry) -> None:
        delay = min(max(_INITIAL_RETRY_DELAY, retry.defer_delay * 2), _MAX_DEFER_DELAY)
        self._retries[key] = _Retry(
            retry.attempts, datetime.now(UTC) + delay, retry.expires_at, delay
        )

    def _dispatch(self, capture: Capture, retry: _Retry) -> None:
        try:
            job = self._jobs.prepare(capture)
        except Exception as exc:
            _logger.warning(
                'Workspace capture source lookup failed for %s (%s, status=%s)',
                capture.key,
                type(exc).__name__,
                getattr(exc, 'status', None),
            )
            job = None
        if job is None:
            self._defer(capture.key, retry)
            return

        if self._stop.is_set():
            return
        if self._jobs.active():
            self._keys.appendleft(capture.key)
            return
        if not _authorized(capture, datetime.now(UTC)) or self._stop.is_set():
            return

        attempts = retry.attempts + 1
        try:
            started = self._jobs.start(job)
        except Exception as exc:
            self._dispatch_after = datetime.now(UTC) + _UNCERTAIN_CREATE_DELAY
            delay = _INITIAL_RETRY_DELAY * 2 ** (attempts - 1)
            _logger.warning(
                'Workspace capture Job dispatch failed for %s (%s, status=%s)',
                capture.key,
                type(exc).__name__,
                getattr(exc, 'status', None),
            )
        else:
            if not started:
                self._defer(capture.key, retry)
                return
            delay = _JOB_RETRY_DELAY
            _logger.info('Workspace capture Job started for %s', capture.key)
        self._retries[capture.key] = _Retry(
            attempts, datetime.now(UTC) + delay, retry.expires_at
        )


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    if not policy.enabled():
        _logger.error('Workspace capture coordinator requires staging')
        return 1
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        image = os.environ['CAPTURE_IMAGE']
        with requests.Session() as session:
            auth_request = Request(session)
            credentials, _ = google.auth.default(scopes=[_SCOPE], request=auth_request)
            bucket = StorageClient(
                project=destination().project, credentials=credentials
            ).bucket(destination().bucket)
            with k8s.ApiClient(_runtime_config(credentials, auth_request)) as client:
                coordinator = Coordinator(
                    Inbox(bucket), RawStore(bucket), SourceJobs(client, image), stop
                )
                ready = False
                while not stop.is_set():
                    try:
                        coordinator.poll()
                        if not ready:
                            _logger.info('workspace_capture.coordinator_ready')
                            ready = True
                    except Exception as exc:
                        _logger.warning(
                            'Workspace capture poll failed (%s)', type(exc).__name__
                        )
                    stop.wait(_POLL_SECONDS)
    except Exception as exc:
        _logger.error('Workspace capture coordinator failed (%s)', type(exc).__name__)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
