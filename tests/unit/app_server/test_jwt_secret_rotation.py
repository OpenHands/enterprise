from base64 import b64decode, b64encode
from hashlib import sha256
from secrets import token_urlsafe
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.app_server.services.jwt_service import JwtAudience, JwtService
from openhands.app_server.utils.encryption_key import (
    EncryptionKey,
    get_default_encryption_keys,
)
from server.routes import github_proxy
from storage import encrypt_utils

AUDIENCE = JwtAudience.SESSION


@pytest.fixture
def rotation(monkeypatch, tmp_path):
    keys = [token_urlsafe(48) for _ in range(3)]

    def service(primary, fallbacks=(), recovery=()):
        monkeypatch.setenv('JWT_SECRET', primary)
        monkeypatch.setenv('JWT_SECRET_FALLBACKS', ','.join(fallbacks))
        monkeypatch.setenv('JWT_SECRET_RECOVERY_KEYS', ','.join(recovery))
        return JwtService(get_default_encryption_keys(tmp_path))

    old, new, recovery = keys
    return (
        service(old),
        service(recovery),
        service(new, (old, new, old), (recovery,)),
    )


def test_rotated_service_reads_ciphertext_but_only_writes_under_the_primary(rotation):
    old, recovery, promoted = rotation

    assert len(promoted.key_ids) == 3
    assert promoted.decrypt_value(old.encrypt_value('old')) == 'old'
    assert promoted.decrypt_value(recovery.encrypt_value('recovery')) == 'recovery'
    current = promoted.encrypt_value('current')
    assert promoted.decrypt_value(current) == 'current'
    with pytest.raises(ValueError):
        old.decrypt_value(current)
    for service in (old, recovery):
        with pytest.raises(ValueError):
            promoted.create_jws_token(
                {}, key_id=service.default_key_id, audience=AUDIENCE
            )
        with pytest.raises(ValueError):
            promoted.create_jwe_token({}, key_id=service.default_key_id)


@pytest.mark.parametrize('include_kid', [True, False])
def test_promoted_service_verifies_fallback_but_excludes_recovery(
    rotation, include_kid
):
    old, recovery, promoted = rotation
    for service, verify_allowed in ((old, True), (recovery, False)):
        key_id = service.default_key_id
        header = {'kid': key_id} if include_kid else {}
        synthetic_token = jwt.encode(
            {'aud': AUDIENCE.value, 'sub': 'test-user'},
            service.get_key(key_id).key.get_secret_value(),
            algorithm='HS256',
            headers=header,
        )
        if verify_allowed:
            assert (
                promoted.verify_jws_token(synthetic_token, audience=AUDIENCE)['sub']
                == 'test-user'
            )
        else:
            with pytest.raises((ValueError, jwt.InvalidTokenError)):
                promoted.verify_jws_token(synthetic_token, audience=AUDIENCE)


def test_legacy_fernet_reads_all_keys_and_uses_new_primary_on_write(
    monkeypatch, rotation
):
    old, recovery, promoted = rotation

    def fernet(service):
        secret = service.get_key(service.default_key_id).key.get_secret_value()
        return Fernet(b64encode(sha256(secret.encode()).digest()))

    monkeypatch.setattr(encrypt_utils, '_jwt_service', promoted)
    monkeypatch.setattr(encrypt_utils, '_fernet', None)
    for service in (old, recovery):
        ciphertext = b64encode(fernet(service).encrypt(b'saved')).decode()
        assert encrypt_utils.decrypt_legacy_value(ciphertext) == 'saved'
        assert promoted.decrypt_value(ciphertext) == 'saved'

    current = encrypt_utils.encrypt_legacy_value('current')
    assert fernet(promoted).decrypt(b64decode(current)) == b'current'


def test_github_proxy_can_finish_login_started_before_promotion(monkeypatch, rotation):
    old, _, promoted = rotation
    monkeypatch.setattr(github_proxy, 'GITHUB_PROXY_ENDPOINTS', True)
    monkeypatch.setattr(encrypt_utils, '_jwt_service', old)
    monkeypatch.setattr(encrypt_utils, '_fernet', None)
    app = FastAPI()
    github_proxy.add_github_proxy_routes(app)

    with TestClient(app, follow_redirects=False) as client:
        redirect_uri = 'https://feature.example.test/callback'
        start = client.get(
            '/github-proxy/feature/login/oauth/authorize',
            params={'state': 'oidc-state', 'redirect_uri': redirect_uri},
        )
        state = parse_qs(urlparse(start.headers['location']).query)['state'][0]

        monkeypatch.setattr(encrypt_utils, '_jwt_service', promoted)
        monkeypatch.setattr(encrypt_utils, '_fernet', None)
        callback = client.get('/github-proxy/callback', params={'state': state})
        assert callback.headers['location'] == f'{redirect_uri}?state=oidc-state'


def test_decrypt_only_key_cannot_be_active():
    key = EncryptionKey(key=SecretStr(token_urlsafe(48)), verify_signatures=False)
    with pytest.raises(ValueError, match='Decrypt-only'):
        JwtService([key])


def test_recovery_material_cannot_also_be_a_fallback(monkeypatch, tmp_path):
    historical = token_urlsafe(48)
    monkeypatch.setenv('JWT_SECRET', token_urlsafe(48))
    monkeypatch.setenv('JWT_SECRET_FALLBACKS', historical)
    monkeypatch.setenv('JWT_SECRET_RECOVERY_KEYS', historical)

    with pytest.raises(ValueError, match='JWT recovery key'):
        get_default_encryption_keys(tmp_path)


def test_valid_signature_does_not_allow_an_unknown_kid(rotation):
    _, _, promoted = rotation
    primary = promoted.get_key(promoted.default_key_id)
    token = jwt.encode(
        {'aud': AUDIENCE.value},
        primary.key.get_secret_value(),
        algorithm='HS256',
        headers={'kid': 'unconfigured-key'},
    )

    with pytest.raises(ValueError, match='unknown key ID'):
        promoted.verify_jws_token(token, audience=AUDIENCE)
