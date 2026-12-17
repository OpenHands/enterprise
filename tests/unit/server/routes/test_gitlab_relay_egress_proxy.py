"""The relay's final Git forward through an explicit egress proxy
(``GIT_EGRESS_PROXY_URL``, ``server.git_egress_proxy``).

End-to-end tests run over real local sockets: a minimal ``CONNECT`` proxy
that, like Iron Proxy in MITM mode, hands the tunnel to a TLS endpoint whose
certificate is signed by the proxy's own CA. The relay's other seams (lease,
pod identity, token, project lookup) are the ones ``test_gitlab_relay`` uses.
"""

import asyncio
import base64
import logging
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from server import git_egress_proxy
from server.git_egress_proxy import (
    GitEgressProxyMisconfigured,
    build_git_egress_client,
    git_egress_client,
    git_egress_proxy_settings,
)
from server.routes import gitlab_relay
from tests.unit.server.routes import test_gitlab_relay as base
from tests.unit.server.routes.test_gitlab_relay import (
    LEASE,
    PREFIX,
    PROJECT_PATH,
    TOKEN,
    _basic,
    _client,
    _discover,
    _lease,
)

# The relay seams of the base suite, shared as fixtures.
org_gate = base.org_gate
relay_env = base.relay_env
seams = base.seams

GITLAB_HOST = 'gitlab.example.com'
TIMEOUT = httpx.Timeout(5.0)


# --- certificates -------------------------------------------------------------


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _ca(common_name: str):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(_name(common_name))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
        )
        .sign(key, hashes.SHA256())
    )
    return key, cert


def _leaf(ca_key, ca_cert, host: str):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(host))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


def _pem(cert) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


@pytest.fixture(scope='module')
def pki(tmp_path_factory):
    """The egress proxy's CA, the leaves it would mint for GitLab and GitHub,
    and a leaf from an unrelated CA."""
    directory = tmp_path_factory.mktemp('egress-pki')
    ca_key, ca_cert = _ca('egress proxy test CA')
    rogue_key, rogue_cert = _ca('unrelated test CA')

    def server_files(name, issuer_key, issuer_cert, host=GITLAB_HOST):
        key, cert = _leaf(issuer_key, issuer_cert, host)
        cert_file = directory / f'{name}.crt'
        key_file = directory / f'{name}.key'
        cert_file.write_bytes(_pem(cert))
        key_file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        return str(cert_file), str(key_file)

    bundle = directory / 'egress-ca.pem'
    bundle.write_bytes(_pem(ca_cert))
    return SimpleNamespace(
        bundle=str(bundle),
        trusted=server_files('trusted', ca_key, ca_cert),
        github=server_files('github', ca_key, ca_cert, host='github.com'),
        untrusted=server_files('untrusted', rogue_key, rogue_cert),
    )


# --- a local Iron-like CONNECT proxy and the TLS endpoint behind it ----------


async def _read_head(reader: asyncio.StreamReader) -> tuple[str, dict[str, str]]:
    head = await reader.readuntil(b'\r\n\r\n')
    line, *fields = head.decode('latin-1').split('\r\n')
    headers = {}
    for field in fields:
        if field:
            name, _, value = field.partition(':')
            headers[name.strip().lower()] = value.strip()
    return line, headers


async def _read_body(reader: asyncio.StreamReader, headers: dict[str, str]) -> bytes:
    if headers.get('transfer-encoding', '').lower() == 'chunked':
        body = bytearray()
        while True:
            size = int((await reader.readline()).split(b';')[0], 16)
            chunk = await reader.readexactly(size + 2)
            if size == 0:
                return bytes(body)
            body.extend(chunk[:-2])
    return await reader.readexactly(int(headers.get('content-length', '0')))


class TLSProvider:
    """The far side of the tunnel: answers one Git request per connection."""

    def __init__(
        self, cert_files: tuple[str, str], body: bytes, status: str = '200 OK'
    ):
        self.context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        self.context.load_cert_chain(*cert_files)
        self.body = body
        self.status = status
        self.requests: list[SimpleNamespace] = []

    async def handle(self, reader, writer) -> None:
        try:
            line, headers = await _read_head(reader)
            body = await _read_body(reader, headers)
            self.requests.append(SimpleNamespace(line=line, headers=headers, body=body))
            middle = len(self.body) // 2
            writer.write(
                f'HTTP/1.1 {self.status}\r\n'.encode()
                + b'WWW-Authenticate: Basic realm="upstream"\r\n'
                b'Content-Type: application/x-git-upload-pack-advertisement\r\n'
                b'Set-Cookie: gitlab_session=x\r\n'
                + f'Content-Length: {len(self.body)}\r\n'.encode()
                + b'Connection: close\r\n\r\n'
                + self.body[:middle]
            )
            await writer.drain()
            writer.write(self.body[middle:])
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError):
            pass
        finally:
            writer.close()


async def _pipe(reader, writer) -> None:
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


class ConnectProxy:
    """An explicit ``CONNECT`` proxy that ends every tunnel at the given TLS
    endpoint, as an intercepting egress proxy does."""

    def __init__(self, provider: TLSProvider, provider_port: int, refuse=False):
        self.provider = provider
        self.provider_port = provider_port
        self.refuse = refuse
        self.connects: list[SimpleNamespace] = []

    async def handle(self, reader, writer) -> None:
        try:
            line, headers = await _read_head(reader)
            self.connects.append(SimpleNamespace(line=line, headers=headers))
            if self.refuse or not line.startswith('CONNECT '):
                writer.write(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n')
                await writer.drain()
                writer.close()
                return
            far_reader, far_writer = await asyncio.open_connection(
                '127.0.0.1', self.provider_port
            )
            writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            await writer.drain()
            await asyncio.gather(_pipe(reader, far_writer), _pipe(far_reader, writer))
        except (ConnectionError, asyncio.IncompleteReadError):
            writer.close()


@pytest.fixture
async def egress(pki, monkeypatch, seams):
    """Starts the proxy with the trusted endpoint and points the relay at it.

    The ambient proxy environment points elsewhere and must be ignored.
    """
    servers = []

    async def start(
        cert_files=None,
        body=b'001e# service=git-upload-pack\n0000',
        refuse=False,
        status='200 OK',
    ):
        provider = TLSProvider(cert_files or pki.trusted, body, status)
        far = await asyncio.start_server(
            provider.handle, '127.0.0.1', 0, ssl=provider.context
        )
        servers.append(far)
        proxy = ConnectProxy(provider, far.sockets[0].getsockname()[1], refuse=refuse)
        server = await asyncio.start_server(proxy.handle, '127.0.0.1', 0)
        servers.append(server)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv('GIT_EGRESS_PROXY_URL', f'http://127.0.0.1:{port}')
        monkeypatch.setenv('GIT_EGRESS_PROXY_CA_BUNDLE', pki.bundle)
        return proxy

    for name in ('HTTPS_PROXY', 'https_proxy', 'ALL_PROXY', 'all_proxy'):
        monkeypatch.setenv(name, 'http://127.0.0.1:9')
    monkeypatch.setenv('NO_PROXY', f'{GITLAB_HOST},github.com')
    yield start
    await git_egress_proxy.aclose_git_egress_clients()
    for server in servers:
        server.close()
        await server.wait_closed()


@pytest.fixture(autouse=True)
def _no_egress_by_default(monkeypatch):
    monkeypatch.delenv('GIT_EGRESS_PROXY_URL', raising=False)
    monkeypatch.delenv('GIT_EGRESS_PROXY_CA_BUNDLE', raising=False)


# --- settings -----------------------------------------------------------------


def test_without_a_setting_there_is_no_egress_proxy():
    assert git_egress_proxy_settings() is None
    assert git_egress_client(TIMEOUT) is None


def test_a_valid_setting_is_normalized(monkeypatch):
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', ' http://iron.lab.invalid:8080/ ')
    settings = git_egress_proxy_settings()
    assert settings is not None
    assert settings.proxy_url == 'http://iron.lab.invalid:8080'
    assert settings.ca_bundle is None


@pytest.mark.parametrize(
    'url',
    [
        'https://iron.lab.invalid:8080',
        'socks5://iron.lab.invalid:1080',
        'iron.lab.invalid:8080',
        'http://iron.lab.invalid',
        'http://user:secret-value@iron.lab.invalid:8080',
        'http://iron.lab.invalid:8080/path',
        'http://iron.lab.invalid:8080?route=x',
        'http://iron.lab.invalid:8080#x',
        'http://iron.lab.invalid:notaport',
        'http://:8080',
    ],
)
def test_an_unusable_proxy_url_is_refused_without_echoing_it(monkeypatch, url):
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', url)
    with pytest.raises(GitEgressProxyMisconfigured) as error:
        git_egress_proxy_settings()
    assert str(error.value) == 'proxy_url'


@pytest.mark.parametrize('blank', ['', '   '])
def test_a_present_but_blank_proxy_url_is_refused(monkeypatch, blank):
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', blank)
    with pytest.raises(GitEgressProxyMisconfigured):
        git_egress_proxy_settings()


def test_a_present_but_blank_trust_bundle_is_refused(monkeypatch):
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', 'http://iron.lab.invalid:8080')
    monkeypatch.setenv('GIT_EGRESS_PROXY_CA_BUNDLE', ' ')
    with pytest.raises(GitEgressProxyMisconfigured):
        git_egress_proxy_settings()


def test_a_trust_bundle_without_a_proxy_is_refused(monkeypatch, pki):
    monkeypatch.setenv('GIT_EGRESS_PROXY_CA_BUNDLE', pki.bundle)
    with pytest.raises(GitEgressProxyMisconfigured):
        git_egress_proxy_settings()


@pytest.mark.parametrize('kind', ['relative', 'missing', 'not_pem', 'empty'])
def test_an_unusable_trust_bundle_is_refused(monkeypatch, tmp_path, kind):
    path = {
        'relative': 'egress-ca.pem',
        'missing': str(tmp_path / 'absent.pem'),
        'not_pem': str(tmp_path / 'garbage.pem'),
        'empty': str(tmp_path / 'empty.pem'),
    }[kind]
    (tmp_path / 'garbage.pem').write_text('not a certificate')
    (tmp_path / 'empty.pem').write_text('')
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', 'http://iron.lab.invalid:8080')
    monkeypatch.setenv('GIT_EGRESS_PROXY_CA_BUNDLE', path)
    with pytest.raises(GitEgressProxyMisconfigured):
        git_egress_client(TIMEOUT)


def test_default_tls_trust_does_not_import_the_relay_environment(pki, monkeypatch):
    monkeypatch.setenv('SSL_CERT_FILE', pki.bundle)
    monkeypatch.setenv('SSL_CERT_DIR', str(Path(pki.bundle).parent))
    context = git_egress_proxy._tls_context(None)

    assert context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED
    expected = ssl.PEM_cert_to_DER_cert(Path(pki.bundle).read_text())
    assert expected not in context.get_ca_certs(binary_form=True)
    assert expected in git_egress_proxy._tls_context(pki.bundle).get_ca_certs(
        binary_form=True
    )


def test_the_egress_client_is_explicit_verified_and_ignores_the_environment(
    monkeypatch, pki
):
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', 'http://iron.lab.invalid:8080')
    monkeypatch.setenv('GIT_EGRESS_PROXY_CA_BUNDLE', pki.bundle)
    settings = git_egress_proxy_settings()
    with patch.object(git_egress_proxy.httpx, 'AsyncClient') as client_type:
        build_git_egress_client(settings, TIMEOUT)

    kwargs = client_type.call_args.kwargs
    assert kwargs['trust_env'] is False
    assert kwargs['follow_redirects'] is False
    assert str(kwargs['proxy'].url) == 'http://iron.lab.invalid:8080'
    context = kwargs['verify']
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    # Exactly the dedicated bundle: no system roots alongside it.
    [ca] = context.get_ca_certs()
    assert ca['subject'] == ((('commonName', 'egress proxy test CA'),),)


# --- the relay ---------------------------------------------------------------


async def test_without_a_setting_the_relay_forwards_as_before(seams):
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 200
    assert len(seams.upstream.requests) == 1
    assert not git_egress_proxy._clients


async def test_a_misconfigured_egress_proxy_refuses_before_any_token(
    seams, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', 'https://user:pw@iron.lab.invalid')
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 503
    seams.token.assert_not_awaited()
    seams.revalidate.assert_not_awaited()
    assert seams.upstream.requests == []
    assert 'iron.lab.invalid' not in caplog.text
    assert 'egress_proxy_misconfigured' in [
        getattr(record, 'reason', None) for record in caplog.records
    ]


async def test_a_blank_proxy_url_refuses_rather_than_going_direct(seams, monkeypatch):
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', '')
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 503
    seams.token.assert_not_awaited()
    assert seams.upstream.requests == []


def test_a_provider_not_wired_keeps_the_upstream_client(seams, monkeypatch):
    # Even a misconfigured egress setting is not read for it.
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', '')
    client = gitlab_relay._get_forward_client('unknown', GITLAB_HOST)
    assert client is gitlab_relay._upstream_client


async def test_gitlab_uses_the_egress_client_when_configured(egress):
    await egress()
    client = gitlab_relay._get_forward_client('gitlab', GITLAB_HOST)
    assert client is not gitlab_relay._upstream_client
    assert client is git_egress_client(TIMEOUT)


async def test_discovery_goes_through_connect_with_verified_tls(seams, egress, caplog):
    caplog.set_level(logging.DEBUG)
    proxy = await egress()
    async with _client() as client:
        response = await _discover(
            client,
            headers={
                # Routing hints from the sandbox are never honored or passed on.
                'Proxy-Authorization': 'Basic c2FuZGJveDp4',
                'Proxy-Connection': 'keep-alive',
                'X-Git-Egress-Proxy': 'http://elsewhere.invalid:1',
            },
        )

    assert response.status_code == 200
    assert response.content == b'001e# service=git-upload-pack\n0000'
    assert 'set-cookie' not in response.headers
    # The provider was reached only through the explicit tunnel.
    assert seams.upstream.requests == []
    [connect] = proxy.connects
    assert connect.line == f'CONNECT {GITLAB_HOST}:443 HTTP/1.1'
    assert 'proxy-authorization' not in connect.headers
    assert 'authorization' not in connect.headers
    assert TOKEN not in str(connect.headers)
    assert LEASE not in str(connect.headers)
    [inner] = proxy.provider.requests
    assert inner.line == (
        f'GET /{PROJECT_PATH}.git/info/refs?service=git-upload-pack HTTP/1.1'
    )
    assert inner.headers['host'] == GITLAB_HOST
    expected = base64.b64encode(f'oauth2:{TOKEN}'.encode()).decode()
    assert inner.headers['authorization'] == f'Basic {expected}'
    for name in ('proxy-authorization', 'proxy-connection', 'x-git-egress-proxy'):
        assert name not in inner.headers
    assert TOKEN not in caplog.text
    assert '127.0.0.1' not in caplog.text


async def test_a_push_body_streams_through_the_tunnel(seams, egress):
    proxy = await egress(body=b'000eunpack ok\n0000')
    body = b'0000PACK' + bytes(range(256)) * 8192  # 2 MiB, past any buffer cap
    async with _client() as client:
        response = await client.post(
            f'{PREFIX}/git-receive-pack',
            content=body,
            headers={
                **_basic(),
                'content-type': 'application/x-git-receive-pack-request',
            },
        )

    assert response.status_code == 200
    assert response.content == b'000eunpack ok\n0000'
    [inner] = proxy.provider.requests
    assert inner.line == f'POST /{PROJECT_PATH}.git/git-receive-pack HTTP/1.1'
    assert inner.body == body
    assert seams.upstream.requests == []


async def test_a_certificate_outside_the_dedicated_bundle_is_refused(
    seams, egress, pki
):
    proxy = await egress(cert_files=pki.untrusted)
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 502
    assert proxy.provider.requests == []
    assert seams.upstream.requests == []


async def test_an_unreachable_egress_proxy_fails_closed(seams, monkeypatch):
    listener = await asyncio.start_server(lambda r, w: None, '127.0.0.1', 0)
    port = listener.sockets[0].getsockname()[1]
    listener.close()
    await listener.wait_closed()
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', f'http://127.0.0.1:{port}')
    try:
        async with _client() as client:
            response = await _discover(client)
    finally:
        await git_egress_proxy.aclose_git_egress_clients()

    assert response.status_code == 502
    # No direct (or ambient-proxy) fallback.
    assert seams.upstream.requests == []


async def test_a_refused_tunnel_fails_closed(seams, egress):
    proxy = await egress(refuse=True)
    async with _client() as client:
        response = await client.post(
            f'{PREFIX}/git-receive-pack',
            content=b'0000',
            headers={
                **_basic(),
                'content-type': 'application/x-git-receive-pack-request',
            },
        )

    assert response.status_code == 502
    assert len(proxy.connects) == 1
    assert proxy.provider.requests == []
    assert seams.upstream.requests == []


async def test_the_project_lookup_stays_on_the_app_side_client(egress, monkeypatch):
    proxy = await egress()
    seen = []

    async def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        gitlab_relay,
        '_upstream_client',
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await gitlab_relay._fetch_project(_lease(), TOKEN)

    assert [str(r.url) for r in seen] == [f'https://{GITLAB_HOST}/api/v4/projects/42']
    assert proxy.connects == []


async def test_listener_shutdown_closes_the_egress_clients(egress):
    await egress()
    client = git_egress_client(TIMEOUT)
    assert client is not None

    await gitlab_relay.aclose_upstream_client()

    assert client.is_closed
    assert not git_egress_proxy._clients
