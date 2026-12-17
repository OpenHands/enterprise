"""Tests for the signed sandbox credentials (callback and agent tokens)."""

from datetime import timedelta
from unittest.mock import patch

import jwt
import pytest
from fastapi import HTTPException

from openhands.app_server.sandbox.sandbox_jwt import (
    AGENT_TTL_ENV,
    FULL_ACCESS,
    SandboxJwtError,
    SandboxJwtKind,
    looks_like_sandbox_jwt,
    mint_sandbox_jwt,
    require_callback_jwt_matches,
    verify_sandbox_jwt,
)
from openhands.app_server.sandbox.sandbox_models import SandboxRecord
from openhands.app_server.services.jwt_service import JwtAudience
from tests.jwt_support import make_jwt_service

USER = 'user-1'
ORG = '11111111-1111-1111-1111-111111111111'


def _mint(kind=SandboxJwtKind.AGENT, level=None, sandbox_id='sbx-1', user_id=USER):
    return mint_sandbox_jwt(
        make_jwt_service(),
        sandbox_id=sandbox_id,
        user_id=user_id,
        org_id=ORG,
        level=level,
        kind=kind,
    )


def _record(**overrides) -> SandboxRecord:
    fields = {'id': 'sbx-1', 'created_by_user_id': USER, 'running': True}
    return SandboxRecord(**{**fields, **overrides})


class TestMintAndVerify:
    def test_claims_round_trip(self):
        token = _mint(level='read_only')

        claims = verify_sandbox_jwt(make_jwt_service(), token, SandboxJwtKind.AGENT)

        assert claims.sandbox_id == 'sbx-1'
        assert claims.user_id == USER
        assert claims.org_id == ORG
        assert claims.level == 'read_only'
        assert claims.issued_at > 0

    def test_no_level_means_full_access(self):
        token = _mint(level=None)

        claims = verify_sandbox_jwt(make_jwt_service(), token, SandboxJwtKind.AGENT)

        assert claims.level == FULL_ACCESS

    def test_a_sandbox_without_an_org_is_allowed(self):
        token = mint_sandbox_jwt(
            make_jwt_service(),
            sandbox_id='sbx-1',
            user_id=USER,
            org_id=None,
            level=None,
            kind=SandboxJwtKind.AGENT,
        )

        claims = verify_sandbox_jwt(make_jwt_service(), token, SandboxJwtKind.AGENT)

        assert claims.org_id is None

    def test_a_callback_token_is_not_an_agent_token(self):
        token = _mint(kind=SandboxJwtKind.CALLBACK)

        with pytest.raises(SandboxJwtError):
            verify_sandbox_jwt(make_jwt_service(), token, SandboxJwtKind.AGENT)

    def test_an_agent_token_is_not_a_callback_token(self):
        token = _mint(kind=SandboxJwtKind.AGENT)

        with pytest.raises(SandboxJwtError):
            verify_sandbox_jwt(make_jwt_service(), token, SandboxJwtKind.CALLBACK)

    def test_a_token_for_another_audience_is_refused(self):
        service = make_jwt_service()
        token = service.create_jws_token(
            payload={
                'sub': USER,
                'sandbox_id': 'sbx-1',
                'level': FULL_ACCESS,
                'kind': 'agent',
            },
            expires_in=timedelta(hours=1),
            audience=JwtAudience.KEYCLOAK_SESSION,
        )

        with pytest.raises(SandboxJwtError):
            verify_sandbox_jwt(service, token, SandboxJwtKind.AGENT)

    def test_an_expired_token_is_refused(self):
        service = make_jwt_service()
        token = service.create_jws_token(
            payload={
                'sub': USER,
                'sandbox_id': 'sbx-1',
                'level': FULL_ACCESS,
                'kind': 'agent',
            },
            expires_in=timedelta(seconds=-10),
            audience=JwtAudience.SANDBOX_ACCESS,
        )

        with pytest.raises(SandboxJwtError):
            verify_sandbox_jwt(service, token, SandboxJwtKind.AGENT)

    def test_a_forged_token_is_refused(self):
        forged = jwt.encode(
            {'sub': USER, 'sandbox_id': 'sbx-1', 'level': FULL_ACCESS, 'kind': 'agent'},
            'not-the-server-key',
            algorithm='HS256',
        )

        with pytest.raises(SandboxJwtError):
            verify_sandbox_jwt(make_jwt_service(), forged, SandboxJwtKind.AGENT)

    @pytest.mark.parametrize('missing', ['sub', 'sandbox_id', 'level'])
    def test_a_token_without_a_required_claim_is_refused(self, missing):
        service = make_jwt_service()
        payload = {
            'sub': USER,
            'sandbox_id': 'sbx-1',
            'level': FULL_ACCESS,
            'kind': 'agent',
        }
        del payload[missing]
        token = service.create_jws_token(
            payload=payload,
            expires_in=timedelta(hours=1),
            audience=JwtAudience.SANDBOX_ACCESS,
        )

        with pytest.raises(SandboxJwtError):
            verify_sandbox_jwt(service, token, SandboxJwtKind.AGENT)

    def test_the_agent_ttl_can_be_set(self):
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

    @pytest.mark.parametrize(
        'key', ['sk-oh-abcdef', 'Zm9v-random_urlsafe_callback_key', '', 'a.b']
    )
    def test_other_keys_do_not(self, key):
        assert not looks_like_sandbox_jwt(key)


class TestRequireCallbackJwtMatches:
    def test_the_sandbox_that_holds_the_token_passes(self):
        token = _mint(kind=SandboxJwtKind.CALLBACK)

        require_callback_jwt_matches(make_jwt_service(), token, _record())

    def test_a_key_that_is_not_a_jwt_passes_on_the_hash_match_alone(self):
        require_callback_jwt_matches(
            make_jwt_service(), 'legacy-random-key', _record(running=False)
        )

    @pytest.mark.parametrize(
        'record',
        [
            _record(running=False),
            _record(id='another-sandbox'),
            _record(created_by_user_id='another-user'),
            _record(created_by_user_id=None),
        ],
        ids=['paused', 'other-sandbox', 'other-user', 'no-owner'],
    )
    def test_a_token_that_does_not_match_a_running_row_is_refused(self, record):
        token = _mint(kind=SandboxJwtKind.CALLBACK)

        with pytest.raises(HTTPException) as exc:
            require_callback_jwt_matches(make_jwt_service(), token, record)

        assert exc.value.status_code == 401

    def test_an_agent_token_is_not_accepted_as_a_callback_key(self):
        token = _mint(kind=SandboxJwtKind.AGENT)

        with pytest.raises(HTTPException) as exc:
            require_callback_jwt_matches(make_jwt_service(), token, _record())

        assert exc.value.status_code == 401
