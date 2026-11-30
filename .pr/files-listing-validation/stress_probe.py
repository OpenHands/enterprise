import asyncio
import json
import os
import sys
import time
from collections import Counter
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from openhands.app_server.app_conversation import app_conversation_router as router
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.sandbox.sandbox_models import AGENT_SERVER, SandboxStatus

SINGLE_PORT = 18792
MULTI_PORT = 18794
SINGLE_URL = 'http://127.0.0.1:18793'
MULTI_URL = 'http://127.0.0.1:18795'
PROXY_URL = 'http://127.0.0.1:18791'
AGENT_URLS = ('http://127.0.0.1:18790', 'http://127.0.0.1:18789')
SESSION_KEYS = ('probe-initial', 'probe-rotated')
BASH_PATH = '/api/bash/execute_bash_command'
REQUESTS = 240
WORKSPACE_FILES = 250_000
BASELINE = '--baseline' in sys.argv


def create_app():
    manifest = Path(os.environ['FILES_PROBE_MANIFEST'])
    arrivals = manifest.with_suffix('.arrivals')
    app = FastAPI()
    app.include_router(router.router, prefix='/api/v1')

    def entry(conversation_id):
        return json.loads(manifest.read_text()).get(str(conversation_id))

    async def get_conversation(conversation_id):
        if entry(conversation_id) is None:
            return None
        return AppConversationInfo(
            id=conversation_id,
            sandbox_id=str(conversation_id),
            created_by_user_id='probe',
        )

    async def get_sandbox(sandbox_id):
        session = entry(sandbox_id)['session']
        return SimpleNamespace(
            id=sandbox_id,
            sandbox_spec_id='probe',
            status=SandboxStatus.RUNNING,
            exposed_urls=[SimpleNamespace(name=AGENT_SERVER, url=PROXY_URL)],
            session_api_key=SESSION_KEYS[session],
        )

    async def get_spec(_spec_id, sandbox_id):
        with arrivals.open('ab', buffering=0) as stream:
            stream.write(f'{sandbox_id}\n'.encode())
        return SimpleNamespace(working_dir=entry(sandbox_id)['directory'])

    async def conversation_service():
        return SimpleNamespace(get_app_conversation=get_conversation)

    async def sandbox_service():
        return SimpleNamespace(get_sandbox=get_sandbox)

    async def spec_service():
        return SimpleNamespace(resolve_existing_sandbox_spec=get_spec)

    for dep, replacement in (
        (router.app_conversation_service_dependency, conversation_service),
        (router.sandbox_service_dependency, sandbox_service),
        (router.sandbox_spec_service_dependency, spec_service),
    ):
        app.dependency_overrides[dep.dependency] = replacement

    @app.middleware('http')
    async def identify_worker(request: Request, call_next):
        response = await call_next(request)
        response.headers['X-Probe-Worker'] = str(os.getpid())
        return response

    return app


@dataclass
class Scenario:
    conversation_id: UUID
    directory: Path
    session: int = 0
    delay: float = 0
    first_status: int = 200
    first_snapshot: asyncio.Event = field(default_factory=asyncio.Event)
    release_first: asyncio.Event | None = None
    calls: int = 0
    active: int = 0
    peak: int = 0
    statuses: Counter = field(default_factory=Counter)

    def result(self, label, replies, start):
        return {
            'case': label,
            'requests': len(replies),
            'responses': dict(Counter(response.status_code for response in replies)),
            'scans': self.calls,
            'peak_concurrent_scans': self.peak,
            'workers_used': len(
                {response.headers['X-Probe-Worker'] for response in replies}
            ),
            'elapsed_seconds': round(time.monotonic() - start, 2),
            'runtime_statuses': dict(self.statuses),
        }


@asynccontextmanager
async def process(log, *args, cwd, env):
    with log.open('w') as output:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=cwd,
            env=env,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            yield
        except BaseException:
            print(log.read_text()[-6000:], file=sys.stderr)
            raise
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=10)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()


async def ready(client, url):
    async with asyncio.timeout(45):
        while True:
            try:
                if (await client.get(url, timeout=1)).is_success:
                    return
            except httpx.RequestError:
                pass
            await asyncio.sleep(0.1)


def assert_files(replies, *, fresh=False, count=None):
    for response in replies:
        assert response.status_code == 200, response.text
        files = response.json()
        assert ('fresh.txt' in files) == fresh
        assert 'a.txt' in files and '.git/pruned.txt' not in files
        assert count is None or len(files) == len(set(files)) == count


def emit(result):
    print(json.dumps(result, sort_keys=True), flush=True)


async def exercise(root, manifest, client):
    proxy = FastAPI()
    scenarios = {}
    workspace = root / 'workspace'
    workspace.mkdir()

    def save_manifest():
        pending = manifest.with_suffix('.pending')
        pending.write_text(
            json.dumps(
                {
                    str(item.conversation_id): {
                        'directory': str(item.directory),
                        'session': item.session,
                    }
                    for item in scenarios.values()
                }
            )
        )
        pending.replace(manifest)

    def seed_workspace(directory, files):
        for index in range(files - 1):
            (directory / f'z{index:06d}').touch()

    async def scenario(name, *, hold=False, files=1, **kwargs):
        directory = workspace / name
        directory.mkdir()
        (directory / 'a.txt').touch()
        (directory / '.git').mkdir()
        (directory / '.git' / 'pruned.txt').touch()
        if files > 1:
            await asyncio.to_thread(seed_workspace, directory, files)
        item = Scenario(
            uuid4(),
            directory,
            release_first=asyncio.Event() if hold else None,
            **kwargs,
        )
        scenarios[str(directory)] = item
        save_manifest()
        return item

    async def wait_arrivals(item, count):
        arrivals = manifest.with_suffix('.arrivals')
        token = f'{item.conversation_id}\n'.encode()
        async with asyncio.timeout(10):
            while not arrivals.exists() or arrivals.read_bytes().count(token) < count:
                await asyncio.sleep(0.025)
            await asyncio.sleep(0.05)

    @proxy.post(BASH_PATH)
    async def execute(request: Request):
        body = await request.json()
        assert 'find .' in body['command']
        item = scenarios[body['cwd']]
        item.calls += 1
        first = item.calls == 1
        item.active += 1
        item.peak = max(item.peak, item.active)
        try:
            result = await client.post(
                AGENT_URLS[item.session] + BASH_PATH,
                json=body,
                headers={'X-Session-API-Key': request.headers['X-Session-API-Key']},
            )
            item.statuses[result.status_code] += 1
            if not result.is_success:
                return Response(result.content, status_code=result.status_code)
            payload = result.json()
            assert payload['exit_code'] == 0, payload
            if first:
                item.first_snapshot.set()
                if item.release_first is not None:
                    await item.release_first.wait()
                if item.first_status != 200:
                    return JSONResponse(
                        {'error': 'probe'}, status_code=item.first_status
                    )
            if item.delay:
                await asyncio.sleep(item.delay)
            return payload
        finally:
            item.active -= 1

    proxy_server = uvicorn.Server(
        uvicorn.Config(proxy, host='127.0.0.1', port=18791, log_level='error'),
    )
    proxy_task = asyncio.create_task(proxy_server.serve())

    def url(item, base=SINGLE_URL):
        return f'{base}/api/v1/app-conversations/{item.conversation_id}/files'

    async def pulse(label, count, *, first_status=200, files=1):
        item = await scenario(label, hold=True, files=files, first_status=first_status)
        begin = time.monotonic()
        first = asyncio.create_task(client.get(url(item)))
        followers = []
        try:
            await asyncio.wait_for(item.first_snapshot.wait(), timeout=10)
            (item.directory / 'fresh.txt').touch()
            followers = [
                asyncio.create_task(client.get(url(item))) for _ in range(count)
            ]
            await wait_arrivals(item, count + 1)
            if not BASELINE:
                assert item.calls == 1
        finally:
            item.release_first.set()
            first_reply, *replies = await asyncio.gather(first, *followers)
        if first_status == 200:
            assert_files([first_reply])
        else:
            assert first_reply.status_code == 502, first_reply.text
        assert_files(replies, fresh=True, count=min(2000, files + 1))
        if BASELINE:
            assert item.calls == count + 1 and item.peak > 1
        else:
            assert (item.calls, item.peak) == (2, 1)
        emit(item.result(label, [first_reply, *replies], begin))

    async def rotation():
        item = await scenario('session-rotation', hold=True, delay=0.5)
        endpoint = url(item)
        begin = time.monotonic()
        first = asyncio.create_task(client.get(endpoint))
        previous = []
        fresh = []
        try:
            await asyncio.wait_for(item.first_snapshot.wait(), timeout=10)
            previous = [asyncio.create_task(client.get(endpoint)) for _ in range(32)]
            await wait_arrivals(item, 33)
            item.session = 1
            save_manifest()
            (item.directory / 'fresh.txt').touch()
            fresh = await asyncio.gather(*(client.get(endpoint) for _ in range(64)))
            assert_files(fresh, fresh=True, count=2)
            assert not first.done()
        finally:
            item.release_first.set()
            old_reply, *old_followers = await asyncio.gather(first, *previous)
        assert_files([old_reply])
        assert all(response.status_code == 502 for response in old_followers)
        assert item.statuses[401] == 1
        assert item.calls >= 3
        emit(
            item.result('session-rotation', [old_reply, *old_followers, *fresh], begin)
        )

    async def sustained(item, label, base, *, interval):
        begin = time.monotonic()

        async def request(index):
            if interval:
                await asyncio.sleep(index * interval)
            return await client.get(url(item, base))

        replies = await asyncio.gather(*(request(index) for index in range(REQUESTS)))
        assert_files(replies, count=2000)
        result = item.result(label, replies, begin)
        assert item.active == 0 and item.calls < REQUESTS
        if base == SINGLE_URL:
            assert item.peak == result['workers_used'] == 1
        else:
            assert 1 < result['workers_used'] <= 4
            assert 1 < item.peak <= result['workers_used']
        emit(result)

    async def slow():
        item = await scenario('slow-refresh', delay=35)
        begin = time.monotonic()
        first = asyncio.create_task(client.get(url(item)))
        await asyncio.wait_for(item.first_snapshot.wait(), timeout=10)
        (item.directory / 'fresh.txt').touch()
        async with asyncio.timeout(90):
            second = await client.get(url(item))
        first_reply = await first
        assert_files([first_reply])
        assert_files([second], fresh=True)
        assert 60 < time.monotonic() - begin < 85
        assert (item.calls, item.peak) == (2, 1)
        emit(item.result('slow-refresh', [first_reply, second], begin))

    try:
        await ready(client, PROXY_URL + '/openapi.json')
        await ready(client, SINGLE_URL + '/openapi.json')
        await asyncio.gather(
            *(ready(client, agent + '/openapi.json') for agent in AGENT_URLS)
        )
        await pulse('paired-burst', 50, files=20_000)
        if BASELINE:
            return
        await ready(client, MULTI_URL + '/openapi.json')
        slow_task = asyncio.create_task(slow()) if '--slow' in sys.argv else None
        try:
            await pulse('large-workspace-burst', REQUESTS, files=WORKSPACE_FILES)
            await pulse('upstream-error-recovery', 64, first_status=503)
            await rotation()
            item = await scenario('load', delay=0.5, files=WORKSPACE_FILES)
            await sustained(item, 'sustained-single-worker', SINGLE_URL, interval=0.025)
            item.calls = item.peak = 0
            item.statuses.clear()
            await sustained(item, 'four-worker-burst', MULTI_URL, interval=0)
        finally:
            if slow_task is not None:
                await slow_task
    finally:
        proxy_server.should_exit = True
        await proxy_task


async def main():
    with TemporaryDirectory(prefix='files-probe-') as tmp:
        root = Path(tmp)
        manifest = root / 'scenarios.json'
        manifest.write_text('{}')
        script_dir = str(Path(__file__).resolve().parent)
        env = {
            **os.environ,
            'FILES_PROBE_MANIFEST': str(manifest),
            'PYTHONPATH': f'/app:{script_dir}',
            'OPENHANDS_SUPPRESS_BANNER': '1',
        }
        routes = root / 'routes.yaml'
        rule = f'PathPrefix({chr(96)}/{chr(96)})'
        routes.write_text(f"""http:
  routers:
    single:
      entryPoints: [single]
      rule: {rule}
      service: single
    multi:
      entryPoints: [multi]
      rule: {rule}
      service: multi
  services:
    single:
      loadBalancer:
        servers:
          - url: http://127.0.0.1:{SINGLE_PORT}
    multi:
      loadBalancer:
        servers:
          - url: http://127.0.0.1:{MULTI_PORT}
""")
        emit(
            {
                'test_configuration': {
                    'workspace_files': WORKSPACE_FILES,
                    'burst_size': REQUESTS,
                    'sustained_requests_per_second': 40,
                    'agent_server_version': version('openhands-agent-server'),
                    'scan_timeout_seconds': getattr(
                        router, '_WORKSPACE_LIST_SCAN_TIMEOUT', None
                    ),
                    'request_timeout_seconds': getattr(
                        router, '_WORKSPACE_LIST_REQUEST_TIMEOUT', None
                    ),
                }
            }
        )
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(
                process(
                    root / 'traefik.log',
                    'traefik',
                    '--entrypoints.single.address=127.0.0.1:18793',
                    '--entrypoints.multi.address=127.0.0.1:18795',
                    f'--providers.file.filename={routes}',
                    '--log.level=ERROR',
                    cwd=root,
                    env=env,
                )
            )
            for name, port, count in [
                ('single', SINGLE_PORT, 1),
                ('multi', MULTI_PORT, 4),
            ]:
                await stack.enter_async_context(
                    process(
                        root / f'{name}.log',
                        sys.executable,
                        '-m',
                        'uvicorn',
                        'stress_probe:create_app',
                        '--factory',
                        '--host',
                        '127.0.0.1',
                        '--port',
                        str(port),
                        '--workers',
                        str(count),
                        '--log-level',
                        'critical',
                        cwd=root,
                        env=env,
                    )
                )
            for port, key in zip((18790, 18789), SESSION_KEYS, strict=True):
                agent_state = root / f'agent-{port}'
                agent_state.mkdir()
                await stack.enter_async_context(
                    process(
                        root / f'agent-{port}.log',
                        sys.executable,
                        '-m',
                        'openhands.agent_server',
                        '--host',
                        '127.0.0.1',
                        '--port',
                        str(port),
                        cwd=agent_state,
                        env={
                            **env,
                            'OH_SESSION_API_KEYS_0': key,
                            'OH_PRELOAD_TOOLS': 'false',
                            'OH_WORKSPACE_PATH': str(root / 'workspace'),
                        },
                    )
                )
            async with httpx.AsyncClient(
                trust_env=False,
                timeout=95,
                limits=httpx.Limits(max_connections=500, max_keepalive_connections=300),
            ) as client:
                await exercise(root, manifest, client)


if __name__ == '__main__':
    asyncio.run(main())
