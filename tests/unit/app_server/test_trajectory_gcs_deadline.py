import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from google.api_core.exceptions import ServiceUnavailable
from google.auth.credentials import AnonymousCredentials
from google.oauth2.credentials import Credentials

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.event.google_cloud_event_service import (
    GoogleCloudEventServiceInjector,
)
from openhands.app_server.event_callback import trajectory_router
from openhands.app_server.trajectory_archive import GCSArchiveClient, GoogleCloudArchive


def _json_reply(handler, status, data):
    body = json.dumps(data).encode()
    handler.send_response(status)
    handler.send_header('Content-Type', 'application/json')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _empty_archive(handler):
    if urlsplit(handler.path).path.endswith('/o'):
        _json_reply(handler, 200, {})
    else:
        _json_reply(handler, 404, {'error': {'code': 404, 'message': 'Absent'}})


@pytest.fixture
def gcs_backend():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def request(self):
            calls.append((self.command, self.path, monotonic()))
            try:
                self.server.reply(self)
            except OSError:
                pass

        do_GET = request
        do_POST = request

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        server.reply = _empty_archive
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server, f'http://127.0.0.1:{server.server_port}', calls
        finally:
            server.shutdown()
            thread.join(5)


@pytest.fixture
def gcs_receiver(monkeypatch, gcs_backend):
    pytest.importorskip('openhands.agent_server.persistence.trajectory_archive')
    _, endpoint, _ = gcs_backend
    clients = []

    def connect(credentials=None):
        client = GCSArchiveClient(
            project='fixture',
            credentials=credentials or AnonymousCredentials(),
            client_options={'api_endpoint': endpoint},
        )
        clients.append(client)
        return client

    monkeypatch.setattr(trajectory_router, 'get_gcs_archive_client', connect)
    monkeypatch.setattr(
        trajectory_router,
        'get_global_config',
        lambda: SimpleNamespace(
            event=GoogleCloudEventServiceInjector(bucket_name='fixture')
        ),
    )
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(trajectory_router, '_archive_slots', slots)
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='synthetic'
    )
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.enrolled_conversation] = lambda: info
    transport = httpx.ASGITransport(app=app)
    root = f'/webhooks/trajectories/{info.id}/{uuid4()}'
    yield transport, root, slots, connect
    for client in clients:
        client.close()


@pytest.mark.asyncio
async def test_gcs_retry_is_left_to_the_sender_and_recovers(gcs_receiver, gcs_backend):
    transport, root, slots, _ = gcs_receiver
    backend, _, calls = gcs_backend
    backend.reply = lambda handler: _json_reply(
        handler, 503, {'error': {'code': 503, 'message': 'Synthetic transient'}}
    )
    async with httpx.AsyncClient(
        transport=transport, base_url='http://receiver'
    ) as client:
        response = await client.get(f'{root}/journal')
        assert response.status_code == 503
        assert response.headers['Retry-After'] == '2'
        assert len(calls) == 1
        assert not slots.locked()
        backend.reply = _empty_archive
        response = await client.get(f'{root}/journal')
        assert response.json() == {'acked_through': 0}


@pytest.mark.asyncio
async def test_gcs_lineage_and_readback_share_one_deadline(
    gcs_receiver, gcs_backend, monkeypatch
):
    transport, root, slots, _ = gcs_receiver
    backend, _, calls = gcs_backend
    monkeypatch.setattr(trajectory_router, '_GCS_RECEIPT_BUDGET', 1.0)

    def slow_lookup(handler):
        query = parse_qs(urlsplit(handler.path).query)
        sleep(0.4 if 'alt' in query else 0.35)
        _json_reply(handler, 200, {'generation': '17'})

    backend.reply = slow_lookup
    async with httpx.AsyncClient(
        transport=transport, base_url='http://receiver'
    ) as client:
        response = await client.post(
            f'{root}/admissions/{uuid4()}', json={'origin': 'interactive'}
        )
    assert response.status_code == 503
    assert response.headers['Retry-After'] == '2'
    assert [method for method, *_ in calls] == ['GET', 'GET']
    assert 'ifGenerationMatch=17' in calls[1][1]
    assert not slots.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('cancelled', [False, True])
async def test_slow_gcs_response_releases_its_slot_at_the_deadline(
    gcs_receiver, gcs_backend, monkeypatch, cancelled
):
    transport, root, slots, _ = gcs_receiver
    backend, _, calls = gcs_backend
    started, release = Event(), Event()
    monkeypatch.setattr(trajectory_router, '_GCS_STREAM_BUDGET', 0.5)

    def drip(handler):
        body = b'{"generation":"17"}' + b' ' * 200
        handler.send_response(200)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Content-Length', str(len(body)))
        handler.end_headers()
        for idx in range(len(body)):
            if release.wait(0.02):
                handler.wfile.write(body[idx:])
                return
            handler.wfile.write(body[idx : idx + 1])
            handler.wfile.flush()
            started.set()

    backend.reply = drip
    async with httpx.AsyncClient(
        transport=transport, base_url='http://receiver'
    ) as client:
        pending = asyncio.create_task(client.get(f'{root}/journal'))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            if cancelled:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                response = await asyncio.wait_for(pending, timeout=2)
                assert response.status_code == 503
                assert response.headers['Retry-After'] == '2'
            async with asyncio.timeout(1):
                while slots.locked():
                    await asyncio.sleep(0.01)
            assert not release.is_set()
            assert len(calls) == 1
        finally:
            release.set()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_gcs_body_reset_mid_download_is_retryable(gcs_receiver, gcs_backend):
    transport, root, slots, _ = gcs_receiver
    backend, _, calls = gcs_backend

    def truncated_media(handler):
        if 'alt' not in parse_qs(urlsplit(handler.path).query):
            _json_reply(handler, 200, {'generation': '17', 'size': '64'})
            return
        handler.send_response(200)
        handler.send_header('Content-Length', '64')
        handler.end_headers()
        handler.wfile.write(b'{"partial"')
        handler.wfile.flush()
        handler.close_connection = True

    backend.reply = truncated_media
    async with httpx.AsyncClient(
        transport=transport, base_url='http://receiver'
    ) as client:
        response = await client.get(f'{root}/journal')
    assert response.status_code == 503
    assert response.headers['Retry-After'] == '2'
    assert any('alt=media' in path for _, path, _ in calls)
    assert not slots.locked()


@pytest.mark.asyncio
async def test_gcs_credentials_cannot_retry_after_deadline(
    gcs_receiver, gcs_backend, monkeypatch
):
    transport, root, slots, connect = gcs_receiver
    backend, endpoint, calls = gcs_backend
    monkeypatch.setattr(trajectory_router, '_GCS_RECEIPT_BUDGET', 0.5)
    backend.reply = lambda handler: _json_reply(
        handler, 503, {'error': 'temporarily_unavailable'}
    )
    credentials = Credentials(
        token=None,
        refresh_token='synthetic',
        token_uri=f'{endpoint}/token',
        client_id='fixture',
        client_secret='synthetic',
    )
    client = connect(credentials)
    monkeypatch.setattr(trajectory_router, 'get_gcs_archive_client', lambda: client)
    async with httpx.AsyncClient(
        transport=transport, base_url='http://receiver'
    ) as sender:
        started = monotonic()
        response = await sender.post(
            f'{root}/admissions/{uuid4()}', json={'origin': 'interactive'}
        )
        assert monotonic() - started < 1.5
        assert response.status_code == 503
    async with asyncio.timeout(5):
        while slots.locked():
            await asyncio.sleep(0.01)
    assert [(method, path) for method, path, _ in calls] == [('POST', '/token')]


def test_gcs_batched_pins_do_not_retry_an_unavailable_endpoint(gcs_backend):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    backend, endpoint, calls = gcs_backend
    backend.reply = lambda handler: _json_reply(
        handler, 503, {'error': {'code': 503, 'message': 'Synthetic transient'}}
    )
    client = GCSArchiveClient(
        project='fixture',
        credentials=AnonymousCredentials(),
        client_options={'api_endpoint': endpoint},
    )
    store = GoogleCloudArchive(client.bucket('fixture'), 'archive')
    refs = [
        archive.ObjectRef(key=f'segment/{i}', generation='17', sha256='0' * 64, size=1)
        for i in range(101)
    ]
    try:
        with pytest.raises(ServiceUnavailable):
            store.check_pins(refs)
    finally:
        client.close()
    assert [(method, path) for method, path, _ in calls] == [
        ('POST', '/batch/storage/v1')
    ]
