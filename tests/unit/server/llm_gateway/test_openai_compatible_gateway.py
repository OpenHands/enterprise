"""Generic OpenAI-compatible driver (no database)."""

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest

from server.llm_gateway import openai_compatible
from server.llm_gateway.contract import (
    CallContext,
    CredentialCheck,
    CustomerGatewayDenied,
    GatewayClient,
    GatewayConfigError,
    MemberCredentialMissing,
    MemberResolution,
    ProbeResult,
    SupportsCatalogue,
    SupportsCredentialCheck,
)
from server.llm_gateway.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleGatewayClient,
    parse_config,
)

ORG, USER = uuid4(), uuid4()
KEY = 'sk-member-0123456789'
RAW = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'sonnet': 'anthropic/sonnet', 'deepseek': 'deepseek/chat'},
}
RES = MemberResolution(KEY, 'fp', 1, 1, frozenset({'deepseek'}))
ENABLED_SINCE = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _driver(raw=RAW, allow_http=False):
    return OpenAICompatibleGatewayClient(
        org_id=ORG,
        gateway_id='gw',
        enabled_since=ENABLED_SINCE,
        raw_config=raw,
        allow_http=allow_http,
    )


async def _resolve(driver, model, credential=RES, org_id=ORG):
    return await driver.resolve_call_target(
        member_id=USER, org_id=org_id, model=model, ctx=CallContext('rid', credential)
    )


class _Recorder(BaseHTTPRequestHandler):
    seen: list[tuple[str, dict[str, str]]] = []

    def do_GET(self) -> None:
        self.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        self.send_response(401)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


class _AcceptsKey(_Recorder):
    """A gateway that accepts only KEY, in the Authorization or X-Api-Key header."""

    def do_GET(self) -> None:
        self.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        accepted = KEY in (
            self.headers.get('Authorization', '').removeprefix('Bearer '),
            self.headers.get('X-Api-Key'),
        )
        self.send_response(200 if accepted else 401)
        self.send_header('Content-Length', '0')
        self.end_headers()


class _Forbidden(_Recorder):
    def do_GET(self) -> None:
        self.send_response(403)
        self.send_header('Content-Length', '0')
        self.end_headers()


class _Broken(_Recorder):
    def do_GET(self) -> None:
        self.send_response(500)
        self.send_header('Content-Length', '0')
        self.end_headers()


class _NotFound(_Recorder):
    def do_GET(self) -> None:
        self.send_response(404)
        self.send_header('Content-Length', '0')
        self.end_headers()


class _Redirects(_Recorder):
    def do_GET(self) -> None:
        self.send_response(302)
        self.send_header('Location', 'https://elsewhere.example/v1/models')
        self.send_header('Content-Length', '0')
        self.end_headers()


class _Open(_Recorder):
    """A gateway whose /models needs no key: it answers 200 to anything."""

    def do_GET(self) -> None:
        self.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.end_headers()


class _KeylessAnswers(_Recorder):
    """Accepts any key; ``keyless`` is the status for a call without one, or None to
    drop the connection without answering."""

    keyless: int | None = 503

    def do_GET(self) -> None:
        if self.headers.get('Authorization'):
            status: int | None = 200
        else:
            status = self.keyless
        if status is None:
            self.close_connection = True
            return
        self.send_response(status)
        self.send_header('Content-Length', '0')
        self.end_headers()


class _HugeBody(_Recorder):
    """Promises a body far larger than memory and stalls after the first byte."""

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header('Content-Length', str(10**12))
        self.end_headers()
        self.wfile.write(b'x')
        self.wfile.flush()
        time.sleep(2)


class _DripHeaders(_Recorder):
    """Answers one byte at a time, so no single read ever times out."""

    def do_GET(self) -> None:
        try:
            for byte in b'HTTP/1.1 200 OK\r\nX-Slow: ' + b'a' * 20:
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass


@contextmanager
def _serving(handler: type[_Recorder]) -> Iterator[str]:
    _Recorder.seen = []
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}/v1'
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def gateway_server() -> Iterator[str]:
    with _serving(_Recorder) as url:
        yield url


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def test_driver_satisfies_the_core_contract_and_checks_credentials():
    driver = _driver()
    assert isinstance(driver, GatewayClient)
    assert isinstance(driver, SupportsCredentialCheck)
    assert not isinstance(driver, SupportsCatalogue)
    assert driver.delivery == 'relay'
    assert driver.config_schema() is OpenAICompatibleConfig


async def test_call_target_built_from_config_and_member_key():
    target = await _resolve(_driver(), 'deepseek')
    assert target.url == 'https://gw.customer.example/v1/chat/completions'
    assert target.upstream_model == 'deepseek/chat'
    assert target.headers == {'Authorization': f'Bearer {KEY}'}
    assert target.credential == KEY
    assert target.capabilities == {'stream', 'tools'}
    assert KEY not in repr(target)


async def test_custom_credential_header_carries_the_raw_key():
    driver = _driver({**RAW, 'credential_header': 'X-Api-Key'})
    assert (await _resolve(driver, 'deepseek')).headers == {'x-api-key': KEY}


async def test_call_for_another_org_denied_before_any_credential_is_needed():
    with pytest.raises(CustomerGatewayDenied, match='org_mismatch'):
        await _resolve(_driver(), 'deepseek', credential=None, org_id=uuid4())


async def test_model_outside_catalog_denied_before_any_credential_is_needed():
    with pytest.raises(CustomerGatewayDenied, match='model_not_in_catalog'):
        await _resolve(_driver(), 'gpt-unknown', credential=None)


async def test_catalog_model_not_granted_to_member_denied():
    with pytest.raises(CustomerGatewayDenied, match='model_not_permitted'):
        await _resolve(_driver(), 'sonnet')


async def test_call_for_another_org_denied():
    with pytest.raises(CustomerGatewayDenied, match='org_mismatch'):
        await _driver().resolve_call_target(
            member_id=USER,
            org_id=uuid4(),
            model='deepseek',
            ctx=CallContext('rid', RES),
        )


async def test_missing_member_credential_never_falls_back():
    with pytest.raises(MemberCredentialMissing) as exc:
        await _resolve(_driver(), 'deepseek', credential=None)
    assert exc.value.reason == 'no_credential'


async def test_bad_stored_config_fails_on_use_not_on_lookup():
    driver = _driver({**RAW, 'base_url': 'http://gw.customer.example/v1'})
    assert driver.gateway_id == 'gw'
    with pytest.raises(GatewayConfigError, match='https'):
        await _resolve(driver, 'deepseek')
    allowed = _driver({**RAW, 'base_url': 'http://gw:4000/v1'}, allow_http=True)
    assert (
        await _resolve(allowed, 'deepseek')
    ).url == 'http://gw:4000/v1/chat/completions'


def test_parse_config_keeps_known_fields_and_ignores_unknown_ones():
    config = parse_config({**RAW, 'note': 'pilot', 'capabilities': ['stream']})
    assert config.kind == 'openai_compatible'
    assert config.capabilities == {'stream'}
    with pytest.raises(GatewayConfigError):
        parse_config(['not', 'an', 'object'])


# Outcomes of the former ``parse_profile`` for each sample, recorded before it was
# removed: rows copied from customer_gateway_org_config must load unchanged.
@pytest.mark.parametrize(
    'raw,legacy_accepted',
    [
        (RAW, True),
        ({**RAW, 'base_url': 'https://gw.example'}, True),
        ({**RAW, 'base_url': 'http://gw.example/v1'}, False),
        ({**RAW, 'base_url': 'https://user:pw@gw.example/v1'}, False),
        ({**RAW, 'base_url': 'https://gw.example/v1?x=1'}, False),
        ({**RAW, 'base_url': 'https://gw.example/v1#frag'}, False),
        ({**RAW, 'base_url': 'https:///v1'}, False),
        ({**RAW, 'base_url': 'https://gw.example:8443/v1'}, True),
        ({**RAW, 'base_url': 'https://gw.example:abc/v1'}, False),
        ({**RAW, 'base_url': 'https://gw.example:99999/v1'}, False),
        ({'models': RAW['models']}, False),
        ({**RAW, 'protocol': 'openai_chat_completions'}, True),
        ({**RAW, 'protocol': 'anthropic_messages'}, False),
        ({**RAW, 'credential_header': 'X-Api-Key'}, True),
        ({**RAW, 'credential_header': 'Cookie'}, False),
        ({**RAW, 'credential_header': 'bad header'}, False),
        ({**RAW, 'credential_header': 'x-api-kéy'}, False),
        ({**RAW, 'capabilities': ['tools']}, True),
        ({**RAW, 'capabilities': ['vision']}, False),
        ({**RAW, 'models': {}}, False),
        ({**RAW, 'models': {'a': ''}}, False),
        ({**RAW, 'models': {'a': 1}}, False),
        ({**RAW, 'default_alias': 'deepseek'}, True),
        ({**RAW, 'default_alias': 'missing'}, False),
        ({**RAW, 'default_alias': ''}, False),
    ],
)
def test_config_accepts_exactly_what_the_legacy_profile_accepted(raw, legacy_accepted):
    if not legacy_accepted:
        with pytest.raises(GatewayConfigError):
            parse_config(raw)
        return
    config = parse_config(raw)
    assert (config.base_url, config.models) == (raw['base_url'], raw['models'])
    assert (
        config.credential_header
        == raw.get('credential_header', 'authorization').lower()
    )
    assert config.capabilities == set(raw.get('capabilities', ['stream', 'tools']))
    assert config.default_alias == raw.get('default_alias')


def test_strict_parsing_names_unknown_fields_and_lenient_parsing_ignores_them():
    raw = {**RAW, 'defualt_alias': 'sonnet', 'api_key': 'sk-pasted'}
    with pytest.raises(GatewayConfigError) as exc:
        parse_config(raw, strict=True)
    assert "unknown fields: ['api_key', 'defualt_alias']" in str(exc.value)
    assert 'sk-pasted' not in str(exc.value)
    assert parse_config(raw).default_alias is None


async def test_probe_reports_reachable_on_a_401_and_sends_no_key(
    gateway_server,
):
    driver = _driver({**RAW, 'base_url': gateway_server}, allow_http=True)
    result = await driver.probe()
    assert result.ok and result.detail == 'HTTP 401'
    [(path, headers)] = _Recorder.seen
    assert path == '/v1/models'
    assert 'authorization' not in headers


WRONG_PATH = ProbeResult(
    ok=False,
    detail='base_url answered HTTP 404 for /models; check its path (for example /v1)',
)


@pytest.mark.parametrize(
    ('handler', 'detail'),
    [
        (_NotFound, WRONG_PATH.detail),
        (
            _Redirects,
            'base_url answered HTTP 302 for /models, a redirect; the relay does '
            'not follow redirects, so use the final URL',
        ),
        (
            _Broken,
            'the gateway answered HTTP 500 for /models; it is up but failing',
        ),
    ],
)
async def test_probe_refuses_an_answer_the_relay_cannot_use(handler, detail):
    with _serving(handler) as url:
        result = await _driver({**RAW, 'base_url': url}, allow_http=True).probe()
    assert result == ProbeResult(ok=False, detail=detail)


async def test_probe_counts_a_403_without_a_key_as_reachable():
    with _serving(_Forbidden) as url:
        result = await _driver({**RAW, 'base_url': url}, allow_http=True).probe()
    assert result == ProbeResult(ok=True, detail='HTTP 403')


async def test_probe_reports_unreachable_without_raising():
    raw = {**RAW, 'base_url': f'http://127.0.0.1:{_closed_port()}/v1'}
    result = await _driver(raw, allow_http=True).probe()
    assert result == ProbeResult(ok=False, detail='unreachable')


async def test_probe_reports_a_bad_config_without_raising():
    result = await _driver({**RAW, 'base_url': 'http://gw.example/v1'}).probe()
    assert not result.ok
    assert result.detail is not None and 'https' in result.detail


@pytest.mark.parametrize('allow_http', [False, True])
@pytest.mark.parametrize(
    'base_url',
    [
        'https://gw\x7f.example/v1',  # httpx.InvalidURL
        'https://xn--a.example/v1',  # IDNA UnicodeError
    ],
)
async def test_probe_never_raises_on_a_host_httpx_rejects(base_url, allow_http):
    result = await _driver({**RAW, 'base_url': base_url}, allow_http).probe()
    assert result == ProbeResult(ok=False, detail='unreachable')


@pytest.mark.parametrize(
    'host',
    [
        '127.0.0.1',
        'localhost',
        '[::1]',
        '[::ffff:127.0.0.1]',
        '169.254.169.254',
        '0.0.0.0',
        '224.0.0.1',
    ],
)
async def test_probe_refuses_internal_targets(host):
    result = await _driver({**RAW, 'base_url': f'https://{host}/v1'}).probe()
    assert result == ProbeResult(
        ok=False, detail='base_url resolves to an internal address'
    )


async def test_probe_does_not_read_the_body(monkeypatch):
    monkeypatch.setattr(openai_compatible, 'PROBE_TIMEOUT_S', 1.0)
    with _serving(_HugeBody) as url:
        result = await _driver({**RAW, 'base_url': url}, allow_http=True).probe()
    assert result == ProbeResult(ok=True, detail='HTTP 200')


async def test_probe_deadline_bounds_a_slow_drip(monkeypatch):
    monkeypatch.setattr(openai_compatible, 'PROBE_TIMEOUT_S', 0.5)
    with _serving(_DripHeaders) as url:
        started = time.monotonic()
        result = await _driver({**RAW, 'base_url': url}, allow_http=True).probe()
        elapsed = time.monotonic() - started
    assert result == ProbeResult(ok=False, detail='unreachable')
    assert elapsed < 1.5


@pytest.mark.parametrize(
    ('header', 'expected'),
    [('authorization', f'Bearer {KEY}'), ('x-api-key', KEY)],
)
async def test_check_credential_accepts_a_key_the_gateway_accepts(header, expected):
    with _serving(_AcceptsKey) as url:
        raw = {**RAW, 'base_url': url, 'credential_header': header}
        result = await _driver(raw, allow_http=True).check_credential(KEY)
    assert result == CredentialCheck(ok=True, detail='HTTP 200', verified=True)
    [(path, headers), (keyless_path, keyless)] = _Recorder.seen
    assert path == keyless_path == '/v1/models'
    assert headers[header] == expected
    assert header not in keyless


async def test_check_credential_cannot_verify_a_key_when_models_is_open():
    with _serving(_Open) as url:
        driver = _driver({**RAW, 'base_url': url}, allow_http=True)
        result = await driver.check_credential('total-garbage')
    assert result == CredentialCheck(
        ok=True,
        detail=(
            'HTTP 200, but /models also answers without a key, '
            'so the key could not be checked'
        ),
        verified=False,
    )


@pytest.mark.parametrize(
    ('keyless', 'verified', 'detail'),
    [
        (401, True, 'HTTP 200'),
        (403, True, 'HTTP 200'),
        (
            429,
            False,
            'HTTP 200, but /models answered HTTP 429 without a key, '
            'so the key could not be checked',
        ),
        (
            500,
            False,
            'HTTP 200, but /models answered HTTP 500 without a key, '
            'so the key could not be checked',
        ),
        (
            503,
            False,
            'HTTP 200, but /models answered HTTP 503 without a key, '
            'so the key could not be checked',
        ),
        (
            None,
            False,
            'HTTP 200, but /models without a key was unreachable, '
            'so the key could not be checked',
        ),
    ],
    ids=['401', '403', '429', '500', '503', 'dropped'],
)
async def test_check_credential_verifies_only_when_a_keyless_call_is_refused(
    monkeypatch, keyless, verified, detail
):
    """A 2xx for the key vouches for it only if the gateway refuses a call without
    one. A failure of that second call says nothing, so the key stays unverified."""
    monkeypatch.setattr(_KeylessAnswers, 'keyless', keyless)
    with _serving(_KeylessAnswers) as url:
        driver = _driver({**RAW, 'base_url': url}, allow_http=True)
        result = await driver.check_credential('total-garbage')
    assert result == CredentialCheck(ok=True, detail=detail, verified=verified)


async def test_check_credential_refuses_a_key_the_gateway_refuses():
    with _serving(_AcceptsKey) as url:
        driver = _driver({**RAW, 'base_url': url}, allow_http=True)
        result = await driver.check_credential('sk-wrong')
    assert result == CredentialCheck(
        ok=False, detail='the gateway refused the key (HTTP 401)', verified=False
    )


@pytest.mark.parametrize(
    ('handler', 'detail'),
    [
        (_Forbidden, 'the gateway refused the key (HTTP 403)'),
        (_Broken, 'the gateway answered HTTP 500 for /models; it is up but failing'),
        (_NotFound, WRONG_PATH.detail),
    ],
)
async def test_check_credential_refuses_any_answer_but_success(handler, detail):
    with _serving(handler) as url:
        driver = _driver({**RAW, 'base_url': url}, allow_http=True)
        result = await driver.check_credential(KEY)
    assert result == CredentialCheck(ok=False, detail=detail, verified=False)


async def test_check_credential_reports_unreachable_without_raising():
    raw = {**RAW, 'base_url': f'http://127.0.0.1:{_closed_port()}/v1'}
    result = await _driver(raw, allow_http=True).check_credential(KEY)
    assert result == CredentialCheck(ok=False, detail='unreachable', verified=False)


async def test_check_credential_never_sends_a_key_to_an_internal_target():
    result = await _driver(
        {**RAW, 'base_url': 'https://169.254.169.254/v1'}
    ).check_credential(KEY)
    assert result == CredentialCheck(
        ok=False, detail='base_url resolves to an internal address', verified=False
    )


async def test_check_credential_reports_a_bad_config_without_raising():
    result = await _driver(
        {**RAW, 'base_url': 'http://gw.example/v1'}
    ).check_credential(KEY)
    assert not result.ok
    assert result.detail is not None and 'https' in result.detail
