"""Generic OpenAI-compatible driver (no database)."""

import socket
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest

from server.llm_gateway.contract import (
    CallContext,
    GatewayClient,
    GatewayConfigError,
    MemberCredentialMissing,
    SupportsCatalogue,
)
from server.llm_gateway.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleGatewayClient,
    parse_config,
)
from storage.customer_gateway_store import CustomerGatewayDenied, MemberResolution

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


async def _resolve(driver, model, credential=RES):
    return await driver.resolve_call_target(
        member_id=USER, org_id=ORG, model=model, ctx=CallContext('rid', credential)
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


@pytest.fixture
def gateway_server() -> Iterator[str]:
    _Recorder.seen = []
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}/v1'
    finally:
        server.shutdown()
        server.server_close()


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def test_driver_satisfies_the_core_contract_only():
    driver = _driver()
    assert isinstance(driver, GatewayClient)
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
        ({'models': RAW['models']}, False),
        ({**RAW, 'protocol': 'openai_chat_completions'}, True),
        ({**RAW, 'protocol': 'anthropic_messages'}, False),
        ({**RAW, 'credential_header': 'X-Api-Key'}, True),
        ({**RAW, 'credential_header': 'Cookie'}, False),
        ({**RAW, 'credential_header': 'bad header'}, False),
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


async def test_probe_reports_reachable_on_any_http_answer_and_sends_no_key(
    gateway_server,
):
    driver = _driver({**RAW, 'base_url': gateway_server}, allow_http=True)
    result = await driver.probe()
    assert result.ok and result.detail == 'HTTP 401'
    [(path, headers)] = _Recorder.seen
    assert path == '/v1/models'
    assert 'authorization' not in headers


async def test_probe_reports_unreachable_without_raising():
    raw = {**RAW, 'base_url': f'http://127.0.0.1:{_closed_port()}/v1'}
    result = await _driver(raw, allow_http=True).probe()
    assert not result.ok and result.detail == 'unreachable: ConnectError'


async def test_probe_reports_a_bad_config_without_raising():
    result = await _driver({**RAW, 'base_url': 'http://gw.example/v1'}).probe()
    assert not result.ok
    assert result.detail is not None and 'https' in result.detail
