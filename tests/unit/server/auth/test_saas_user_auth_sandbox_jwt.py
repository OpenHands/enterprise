"""A sandbox's agent token as a bearer credential on the user API.

The signature and expiry come from the real token module. The sandbox row is a
small in-memory service, as in ``test_sandbox_credentials.py``; users and org
members are real rows.
"""

import contextlib
import logging
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from openhands.app_server.sandbox.sandbox_jwt import mint_agent_token
from openhands.app_server.sandbox.sandbox_models import SandboxRecord
from openhands.app_server.sandbox.sandbox_store import hash_session_api_key
from openhands.app_server.services.jwt_service import JwtAudience
from server.auth.auth_error import AuthError
from server.auth.saas_user_auth import SaasUserAuth, saas_user_auth_from_bearer
from tests.jwt_support import make_jwt_service

SANDBOX_ID = 'sbx-agent'
SESSION_KEY = 'session-key-1'
LISTED_ROUTE = ('GET', '/api/v1/app-conversations/search')
UNLISTED_ROUTE = ('POST', '/api/v1/app-conversations')


class _Sandboxes:
    def __init__(self, record: SandboxRecord | None):
        self.record = record

    async def get_sandbox_record(self, sandbox_id):
        if self.record is not None and self.record.id == sandbox_id:
            return self.record
        return None


@pytest.fixture(autouse=True)
def stores_on_test_db(monkeypatch, async_session_maker):
    for module in (
        'server.auth.saas_user_auth',
        'storage.user_store',
        'storage.org_member_store',
        'storage.role_store',
    ):
        monkeypatch.setattr(f'{module}.a_session_maker', async_session_maker)


@contextlib.contextmanager
def _sandbox_service(record: SandboxRecord | None):
    sandboxes = _Sandboxes(record)

    @contextlib.asynccontextmanager
    async def sandbox_cm(state, request=None):
        yield sandboxes

    @contextlib.asynccontextmanager
    async def jwt_cm(state, request=None):
        yield make_jwt_service()

    with (
        patch(
            'openhands.app_server.sandbox.session_auth.get_sandbox_service',
            sandbox_cm,
        ),
        patch('openhands.app_server.sandbox.session_auth.get_jwt_service', jwt_cm),
    ):
        yield


def _record(user_id, org_id, *, level=None, session_key=SESSION_KEY) -> SandboxRecord:
    """The row of a sandbox; ``session_key=None`` is one that is paused."""
    return SandboxRecord(
        id=SANDBOX_ID,
        created_by_user_id=str(user_id),
        credential_org_id=org_id,
        sandbox_permission_level=level,
        session_api_key_hash=(
            hash_session_api_key(session_key) if session_key else None
        ),
    )


def _token(user_id, org_id, *, level=None, session_key=SESSION_KEY) -> str:
    return mint_agent_token(
        make_jwt_service(),
        sandbox_id=SANDBOX_ID,
        user_id=str(user_id),
        org_id=str(org_id) if org_id else None,
        level=level,
        session_api_key=session_key,
    )


def _request(token: str, route=LISTED_ROUTE):
    method, path = route
    request = MagicMock()
    request.headers = {'Authorization': f'Bearer {token}'}
    request.method = method
    request.scope = {'route': APIRoute(path, endpoint=lambda: None, methods=[method])}
    return request


@pytest.fixture
def member(create_org, create_org_member):
    org = create_org()
    return create_org_member(org.id)


@pytest.mark.asyncio
async def test_a_running_sandbox_token_acts_as_its_owner_in_its_org(member):
    token = _token(member.user_id, member.org_id)

    with _sandbox_service(_record(member.user_id, member.org_id)):
        auth = await saas_user_auth_from_bearer(_request(token))

    assert isinstance(auth, SaasUserAuth)
    assert auth.user_id == str(member.user_id)
    assert auth.api_key_org_id == member.org_id
    assert auth.sandbox_id == SANDBOX_ID
    assert auth.api_key_token_role is None


@pytest.mark.asyncio
async def test_each_use_is_logged_with_the_sandbox_and_the_route(member, caplog):
    token = _token(member.user_id, member.org_id)

    with (
        caplog.at_level(logging.INFO),
        _sandbox_service(_record(member.user_id, member.org_id)),
    ):
        await saas_user_auth_from_bearer(_request(token))

    [entry] = [r for r in caplog.records if r.getMessage() == 'sandbox_token_used']
    assert entry.sandbox_id == SANDBOX_ID
    assert entry.user_id == str(member.user_id)
    assert entry.route == LISTED_ROUTE[1]
    assert entry.method == 'GET'
    assert entry.level == 'full_access'
    assert token not in caplog.text


@pytest.mark.asyncio
async def test_a_restricted_sandbox_may_call_a_route_its_level_lists(member):
    token = _token(member.user_id, member.org_id, level='read_only')

    with _sandbox_service(_record(member.user_id, member.org_id, level='read_only')):
        auth = await saas_user_auth_from_bearer(_request(token, LISTED_ROUTE))

    assert auth.api_key_token_role == 'read_only'


@pytest.mark.asyncio
async def test_a_restricted_sandbox_is_refused_on_a_route_its_level_does_not_list(
    member,
):
    token = _token(member.user_id, member.org_id, level='read_only')

    with _sandbox_service(_record(member.user_id, member.org_id, level='read_only')):
        with pytest.raises(HTTPException) as exc:
            await saas_user_auth_from_bearer(_request(token, UNLISTED_ROUTE))

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_a_paused_sandbox_token_is_refused(member):
    token = _token(member.user_id, member.org_id)

    with _sandbox_service(_record(member.user_id, member.org_id, session_key=None)):
        with pytest.raises(HTTPException) as exc:
            await saas_user_auth_from_bearer(_request(token))

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_a_token_from_before_a_resume_stays_dead_after_it(member):
    old_token = _token(member.user_id, member.org_id, session_key='before-pause')
    resumed = _record(member.user_id, member.org_id, session_key='after-resume')

    with _sandbox_service(resumed):
        with pytest.raises(HTTPException) as exc:
            await saas_user_auth_from_bearer(_request(old_token))

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_a_token_minted_on_resume_works_after_it(member):
    new_token = _token(member.user_id, member.org_id, session_key='after-resume')
    resumed = _record(member.user_id, member.org_id, session_key='after-resume')

    with _sandbox_service(resumed):
        auth = await saas_user_auth_from_bearer(_request(new_token))

    assert auth.sandbox_id == SANDBOX_ID


@pytest.mark.asyncio
async def test_a_token_for_a_sandbox_that_no_longer_exists_is_refused(member):
    token = _token(member.user_id, member.org_id)

    with _sandbox_service(None):
        with pytest.raises(HTTPException) as exc:
            await saas_user_auth_from_bearer(_request(token))

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_a_token_whose_level_differs_from_the_row_is_refused(member):
    token = _token(member.user_id, member.org_id, level=None)

    with _sandbox_service(_record(member.user_id, member.org_id, level='read_only')):
        with pytest.raises(HTTPException) as exc:
            await saas_user_auth_from_bearer(_request(token))

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_a_token_for_another_owner_than_the_row_is_refused(member, create_user):
    other = create_user()
    token = _token(member.user_id, member.org_id)

    with _sandbox_service(_record(other.id, member.org_id)):
        with pytest.raises(HTTPException) as exc:
            await saas_user_auth_from_bearer(_request(token))

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_a_token_of_another_audience_is_not_a_bearer_credential(member):
    token = make_jwt_service().create_jws_token(
        payload={
            'sub': str(member.user_id),
            'sandbox_id': SANDBOX_ID,
            'level': 'full_access',
            'skf': 'x',
        },
        expires_in=timedelta(hours=1),
        audience=JwtAudience.CODEX_CREDENTIAL_BINDING,
    )

    with _sandbox_service(_record(member.user_id, member.org_id)):
        with pytest.raises(HTTPException) as exc:
            await saas_user_auth_from_bearer(_request(token))

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_an_owner_who_left_the_org_is_refused(create_org, create_user):
    org = create_org()
    owner = create_user(current_org_id=create_org().id)
    token = _token(owner.id, org.id)

    with _sandbox_service(_record(owner.id, org.id)):
        with pytest.raises(AuthError):
            await saas_user_auth_from_bearer(_request(token))


@pytest.mark.asyncio
async def test_a_disabled_owner_is_refused(member, session_maker):
    from storage.user import User

    with session_maker() as session:
        session.get(User, member.user_id).is_disabled = True
        session.commit()
    token = _token(member.user_id, member.org_id)

    with _sandbox_service(_record(member.user_id, member.org_id)):
        with pytest.raises(AuthError):
            await saas_user_auth_from_bearer(_request(token))
