"""Tests for the signed agent token."""

from datetime import timedelta
from unittest.mock import patch

import jwt
import pytest

from openhands.app_server.sandbox.sandbox_jwt import (
    AGENT_TTL_ENV,
    FULL_ACCESS,
    SandboxJwtError,
    looks_like_sandbox_jwt,
    mint_agent_token,
    session_fingerprint,
    verify_agent_token,
)
from openhands.app_server.sandbox.sandbox_store import hash_session_api_key
from openhands.app_server.services.jwt_service import JwtAudience
from tests.jwt_support import make_jwt_service

USER = 'user-1'
ORG = '11111111-1111-1111-1111-111111111111'


def _mint(level=None, session_api_key='session-1', org_id=ORG):
    return mint_agent_token(
        make_jwt_service(),
        sandbox_id='sbx-1',
        user_id=USER,
        org_id=org_id,
        level=level,
        session_api_key=session_api_key,
    )


def _claims_payload(**overrides):
    payload = {
        'sub': USER,
        'sandbox_id': 'sbx-1',
        'level': FULL_ACCESS,
        'skf': 'abc',
    }
    return {**payload, **overrides}


class TestMintAndVerify:
    def test_claims_round_trip(self):
        token = _mint(level='read_only')

        claims = verify_agent_token(make_jwt_service(), token)

        assert claims.sandbox_id == 'sbx-1'
        assert claims.user_id == USER
        assert claims.org_id == ORG
        assert claims.level == 'read_only'
        assert claims.issued_at > 0

    def test_no_level_means_full_access(self):
        claims = verify_agent_token(make_jwt_service(), _mint(level=None))

        assert claims.level == FULL_ACCESS

    def test_a_sandbox_without_an_org_is_allowed(self):
        claims = verify_agent_token(make_jwt_service(), _mint(org_id=None))

        assert claims.org_id is None

    def test_the_token_carries_the_fingerprint_of_the_stored_hash(self):
        claims = verify_agent_token(
            make_jwt_service(), _mint(session_api_key='session-1')
        )

        assert claims.session_fingerprint == session_fingerprint(
            hash_session_api_key('session-1')
        )

    def test_a_new_session_key_gives_another_fingerprint(self):
        first = verify_agent_token(make_jwt_service(), _mint(session_api_key='a'))
        second = verify_agent_token(make_jwt_service(), _mint(session_api_key='b'))

        assert first.session_fingerprint != second.session_fingerprint

    def test_the_session_key_is_not_in_the_token(self):
        token = _mint(session_api_key='plain-session-key')
        payload = jwt.decode(token, options={'verify_signature': False})

        assert 'plain-session-key' not in str(payload)
        assert hash_session_api_key('plain-session-key') not in str(payload)

    def test_a_token_for_another_audience_is_refused(self):
        service = make_jwt_service()
        token = service.create_jws_token(
            payload=_claims_payload(),
            expires_in=timedelta(hours=1),
            audience=JwtAudience.CODEX_CREDENTIAL_BINDING,
        )

        with pytest.raises(SandboxJwtError):
            verify_agent_token(service, token)

    def test_an_expired_token_is_refused(self):
        service = make_jwt_service()
        token = service.create_jws_token(
            payload=_claims_payload(),
            expires_in=timedelta(seconds=-10),
            audience=JwtAudience.SANDBOX_AGENT,
        )

        with pytest.raises(SandboxJwtError):
            verify_agent_token(service, token)

    def test_a_forged_token_is_refused(self):
        forged = jwt.encode(_claims_payload(), 'not-the-server-key', algorithm='HS256')

        with pytest.raises(SandboxJwtError):
            verify_agent_token(make_jwt_service(), forged)

    @pytest.mark.parametrize('missing', ['sub', 'sandbox_id', 'level', 'skf'])
    def test_a_token_without_a_required_claim_is_refused(self, missing):
        service = make_jwt_service()
        payload = _claims_payload()
        del payload[missing]
        token = service.create_jws_token(
            payload=payload,
            expires_in=timedelta(hours=1),
            audience=JwtAudience.SANDBOX_AGENT,
        )

        with pytest.raises(SandboxJwtError):
            verify_agent_token(service, token)

    def test_the_ttl_defaults_to_two_weeks(self):
        claims = jwt.decode(_mint(), options={'verify_signature': False})

        assert claims['exp'] - claims['iat'] == 14 * 24 * 3600

    def test_the_ttl_can_be_set(self):
        with patch.dict('os.environ', {AGENT_TTL_ENV: '60'}):
            token = _mint()

        claims = jwt.decode(token, options={'verify_signature': False})
        assert claims['exp'] - claims['iat'] == 60

    @pytest.mark.parametrize('value', ['0', '-5'])
    def test_a_ttl_that_is_not_positive_is_a_misconfiguration(self, value):
        with patch.dict('os.environ', {AGENT_TTL_ENV: value}):
            with pytest.raises(ValueError, match=AGENT_TTL_ENV):
                _mint()


class TestLooksLikeSandboxJwt:
    def test_a_minted_token_does(self):
        assert looks_like_sandbox_jwt(_mint())

    @pytest.mark.parametrize('key', ['sk-oh-abcdef', 'random_urlsafe_key', '', 'a.b'])
    def test_other_keys_do_not(self, key):
        assert not looks_like_sandbox_jwt(key)

    @pytest.mark.parametrize(
        'audience', [a for a in JwtAudience if a is not JwtAudience.SANDBOX_AGENT]
    )
    def test_a_token_for_another_audience_does_not(self, audience):
        token = make_jwt_service().create_jws_token(
            payload={'sub': USER}, audience=audience
        )
        assert not looks_like_sandbox_jwt(token)

    def test_a_malformed_three_part_string_does_not(self):
        assert not looks_like_sandbox_jwt('not.a.jwt')
