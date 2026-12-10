"""E2E: POST /api/v1/app-conversations/{id}/send-message through a real enterprise
app-server (openhands.server.listen:app, process sandboxes) to a real agent-server.

Usage: e2e.py --tree {main,fix} --agent {167,168} --scenario NAME [--sleep N]
  --tree   ~/ent-sendmsg/{main,fix}: origin/main or this branch, each with its own venv
  --agent  sandbox agent-server: 167 = openhands-agent-server 1.67.0 (sends wait for the
           running tool call), 168 = 1.68.0 (the version enterprise pins)
Rig: Postgres + Redis containers, RUNTIME=process. Both trees carry the same one-line patch
in ProcessSandboxService._get_process_status (treat psutil sleeping as RUNNING); without it
an idle local sandbox stays STARTING.
Scenarios:
  retry          a client retrying 5xx x4 (5 s apart), no Idempotency-Key, sent
                 while a tool prints a line a second for N seconds
  retry-key      the same client, one Idempotency-Key for all attempts
  run-limit      agent-server max_concurrent_runs=1; conversation A runs a sleep,
                 the message goes to conversation B in the same sandbox
  replay         idle conversation: send with a key, resend the same key, resend
                 the same key with other text
  redis-down     Redis stopped: send with a key (must still be delivered)
"""

import argparse
import json
import os
import signal
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

ROOT = Path.home() / 'ent-sendmsg'
APP_PORT = 53000
LLM_PORT = 57000
APP = f'http://127.0.0.1:{APP_PORT}'


class StubLLM:
    """OpenAI-compatible stub: a last user message 'start-N ...' runs `sleep N`, else finish."""

    def __init__(self, log: Path | None = None):
        self.requests = 0
        self.log = log
        stub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(n) or b'{}')
                stub.requests += 1
                if stub.log:
                    with open(stub.log, 'a') as f:
                        f.write(
                            json.dumps(
                                {
                                    'path': self.path,
                                    'keys': sorted(body),
                                    'stream': body.get('stream'),
                                    'model': body.get('model'),
                                }
                            )
                            + '\n'
                        )
                msg = {'role': 'assistant', 'content': 'Title'}
                if body.get('tools'):
                    last = [m for m in body['messages'] if m['role'] != 'system'][-1]
                    text = last.get('content') or ''
                    if isinstance(text, list):
                        text = ''.join(p.get('text', '') for p in text)
                    if last['role'] == 'user' and text.startswith('start-'):
                        secs = int(text.split()[0].split('-')[1])
                        call = (
                            'terminal',
                            {
                                'command': f'for i in $(seq {secs}); do echo tick $i; sleep 1; done'
                            },
                        )
                    else:
                        call = ('finish', {'message': 'ok'})
                    msg = {
                        'role': 'assistant',
                        'content': '',
                        'tool_calls': [
                            {
                                'id': f'call_{stub.requests}',
                                'type': 'function',
                                'function': {
                                    'name': call[0],
                                    'arguments': json.dumps(call[1]),
                                },
                            }
                        ],
                    }
                if body.get('stream'):
                    base = {
                        'id': f'c{stub.requests}',
                        'object': 'chat.completion.chunk',
                        'created': int(time.time()),
                        'model': 'gpt-4o-mini',
                    }
                    delta = {'role': 'assistant', 'content': msg.get('content') or ''}
                    finish = 'stop'
                    if msg.get('tool_calls'):
                        delta['tool_calls'] = [
                            {**tc, 'index': i} for i, tc in enumerate(msg['tool_calls'])
                        ]
                        finish = 'tool_calls'
                    chunks = [
                        {
                            **base,
                            'choices': [
                                {'index': 0, 'delta': delta, 'finish_reason': None}
                            ],
                        },
                        {
                            **base,
                            'choices': [
                                {'index': 0, 'delta': {}, 'finish_reason': finish}
                            ],
                        },
                        {
                            **base,
                            'choices': [],
                            'usage': {
                                'prompt_tokens': 10,
                                'completion_tokens': 5,
                                'total_tokens': 15,
                            },
                        },
                    ]
                    out = (
                        ''.join(f'data: {json.dumps(c)}\n\n' for c in chunks)
                        + 'data: [DONE]\n\n'
                    ).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Content-Length', str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                out = json.dumps(
                    {
                        'id': f'c{stub.requests}',
                        'object': 'chat.completion',
                        'created': int(time.time()),
                        'model': 'gpt-4o-mini',
                        'choices': [
                            {'index': 0, 'message': msg, 'finish_reason': 'stop'}
                        ],
                        'usage': {
                            'prompt_tokens': 10,
                            'completion_tokens': 5,
                            'total_tokens': 15,
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.server = ThreadingHTTPServer(('127.0.0.1', LLM_PORT), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def start_app(
    tree: str, agent: str, run_dir: Path, extra_env: dict
) -> subprocess.Popen:
    agent_python = (
        ROOT / 'as167/bin/python'
        if agent == '167'
        else ROOT / tree / '.venv/bin/python'
    )
    env = {
        **os.environ,
        'DB_HOST': '127.0.0.1',
        'DB_PORT': '55432',
        'DB_NAME': 'openhands',
        'DB_USER': 'postgres',
        'DB_PASS': 'postgres',
        'REDIS_HOST': '127.0.0.1',
        'REDIS_PORT': '56379',
        'RUNTIME': 'process',
        'OH_SANDBOX_KIND': 'ProcessSandboxServiceInjector',
        'OH_SANDBOX_PYTHON_EXECUTABLE': str(agent_python),
        'OH_SANDBOX_BASE_PORT': '59000',
        'OH_SANDBOX_BASE_WORKING_DIR': str(run_dir / 'sandboxes'),
        'OH_PERSISTENCE_DIR': str(run_dir / 'persist'),
        'HOME': str(Path.home()),
        **extra_env,
    }
    env.pop('SESSION_API_KEY', None)
    (run_dir / 'sandboxes').mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            str(ROOT / tree / '.venv/bin/uvicorn'),
            'openhands.server.listen:app',
            '--host',
            '127.0.0.1',
            '--port',
            str(APP_PORT),
        ],
        cwd=ROOT / tree,
        env=env,
        stdout=open(run_dir / 'app-server.log', 'w'),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    for _ in range(240):
        try:
            if httpx.get(f'{APP}/alive', timeout=2).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        if proc.poll() is not None:
            raise RuntimeError(f'app-server exited {proc.returncode}')
        time.sleep(0.5)
    raise RuntimeError('app-server did not start')


def stop_app(proc: subprocess.Popen):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(20)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass


def configure_llm(http: httpx.Client):
    r = http.post(
        '/api/v1/settings',
        json={
            'agent_settings_diff': {
                'llm': {
                    'model': 'openai/gpt-4o-mini',
                    'base_url': f'http://127.0.0.1:{LLM_PORT}/v1',
                    'api_key': 'stub',
                }
            }
        },
    )
    r.raise_for_status()


def text_msg(text: str, run: bool = True) -> dict:
    return {'role': 'user', 'content': [{'type': 'text', 'text': text}], 'run': run}


def start_conversation(
    http: httpx.Client, text: str, sandbox_id: str | None = None
) -> dict:
    body = {'initial_message': text_msg(text)}
    if sandbox_id:
        body['sandbox_id'] = sandbox_id
    r = http.post('/api/v1/app-conversations', json=body, timeout=120)
    r.raise_for_status()
    task = r.json()
    end = time.time() + 240
    while time.time() < end:
        t = http.get(
            '/api/v1/app-conversations/start-tasks', params={'ids': task['id']}
        ).json()[0]
        if t and t['status'] == 'READY':
            conv = http.get(
                '/api/v1/app-conversations', params={'ids': t['app_conversation_id']}
            ).json()[0]
            return conv
        if t and t['status'] == 'ERROR':
            raise RuntimeError(f'start failed: {t.get("detail")}')
        time.sleep(1)
    raise RuntimeError('conversation never READY')


class Agent:
    """Read-only view of one conversation on its agent-server."""

    def __init__(self, conv: dict):
        self.url = conv['conversation_url']
        self.headers = (
            {'X-Session-API-Key': conv['session_api_key']}
            if conv.get('session_api_key')
            else {}
        )

    def events(self) -> list[dict]:
        items, page = [], None
        while True:
            params = {'limit': 100}
            if page:
                params['page_id'] = page
            r = httpx.get(
                f'{self.url}/events/search',
                params=params,
                headers=self.headers,
                timeout=30,
            )
            r.raise_for_status()
            data = r.json()
            items += data['items']
            page = data.get('next_page_id')
            if not page:
                return items

    def status(self) -> str:
        return httpx.get(self.url, headers=self.headers, timeout=30).json()[
            'execution_status'
        ]

    def wait_tool_running(self, timeout=120):
        end = time.time() + timeout
        while time.time() < end:
            kinds = [e['kind'] for e in self.events()]
            if 'ActionEvent' in kinds and 'ObservationEvent' not in kinds:
                return
            time.sleep(0.5)
        raise RuntimeError(f'tool never started: {layout(self.events())}')

    def wait_idle(self, timeout=400):
        end = time.time() + timeout
        time.sleep(2)
        while time.time() < end:
            if self.status() in ('idle', 'finished', 'error', 'stuck', 'paused'):
                return
            time.sleep(1)
        raise RuntimeError('never idle')

    def copies(self, text: str) -> int:
        n = 0
        for e in self.events():
            if e['kind'] == 'MessageEvent' and e.get('source') == 'user':
                parts = e['llm_message']['content']
                if any(p.get('text') == text for p in parts):
                    n += 1
        return n


def layout(events: list[dict]) -> list[str]:
    out = []
    for e in events:
        k = e['kind']
        if k == 'MessageEvent':
            k = f'{e["source"]}-msg({e["llm_message"]["content"][0].get("text", "")[:14]})'
        if not k.startswith('ConversationState'):
            out.append(k.replace('Event', ''))
    return out


def send(http: httpx.Client, conv_id: str, text: str, key: str | None = None) -> tuple:
    headers = {'Idempotency-Key': key} if key else {}
    t0 = time.time()
    try:
        r = http.post(
            f'/api/v1/app-conversations/{conv_id}/send-message',
            json=text_msg(text),
            headers=headers,
            timeout=900,
        )
        body = r.json()
        detail = body.get('detail') if isinstance(body, dict) else body
        if r.status_code == 200:
            detail = body.get('message')
        return (r.status_code, round(time.time() - t0, 1), detail)
    except httpx.HTTPError as e:
        return (type(e).__name__, round(time.time() - t0, 1), None)


def retrying_send(http, conv_id, text, key=None, attempts=4) -> list:
    log = []
    for attempt in range(attempts):
        status, secs, detail = send(http, conv_id, text, key)
        log.append(
            {'attempt': attempt + 1, 'status': status, 'secs': secs, 'detail': detail}
        )
        if isinstance(status, int) and status < 500:
            break
        if attempt < attempts - 1:
            time.sleep(5)
    return log


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tree', choices=['main', 'fix'], required=True)
    ap.add_argument('--agent', choices=['167', '168'], required=True)
    ap.add_argument('--scenario', required=True)
    ap.add_argument('--sleep', type=int, default=60)
    args = ap.parse_args()

    run_dir = (
        ROOT
        / 'runs'
        / f'{args.scenario}-{args.tree}-as{args.agent}-{time.strftime("%H%M%S")}'
    )
    run_dir.mkdir(parents=True)
    extra_env = {'OH_MAX_CONCURRENT_RUNS': '1'} if args.scenario == 'run-limit' else {}
    llm = StubLLM(run_dir / 'llm.log')
    app = start_app(args.tree, args.agent, run_dir, extra_env)
    result: dict = {
        'tree': args.tree,
        'agent_server': args.agent,
        'scenario': args.scenario,
    }
    http = httpx.Client(base_url=APP, timeout=60)
    try:
        configure_llm(http)
        tag = uuid.uuid4().hex[:6]
        if args.scenario in ('retry', 'retry-key'):
            conv = start_conversation(http, f'start-{args.sleep} run the sleep')
            agent = Agent(conv)
            agent.wait_tool_running()
            text = f'FOLLOWUP-{tag}'
            key = f'key-{tag}' if args.scenario == 'retry-key' else None
            t0 = time.time()
            result['attempts'] = retrying_send(http, conv['id'], text, key)
            result['client_total_secs'] = round(time.time() - t0, 1)
            agent.wait_idle()
            time.sleep(2)
            result['followup_copies_saved'] = agent.copies(text)
            result['events'] = layout(agent.events())
        elif args.scenario == 'run-limit':
            conv_b = start_conversation(http, 'hello')
            agent_b = Agent(conv_b)
            agent_b.wait_idle()
            conv_a = start_conversation(
                http,
                f'start-{args.sleep} run the sleep',
                sandbox_id=conv_b['sandbox_id'],
            )
            agent_a = Agent(conv_a)
            agent_a.wait_tool_running()
            result['same_sandbox'] = conv_a['sandbox_id'] == conv_b['sandbox_id']
            text = f'FOLLOWUP-{tag}'
            result['attempts'] = retrying_send(http, conv_b['id'], text)
            agent_a.wait_idle()
            agent_b.wait_idle()
            time.sleep(2)
            result['followup_copies_saved'] = agent_b.copies(text)
            result['events_b'] = layout(agent_b.events())
        elif args.scenario == 'replay':
            conv = start_conversation(http, 'hello')
            agent = Agent(conv)
            agent.wait_idle()
            text = f'FOLLOWUP-{tag}'
            key = f'key-{tag}'
            result['first'] = send(http, conv['id'], text, key)
            agent.wait_idle()
            result['same_key_again'] = send(http, conv['id'], text, key)
            result['same_key_other_text'] = send(http, conv['id'], text + '-other', key)
            agent.wait_idle()
            time.sleep(2)
            result['followup_copies_saved'] = agent.copies(text)
            result['other_text_copies_saved'] = agent.copies(text + '-other')
        elif args.scenario == 'redis-down':
            conv = start_conversation(http, 'hello')
            agent = Agent(conv)
            agent.wait_idle()
            subprocess.run(
                ['docker', 'stop', 'ent-sendmsg-redis'], check=True, capture_output=True
            )
            try:
                text = f'FOLLOWUP-{tag}'
                result['send_with_key'] = send(http, conv['id'], text, f'key-{tag}')
                agent.wait_idle()
                time.sleep(2)
                result['followup_copies_saved'] = agent.copies(text)
            finally:
                subprocess.run(
                    ['docker', 'start', 'ent-sendmsg-redis'],
                    check=True,
                    capture_output=True,
                )
        else:
            raise SystemExit(f'unknown scenario {args.scenario}')
        result['llm_requests'] = llm.requests
    finally:
        http.close()
        stop_app(app)
        subprocess.run(
            [
                'pkill',
                '-u',
                str(os.getuid()),
                '-f',
                f'{ROOT}/.*python -m openhands.agent_server',
            ],
            capture_output=True,
        )
        llm.server.shutdown()
    (run_dir / 'result.json').write_text(json.dumps(result, indent=1))
    print(json.dumps(result, indent=1))


if __name__ == '__main__':
    main()
