"""App Server confirmation attestation (SDK v11 wire contract).

Every key is generated in this process for the test that uses it; nothing is
read from a deployment, a key file or a real credential.
"""

import time
import uuid
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from server.auth import confirmation_attestation as ca
from server.auth.confirmation_attestation import (
    ACTIONS_SHA256_CLAIM,
    ALGORITHM,
    CLAIM_NAMES,
    KEY_ID_ENV,
    MAX_TTL_SECONDS,
    PRIVATE_KEY_ENV,
    ConfirmationAttestationConfigError,
    ConfirmationAttestationSigner,
    load_signer_from_env,
)

CONVERSATION_ID = uuid.UUID('11111111-2222-3333-4444-555555555555')
DECISION_ID = uuid.UUID('66666666-7777-8888-9999-aaaaaaaaaaaa')


def p256_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def pem(key, fmt=serialization.PrivateFormat.PKCS8) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM, fmt, serialization.NoEncryption()
    ).decode()


def sign(signer: ConfirmationAttestationSigner, **overrides) -> str:
    args = {
        'conversation_id': CONVERSATION_ID,
        'request_id': 'req-1',
        'accept': True,
        'client_decision_id': DECISION_ID,
        **overrides,
    }
    return signer.sign(**args)


def verify(token: str, jwks: dict) -> dict:
    """Verification as the agent server does it: public JWKS, kid, ES256."""
    kid = jwt.get_unverified_header(token)['kid']
    [jwk] = [k for k in jwks['keys'] if k['kid'] == kid]
    return jwt.decode(
        token,
        jwt.PyJWK(jwk).key,
        algorithms=[ALGORITHM],
        options={'require': ['exp']},
    )


# --- Wire format ---


def test_token_is_compact_es256_with_kid_and_exact_bound_claims():
    signer = ConfirmationAttestationSigner(key_id='kid-1', private_key=p256_key())
    now = time.time()

    token = sign(signer, accept=False, now=now)

    assert token.count('.') == 2
    header = jwt.get_unverified_header(token)
    assert header['alg'] == 'ES256'
    assert header['kid'] == 'kid-1'
    claims = verify(token, signer.public_jwks())
    assert claims == {
        'conversation_id': '11111111-2222-3333-4444-555555555555',
        'request_id': 'req-1',
        'accept': False,
        'client_decision_id': '66666666-7777-8888-9999-aaaaaaaaaaaa',
        'exp': int(now) + 60,
    }
    assert set(claims) == CLAIM_NAMES
    assert claims['accept'] is False
    assert isinstance(claims['exp'], int)


def test_exp_is_short_and_never_beyond_the_maximum():
    signer = ConfirmationAttestationSigner(
        key_id='k', private_key=p256_key(), ttl_seconds=MAX_TTL_SECONDS
    )
    now = time.time()
    claims = verify(sign(signer, now=now), signer.public_jwks())
    assert 0 < claims['exp'] - int(now) <= MAX_TTL_SECONDS


def test_expired_token_is_refused():
    signer = ConfirmationAttestationSigner(key_id='k', private_key=p256_key())
    token = sign(signer, now=time.time() - 3600)
    with pytest.raises(jwt.ExpiredSignatureError):
        verify(token, signer.public_jwks())


def test_token_from_another_key_does_not_verify():
    signer = ConfirmationAttestationSigner(key_id='k', private_key=p256_key())
    other = ConfirmationAttestationSigner(key_id='k', private_key=p256_key())
    with pytest.raises(jwt.InvalidSignatureError):
        verify(sign(other), signer.public_jwks())


def test_tampered_claims_do_not_verify():
    signer = ConfirmationAttestationSigner(key_id='k', private_key=p256_key())
    forged = jwt.encode(
        {
            'conversation_id': str(CONVERSATION_ID),
            'request_id': 'req-1',
            'accept': True,
            'client_decision_id': str(DECISION_ID),
            'exp': int(time.time()) + 60,
        },
        p256_key(),
        algorithm='ES256',
        headers={'kid': 'k'},
    )
    header, _, signature = sign(signer, accept=False).split('.')
    _, payload, _ = forged.split('.')
    with pytest.raises(jwt.InvalidSignatureError):
        verify(f'{header}.{payload}.{signature}', signer.public_jwks())


def test_public_jwks_is_public_only():
    signer = ConfirmationAttestationSigner(key_id='kid-1', private_key=p256_key())
    [jwk] = signer.public_jwks()['keys']
    assert 'd' not in jwk
    assert jwk['kty'] == 'EC'
    assert jwk['crv'] == 'P-256'
    assert (jwk['kid'], jwk['alg'], jwk['use']) == ('kid-1', 'ES256', 'sig')
    assert 'private_key' not in repr(signer)


@pytest.mark.parametrize(
    'overrides',
    [
        {'conversation_id': str(CONVERSATION_ID)},
        {'client_decision_id': str(DECISION_ID)},
        {'accept': 1},
        {'accept': 'true'},
        {'request_id': ''},
    ],
)
def test_sign_refuses_loosely_typed_claims(overrides):
    signer = ConfirmationAttestationSigner(key_id='k', private_key=p256_key())
    with pytest.raises((TypeError, ValueError)):
        sign(signer, **overrides)


# --- Optional action-batch digest (SDK v13 recovery) ---

ACTIONS_DIGEST = '0123456789abcdef' * 4


def test_actions_digest_is_an_extra_signed_claim():
    signer = ConfirmationAttestationSigner(key_id='kid-1', private_key=p256_key())
    now = time.time()

    claims = verify(
        sign(signer, actions_sha256=ACTIONS_DIGEST, now=now), signer.public_jwks()
    )

    assert claims == {
        'conversation_id': '11111111-2222-3333-4444-555555555555',
        'request_id': 'req-1',
        'accept': True,
        'client_decision_id': '66666666-7777-8888-9999-aaaaaaaaaaaa',
        'exp': int(now) + 60,
        ACTIONS_SHA256_CLAIM: ACTIONS_DIGEST,
    }


def test_without_a_digest_the_claim_set_is_unchanged():
    signer = ConfirmationAttestationSigner(key_id='k', private_key=p256_key())
    for token in (sign(signer), sign(signer, actions_sha256=None)):
        assert set(verify(token, signer.public_jwks())) == CLAIM_NAMES


def test_digest_claim_cannot_be_altered_without_the_key():
    signer = ConfirmationAttestationSigner(key_id='k', private_key=p256_key())
    header, payload, signature = sign(signer, actions_sha256=ACTIONS_DIGEST).split(
        '.'
    )
    other = sign(signer, actions_sha256='f' * 64).split('.')[1]
    with pytest.raises(jwt.InvalidSignatureError):
        verify('.'.join([header, other, signature]), signer.public_jwks())


@pytest.mark.parametrize(
    'digest',
    [
        ACTIONS_DIGEST.upper(),
        ACTIONS_DIGEST[:-1],
        ACTIONS_DIGEST + 'a',
        'sha256:' + ACTIONS_DIGEST,
        ACTIONS_DIGEST + '\n',
        'z' * 64,
        '',
        b'0' * 64,
        64,
    ],
)
def test_malformed_digest_is_refused_before_signing(digest):
    signer = ConfirmationAttestationSigner(key_id='k', private_key=p256_key())
    with pytest.raises(ValueError):
        sign(signer, actions_sha256=digest)


# --- Configuration (fail closed) ---


def test_absent_configuration_means_no_signer():
    assert load_signer_from_env({}) is None
    assert load_signer_from_env({PRIVATE_KEY_ENV: ' ', KEY_ID_ENV: ''}) is None


@pytest.mark.parametrize('present', [PRIVATE_KEY_ENV, KEY_ID_ENV])
def test_half_configuration_is_an_error(present):
    value = pem(p256_key()) if present == PRIVATE_KEY_ENV else 'kid'
    with pytest.raises(ConfirmationAttestationConfigError):
        load_signer_from_env({present: value})


def test_pkcs8_sec1_and_escaped_newline_pems_load():
    key = p256_key()
    for text in (
        pem(key),
        pem(key, serialization.PrivateFormat.TraditionalOpenSSL),
        pem(key).replace('\n', '\\n'),
    ):
        signer = load_signer_from_env({PRIVATE_KEY_ENV: text, KEY_ID_ENV: 'kid'})
        assert signer is not None
        assert (
            signer.public_jwk()['x']
            == (ConfirmationAttestationSigner('kid', key).public_jwk()['x'])
        )


@pytest.mark.parametrize(
    'private_pem',
    [
        pytest.param(lambda: pem(ec.generate_private_key(ec.SECP384R1())), id='p384'),
        pytest.param(
            lambda: pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
            id='rsa',
        ),
        pytest.param(lambda: 'not a pem', id='garbage'),
        pytest.param(
            lambda: (
                p256_key()
                .private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.BestAvailableEncryption(b'pw'),
                )
                .decode()
            ),
            id='encrypted',
        ),
    ],
)
def test_wrong_key_types_are_errors(private_pem):
    with pytest.raises(ConfirmationAttestationConfigError):
        load_signer_from_env({PRIVATE_KEY_ENV: private_pem(), KEY_ID_ENV: 'kid'})


@pytest.mark.parametrize('key_id', ['has space', 'x' * 129, 'a/b', ''])
def test_bad_key_ids_are_errors(key_id):
    with pytest.raises(ConfirmationAttestationConfigError):
        ConfirmationAttestationSigner(key_id=key_id, private_key=p256_key())


@pytest.mark.parametrize('ttl', [0, -1, MAX_TTL_SECONDS + 1, True, 1.5])
def test_bad_ttls_are_errors(ttl):
    with pytest.raises(ConfirmationAttestationConfigError):
        ConfirmationAttestationSigner(
            key_id='k', private_key=p256_key(), ttl_seconds=ttl
        )


def test_cached_getter_disables_on_misconfiguration_without_logging_key(
    monkeypatch,
):
    secret_pem = pem(ec.generate_private_key(ec.SECP384R1()))
    monkeypatch.setenv(PRIVATE_KEY_ENV, secret_pem)
    monkeypatch.setenv(KEY_ID_ENV, 'kid')
    ca.get_confirmation_attestation_signer.cache_clear()
    try:
        with patch.object(ca, 'logger') as logger:
            assert ca.get_confirmation_attestation_signer() is None
    finally:
        ca.get_confirmation_attestation_signer.cache_clear()

    logger.error.assert_called_once()
    assert logger.error.call_args.args == ('confirmation_attestation_config_invalid',)
    logged = repr(logger.mock_calls)
    assert secret_pem.splitlines()[1] not in logged
    assert 'PRIVATE KEY' not in logged


def test_cached_getter_returns_configured_signer(monkeypatch):
    monkeypatch.setenv(PRIVATE_KEY_ENV, pem(p256_key()))
    monkeypatch.setenv(KEY_ID_ENV, 'kid')
    ca.get_confirmation_attestation_signer.cache_clear()
    try:
        signer = ca.get_confirmation_attestation_signer()
    finally:
        ca.get_confirmation_attestation_signer.cache_clear()
    assert signer is not None and signer.key_id == 'kid'
