"""Tests for session_auth.validate_sandbox_credentials (OHE-4458).

The sandbox service is an in-memory fake that hashes keys with the real
``hash_callback_key`` / ``hash_session_api_key``, so a key presented under the
wrong header is rejected for the same reason it is in production.
"""

import contextlib
from dataclasses import dataclass
from datetime import timedelta
from unittest.mock import patch

import jwt
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import APIKeyHeader
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.app_server.config_api.config_models import AppMode
from openhands.app_server.sandbox.sandbox_models import (
    SandboxInfo,
    SandboxRecord,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_store import (
    CALLBACK_KEY_HEADER,
    hash_callback_key,
    hash_session_api_key,
)
from openhands.app_server.sandbox.session_auth import (
    mint_sandbox_access_token,
    validate_sandbox_access_token,
    validate_sandbox_credentials,
    validate_sandbox_or_client_credentials,
    validate_sandbox_record_credentials,
    validate_sandbox_refresh_credentials,
    validate_session_key,
)
from openhands.app_server.services.jwt_service import JwtAudience, JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey

USER_ID = 'user-1'


@dataclass
class _Sandbox:
    id: str
    session_key: str
    callback_key: str | None = None
    status: SandboxStatus = SandboxStatus.RUNNING
    user_id: str | None = USER_ID

    def record(self) -> SandboxRecord:
        return SandboxRecord(
            id=self.id,
            created_by_user_id=self.user_id,
            has_callback_key=self.callback_key is not None,
        )

    def info(self) -> SandboxInfo:
        return SandboxInfo(
            id=self.id,
            created_by_user_id=self.user_id,
            sandbox_spec_id='spec',
            status=self.status,
            session_api_key=self.session_key,
        )


class _FakeSandboxService:
    def __init__(self, *sandboxes: _Sandbox):
        self._sandboxes = sandboxes
        self.runtime_lookups = 0

    def _by_session_key(self, key: str) -> _Sandbox | None:
        return next(
            (
                s
                for s in self._sandboxes
                if hash_session_api_key(s.session_key) == hash_session_api_key(key)
            ),
            None,
        )

    def _by_callback_key(self, key: str) -> _Sandbox | None:
        return next(
            (
                s
                for s in self._sandboxes
                if s.callback_key is not None
                and hash_callback_key(s.callback_key) == hash_callback_key(key)
            ),
            None,
        )

    async def get_sandbox_record_by_callback_key(self, key):
        found = self._by_callback_key(key)
        return found.record() if found else None

    async def get_sandbox_record_by_session_api_key(self, key):
        found = self._by_session_key(key)
        return found.record() if found else None

    async def get_sandbox_by_session_api_key(self, key):
        found = self._by_session_key(key)
        return found.info() if found else None

    async def get_sandbox(self, sandbox_id):
        self.runtime_lookups += 1
        found = next((s for s in self._sandboxes if s.id == sandbox_id), None)
        return found.info() if found else None


def _install(*sandboxes: _Sandbox, service: _FakeSandboxService | None = None):
    service = service or _FakeSandboxService(*sandboxes)

    @contextlib.asynccontextmanager
    async def _service_cm(state, request=None):
        yield service

    return patch(
        'openhands.app_server.sandbox.session_auth.get_sandbox_service', _service_cm
    )


async def _status_of(coro) -> int:
    try:
        await coro
    except HTTPException as e:
        return e.status_code
    return 200


KEYED = _Sandbox(
    'sbx-keyed', session_key='session-keyed', callback_key='callback-keyed'
)
LEGACY = _Sandbox('sbx-legacy', session_key='session-legacy')


@pytest.mark.asyncio
class TestValidateSandboxCredentials:
    async def test_accepts_the_callback_key(self):
        with _install(KEYED, LEGACY):
            info = await validate_sandbox_credentials('callback-keyed', None)

        assert info.id == 'sbx-keyed'
        assert info.created_by_user_id == USER_ID

    async def test_rejects_the_session_key_of_a_sandbox_with_a_callback_key(self):
        with _install(KEYED, LEGACY):
            assert (
                await _status_of(validate_sandbox_credentials(None, 'session-keyed'))
                == 401
            )

    async def test_accepts_the_session_key_of_a_sandbox_without_a_callback_key(self):
        with _install(KEYED, LEGACY):
            info = await validate_sandbox_credentials(None, 'session-legacy')

        assert info.id == 'sbx-legacy'

    async def test_the_callback_key_is_not_accepted_as_a_session_key(self):
        with _install(KEYED, LEGACY):
            assert await _status_of(validate_session_key('callback-keyed')) == 401
            assert (
                await _status_of(validate_sandbox_credentials(None, 'callback-keyed'))
                == 401
            )

    async def test_the_session_key_is_not_accepted_as_a_callback_key(self):
        with _install(KEYED, LEGACY):
            assert (
                await _status_of(validate_sandbox_credentials('session-keyed', None))
                == 401
            )
            assert (
                await _status_of(validate_sandbox_credentials('session-legacy', None))
                == 401
            )

    async def test_a_wrong_callback_key_is_not_rescued_by_a_valid_session_key(self):
        with _install(KEYED, LEGACY):
            assert (
                await _status_of(
                    validate_sandbox_credentials('wrong', 'session-legacy')
                )
                == 401
            )

    async def test_another_sandboxs_callback_key_does_not_authenticate_this_one(self):
        other = _Sandbox('sbx-other', session_key='s', callback_key='callback-other')
        with _install(KEYED, other):
            info = await validate_sandbox_credentials('callback-other', None)

        assert info.id == 'sbx-other'

    @pytest.mark.parametrize('keys', [(None, None), ('', ''), (None, '')])
    async def test_rejects_a_request_without_credentials(self, keys):
        with _install(KEYED, LEGACY):
            assert await _status_of(validate_sandbox_credentials(*keys)) == 401

    @pytest.mark.parametrize('sandbox', [KEYED, LEGACY])
    @pytest.mark.parametrize(
        'sandbox_status',
        [SandboxStatus.PAUSED, SandboxStatus.STARTING, SandboxStatus.ERROR],
    )
    async def test_rejects_a_sandbox_that_is_not_running(self, sandbox, sandbox_status):
        stopped = _Sandbox(
            sandbox.id,
            sandbox.session_key,
            sandbox.callback_key,
            status=sandbox_status,
        )
        callback, session = (
            (sandbox.callback_key, None)
            if sandbox.callback_key
            else (None, sandbox.session_key)
        )
        with _install(stopped):
            assert (
                await _status_of(validate_sandbox_credentials(callback, session)) == 401
            )

    async def test_rejects_a_sandbox_without_an_owner_in_saas_mode(self):
        orphan = _Sandbox('sbx-orphan', 's', callback_key='c', user_id=None)
        with (
            _install(orphan),
            patch(
                'openhands.app_server.sandbox.session_auth.get_global_config'
            ) as config,
        ):
            config.return_value.app_mode = AppMode.SAAS
            assert await _status_of(validate_sandbox_credentials('c', None)) == 401


class TestRouteAcceptsOnlyTheSandboxCredentials:
    """A route using the helper authenticates the sandbox and nothing else."""

    @staticmethod
    def _client() -> TestClient:
        app = FastAPI()

        @app.get('/sandbox-only')
        async def sandbox_only(
            callback_key: str | None = Depends(
                APIKeyHeader(name=CALLBACK_KEY_HEADER, auto_error=False)
            ),
            session_api_key: str | None = Depends(
                APIKeyHeader(name='X-Session-API-Key', auto_error=False)
            ),
        ):
            info = await validate_sandbox_credentials(callback_key, session_api_key)
            return {'sandbox_id': info.id}

        return TestClient(app)

    def test_callback_key_reaches_the_route(self):
        with _install(KEYED):
            response = self._client().get(
                '/sandbox-only', headers={CALLBACK_KEY_HEADER: 'callback-keyed'}
            )

        assert response.status_code == 200
        assert response.json() == {'sandbox_id': 'sbx-keyed'}

    def test_session_key_of_a_keyed_sandbox_is_rejected(self):
        with _install(KEYED):
            response = self._client().get(
                '/sandbox-only', headers={'X-Session-API-Key': 'session-keyed'}
            )

        assert response.status_code == 401


@pytest.mark.asyncio
class TestClientSessionKeyAuthIsUnchanged:
    """Client calls present the plaintext session key from the app API."""

    async def test_validate_session_key_still_accepts_a_keyed_sandbox_session_key(self):
        with _install(KEYED):
            info = await validate_session_key('session-keyed')

        assert info.id == 'sbx-keyed'

    async def test_validate_session_key_rejects_a_non_running_sandbox(self):
        paused = _Sandbox('sbx-p', 's', status=SandboxStatus.PAUSED)
        with _install(paused):
            assert await _status_of(validate_session_key('s')) == 401


@pytest.mark.asyncio
class TestValidateSandboxRecordCredentials:
    """The DB-only variant: same credential rules, no Runtime API, no RUNNING check."""

    async def test_accepts_the_callback_key_without_a_runtime_lookup(self):
        service = _FakeSandboxService(KEYED, LEGACY)
        with _install(service=service):
            record = await validate_sandbox_record_credentials('callback-keyed', None)

        assert record.id == 'sbx-keyed'
        assert service.runtime_lookups == 0

    async def test_accepts_the_session_key_of_a_legacy_sandbox_without_a_runtime_lookup(
        self,
    ):
        service = _FakeSandboxService(KEYED, LEGACY)
        with _install(service=service):
            record = await validate_sandbox_record_credentials(None, 'session-legacy')

        assert record.id == 'sbx-legacy'
        assert service.runtime_lookups == 0

    @pytest.mark.parametrize(
        'keys',
        [
            (None, 'session-keyed'),
            ('session-keyed', None),
            ('session-legacy', None),
            (None, 'callback-keyed'),
            ('wrong', 'session-legacy'),
            (None, None),
            ('', ''),
        ],
    )
    async def test_applies_the_same_credential_rules(self, keys):
        with _install(KEYED, LEGACY):
            assert await _status_of(validate_sandbox_record_credentials(*keys)) == 401

    async def test_does_not_check_that_the_sandbox_is_running(self):
        paused = _Sandbox('sbx-p', 's', callback_key='c', status=SandboxStatus.PAUSED)
        with _install(paused):
            record = await validate_sandbox_record_credentials('c', None)

        assert record.id == 'sbx-p'

    async def test_rejects_a_sandbox_without_an_owner_in_saas_mode(self):
        orphan = _Sandbox('sbx-orphan', 's', callback_key='c', user_id=None)
        with (
            _install(orphan),
            patch(
                'openhands.app_server.sandbox.session_auth.get_global_config'
            ) as config,
        ):
            config.return_value.app_mode = AppMode.SAAS
            assert (
                await _status_of(validate_sandbox_record_credentials('c', None)) == 401
            )


@pytest.mark.asyncio
class TestValidateSandboxCredentialsRuntimeCost:
    async def test_makes_exactly_one_runtime_lookup(self):
        service = _FakeSandboxService(KEYED)
        with _install(service=service):
            await validate_sandbox_credentials('callback-keyed', None)

        assert service.runtime_lookups == 1

    async def test_makes_no_runtime_lookup_for_a_rejected_credential(self):
        service = _FakeSandboxService(KEYED)
        with _install(service=service):
            await _status_of(validate_sandbox_credentials('wrong', None))
            await _status_of(validate_sandbox_credentials(None, 'session-keyed'))

        assert service.runtime_lookups == 0


@pytest.mark.asyncio
class TestValidateSandboxRefreshCredentials:
    async def test_accepts_the_callback_key(self):
        with _install(KEYED, LEGACY):
            info = await validate_sandbox_refresh_credentials('callback-keyed', None)

        assert info.id == 'sbx-keyed'

    async def test_accepts_the_session_key_of_a_sandbox_with_a_callback_key(self):
        with _install(KEYED, LEGACY):
            info = await validate_sandbox_refresh_credentials(None, 'session-keyed')

        assert info.id == 'sbx-keyed'

    async def test_accepts_the_session_key_of_a_sandbox_without_a_callback_key(self):
        with _install(KEYED, LEGACY):
            info = await validate_sandbox_refresh_credentials(None, 'session-legacy')

        assert info.id == 'sbx-legacy'

    async def test_a_wrong_callback_key_is_not_rescued_by_a_valid_session_key(self):
        with _install(KEYED, LEGACY):
            assert (
                await _status_of(
                    validate_sandbox_refresh_credentials('wrong', 'session-keyed')
                )
                == 401
            )

    async def test_the_callback_key_is_not_accepted_as_a_session_key(self):
        with _install(KEYED, LEGACY):
            assert (
                await _status_of(
                    validate_sandbox_refresh_credentials(None, 'callback-keyed')
                )
                == 401
            )

    @pytest.mark.parametrize('keys', [(None, None), ('', ''), (None, '')])
    async def test_rejects_a_request_without_credentials(self, keys):
        with _install(KEYED, LEGACY):
            assert await _status_of(validate_sandbox_refresh_credentials(*keys)) == 401

    @pytest.mark.parametrize(
        'keys', [('callback-keyed', None), (None, 'session-keyed')]
    )
    async def test_rejects_a_sandbox_that_is_not_running(self, keys):
        paused = _Sandbox(
            'sbx-keyed',
            session_key='session-keyed',
            callback_key='callback-keyed',
            status=SandboxStatus.PAUSED,
        )
        with _install(paused):
            assert await _status_of(validate_sandbox_refresh_credentials(*keys)) == 401


@pytest.mark.asyncio
class TestValidateSandboxOrClientCredentials:
    async def test_accepts_the_callback_key(self):
        with _install(KEYED, LEGACY):
            info = await validate_sandbox_or_client_credentials('callback-keyed', None)

        assert info.id == 'sbx-keyed'

    async def test_accepts_the_session_key_a_client_holds_for_a_keyed_sandbox(self):
        with _install(KEYED, LEGACY):
            info = await validate_sandbox_or_client_credentials(None, 'session-keyed')

        assert info.id == 'sbx-keyed'

    async def test_accepts_the_session_key_of_a_legacy_sandbox(self):
        with _install(KEYED, LEGACY):
            info = await validate_sandbox_or_client_credentials(None, 'session-legacy')

        assert info.id == 'sbx-legacy'

    async def test_a_wrong_callback_key_is_not_rescued_by_a_valid_session_key(self):
        with _install(KEYED, LEGACY):
            assert (
                await _status_of(
                    validate_sandbox_or_client_credentials('wrong', 'session-keyed')
                )
                == 401
            )

    async def test_the_callback_key_is_not_accepted_as_a_session_key(self):
        with _install(KEYED, LEGACY):
            assert (
                await _status_of(
                    validate_sandbox_or_client_credentials(None, 'callback-keyed')
                )
                == 401
            )

    async def test_the_session_key_is_not_accepted_as_a_callback_key(self):
        with _install(KEYED, LEGACY):
            assert (
                await _status_of(
                    validate_sandbox_or_client_credentials('session-keyed', None)
                )
                == 401
            )

    @pytest.mark.parametrize(
        'keys', [('callback-keyed', None), (None, 'session-keyed')]
    )
    async def test_rejects_a_sandbox_that_is_not_running(self, keys):
        paused = _Sandbox(
            'sbx-keyed',
            session_key='session-keyed',
            callback_key='callback-keyed',
            status=SandboxStatus.PAUSED,
        )
        with _install(paused):
            assert (
                await _status_of(validate_sandbox_or_client_credentials(*keys)) == 401
            )


def _jwt_service() -> JwtService:
    return JwtService(
        [EncryptionKey(id='k1', key=SecretStr('test-signing-key-32-bytes-long!!'))]
    )


@pytest.mark.asyncio
class TestSandboxAccessToken:
    """The token that stands in for the session key in a binding's headers."""

    AUDIENCE = JwtAudience.CODEX_CREDENTIAL_BINDING

    def _mint(self, sandbox: _Sandbox = KEYED, **kwargs) -> str:
        return mint_sandbox_access_token(
            _jwt_service(),
            sandbox.info(),
            kwargs.get('audience', self.AUDIENCE),
            kwargs.get('expires_in', timedelta(hours=1)),
        )

    async def _validate(self, token: str, audience=None) -> int:
        return await _status_of(
            validate_sandbox_access_token(
                token, _jwt_service(), audience or self.AUDIENCE
            )
        )

    def test_the_token_does_not_contain_the_session_key(self):
        token = self._mint()

        assert 'session-keyed' not in token
        assert (
            'session-keyed'
            not in jwt.decode(token, options={'verify_signature': False}).values()
        )

    async def test_accepts_its_own_token(self):
        with _install(KEYED):
            info = await validate_sandbox_access_token(
                self._mint(), _jwt_service(), self.AUDIENCE
            )

        assert info.id == 'sbx-keyed'

    async def test_accepts_the_token_of_a_sandbox_without_a_callback_key(self):
        with _install(LEGACY):
            assert await self._validate(self._mint(LEGACY)) == 200

    async def test_rejects_a_token_minted_for_another_purpose(self):
        token = self._mint(audience=JwtAudience.SECRET_LOOKUP)

        with _install(KEYED):
            assert await self._validate(token) == 401

    async def test_rejects_an_expired_token(self):
        token = self._mint(expires_in=timedelta(seconds=-5))

        with _install(KEYED):
            assert await self._validate(token) == 401

    async def test_rejects_a_token_signed_with_another_key(self):
        other = JwtService(
            [EncryptionKey(id='k1', key=SecretStr('another-signing-key-32-bytes!!!!'))]
        )
        token = mint_sandbox_access_token(
            other, KEYED.info(), self.AUDIENCE, timedelta(hours=1)
        )

        with _install(KEYED):
            assert await self._validate(token) == 401

    async def test_rejects_garbage(self):
        with _install(KEYED):
            assert await self._validate('not-a-token') == 401

    async def test_rejects_a_token_for_a_sandbox_that_is_gone(self):
        token = self._mint()

        with _install(LEGACY):
            assert await self._validate(token) == 401

    async def test_rejects_the_token_once_the_session_key_rotated_on_resume(self):
        token = self._mint()
        resumed = _Sandbox(
            'sbx-keyed',
            session_key='session-keyed-after-resume',
            callback_key='callback-keyed',
        )

        with _install(resumed):
            assert await self._validate(token) == 401

    async def test_rejects_a_sandbox_that_is_not_running(self):
        token = self._mint()
        paused = _Sandbox(
            'sbx-keyed',
            session_key='session-keyed',
            callback_key='callback-keyed',
            status=SandboxStatus.PAUSED,
        )

        with _install(paused):
            assert await self._validate(token) == 401

    async def test_the_token_names_one_sandbox_only(self):
        token = self._mint(KEYED)

        with _install(KEYED, LEGACY):
            info = await validate_sandbox_access_token(
                token, _jwt_service(), self.AUDIENCE
            )

        assert info.id == 'sbx-keyed'
