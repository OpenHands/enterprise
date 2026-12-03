"""Explicit tool-confirmation decisions through the App Server.

PostgreSQL is real (shared fixtures). The agent server is the only fake: an
``httpx.MockTransport`` that follows the SDK v10 candidate for conversation
info (ordered ``confirmation_records``) and ``respond_to_confirmation``
(``ConfirmationResponse``: ``{"success": true, "record": {...}}``; a record
per ``request_id``; an identical decision returns the existing record, an
opposite one is a 409; 429 after a commit when the run cannot be scheduled),
plus the planned managed contract: ``explicit_confirmation`` and
``managed_confirmation`` in the conversation info, both capabilities, and the
``client_decision_id`` echo. Managed decisions follow the SDK v11 contract:
the agent server (``OH_MANAGED_CONFIRMATION=1``) commits a decision only with
an ``X-Confirmation-Attestation`` ES256 JWT that verifies against its public
JWKS (``OH_CONFIRMATION_ATTESTATION_JWKS``) and binds the path conversation,
``request_id``, ``accept`` and ``client_decision_id``.

Keys are process-local: each test generates a fresh P-256 key in memory, the
signer is injected through ``get_attestation_signer`` and the fake agent server
verifies with the public JWKS derived from it. No environment variable, key
file, shared deployment or real credential is involved.
"""

import json
import uuid
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.user_auth.user_auth import AuthType, get_user_auth
from server.auth.confirmation_attestation import (
    ACTIONS_SHA256_CLAIM,
    CLAIM_NAMES,
    CONFIRMATION_ATTESTATION_HEADER,
    MAX_TTL_SECONDS,
    OPTIONAL_CLAIM_NAMES,
    ConfirmationAttestationSigner,
)
from server.auth.saas_user_auth import SaasUserAuth
from server.routes.tool_confirmation_decisions import (
    CLIENT_DECISION_ID_CAPABILITY,
    MANAGED_MODE_CAPABILITY,
    RuntimeTarget,
    current_pending_confirmation,
    runtime_actions_digest,
    get_attestation_signer,
    get_decision_http_client,
    get_runtime_resolver,
    managed_confirmation_launch,
    resolve_decision_actor,
    sandbox_isolated_from_app_server,
    tool_confirmation_decisions_router,
)
from storage.stored_conversation_metadata import StoredConversationMetadata
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas
from storage.tool_confirmation_decision import ToolConfirmationDecision

RUNTIME_URL = 'http://runtime.test'
SESSION_KEY = 'sandbox-session-secret'
REQUEST_ID = 'req-1'
# SDK v13 ``actions_digest``: SHA-256 of an action batch, lowercase hex.
ACTIONS_DIGEST = 'a3f1' * 16


MANAGED = [CLIENT_DECISION_ID_CAPABILITY, MANAGED_MODE_CAPABILITY]


def ephemeral_signer(key_id: str = 'test-kid') -> ConfirmationAttestationSigner:
    """A signer over a key that exists only in this process, for this test."""
    return ConfirmationAttestationSigner(
        key_id=key_id, private_key=ec.generate_private_key(ec.SECP256R1())
    )


def verify_attestation(token: str, jwks: dict) -> dict:
    """What the SDK agent server checks, from its public JWKS only."""
    header = jwt.get_unverified_header(token)
    if header.get('alg') != 'ES256':
        raise jwt.InvalidTokenError('alg')
    [jwk] = [k for k in jwks['keys'] if k.get('kid') == header.get('kid')] or [None]
    if jwk is None:
        raise jwt.InvalidTokenError('unknown kid')
    claims = jwt.decode(
        token,
        jwt.PyJWK(jwk).key,
        algorithms=['ES256'],
        options={'require': ['exp']},
    )
    if not CLAIM_NAMES <= set(claims) <= CLAIM_NAMES | OPTIONAL_CLAIM_NAMES:
        raise jwt.InvalidTokenError('claims')
    if not isinstance(claims['exp'], int) or claims['exp'] - time.time() > (
        MAX_TTL_SECONDS
    ):
        raise jwt.InvalidTokenError('exp')
    if not isinstance(claims['accept'], bool):
        raise jwt.InvalidTokenError('accept')
    return claims


def pending_record(request_id: str = REQUEST_ID, **extra) -> dict:
    return {
        'request_id': request_id,
        'requires_confirmation': True,
        'decision': None,
        'action_ids': ['a-1'],
        'tool_call_ids': ['t-1'],
        **extra,
    }


class FakeAgentServer:
    """``/server_info``, conversation info and ``respond_to_confirmation``."""

    def __init__(self) -> None:
        self.capabilities: list[str] = list(MANAGED)
        # The conversation info body; tests replace or edit it.
        self.info: dict = {
            'id': 'conv',
            'explicit_confirmation': True,
            'managed_confirmation': True,
            'confirmation_records': [pending_record()],
        }
        self.info_status = 200
        self.records: dict[str, dict] = {}
        self.posts: list[httpx.Request] = []
        self.info_requests: list[httpx.Request] = []
        # The public JWKS the agent server trusts (set by the app fixture).
        self.jwks: dict = {'keys': []}
        self.attestations: list[dict] = []
        # 'ok', 'legacy', 'flat_record', 'success_false',
        # 'timeout_before_commit', 'timeout_after_commit', '429_after_commit',
        # '429_before_commit'
        self.mode = 'ok'

    def commit_directly(self, request_id: str, accept: bool) -> None:
        """A decision made straight against the agent server (no Enterprise id)."""
        self._commit(request_id, accept, None)

    def _commit(self, request_id: str, accept: bool, client_id: str | None) -> dict:
        record = {
            'request_id': request_id,
            'decision_id': f'dec-{len(self.records) + 1}',
            'decision': 'accept' if accept else 'reject',
            'decided_at': datetime.now(timezone.utc).isoformat(),
            'action_ids': ['a-1'],
            'tool_call_ids': ['t-1'],
            'client_decision_id': client_id,
        }
        self.records[request_id] = record
        return record

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == '/server_info':
            return httpx.Response(200, json={'capabilities': self.capabilities})
        if request.method == 'GET' and request.url.path.startswith(
            '/api/conversations/'
        ):
            self.info_requests.append(request)
            return httpx.Response(self.info_status, json=self.info)
        assert request.url.path.endswith('/events/respond_to_confirmation')
        self.posts.append(request)
        payload = json.loads(request.content)
        refused = self._check_attestation(request, payload)
        if refused is not None:
            return refused
        if self.mode == 'timeout_before_commit':
            raise httpx.ConnectTimeout('down', request=request)
        if self.mode == '429_before_commit':
            return httpx.Response(429, headers={'Retry-After': '2'})
        if self.mode == 'legacy':
            return httpx.Response(200, json={'success': True})
        existing = self.records.get(payload['request_id'])
        decision = 'accept' if payload['accept'] else 'reject'
        if existing is None:
            client_id = (
                payload.get('client_decision_id')
                if CLIENT_DECISION_ID_CAPABILITY in self.capabilities
                else None
            )
            record = self._commit(payload['request_id'], payload['accept'], client_id)
        elif existing['decision'] != decision:
            return httpx.Response(409, json={'detail': 'conflict'})
        else:
            record = existing
        if self.mode == 'timeout_after_commit':
            raise httpx.ReadTimeout('slow', request=request)
        if self.mode == '429_after_commit':
            # Committed, then no capacity to schedule the run.
            return httpx.Response(
                429, json={'detail': 'busy'}, headers={'Retry-After': '2'}
            )
        shown = dict(record)
        if CLIENT_DECISION_ID_CAPABILITY not in self.capabilities:
            shown.pop('client_decision_id')
        if self.mode == 'flat_record':
            # v2's wrong assumption: the record at the top level.
            return httpx.Response(200, json=shown)
        if self.mode == 'success_false':
            return httpx.Response(200, json={'success': False, 'record': shown})
        # The SDK's ConfirmationResponse(record=record).
        return httpx.Response(200, json={'success': True, 'record': shown})

    def _check_attestation(
        self, request: httpx.Request, payload: dict
    ) -> httpx.Response | None:
        """Managed mode: no valid attestation bound to this decision, no commit."""
        token = request.headers.get(CONFIRMATION_ATTESTATION_HEADER)
        if not token:
            return httpx.Response(401, json={'detail': 'attestation required'})
        try:
            claims = verify_attestation(token, self.jwks)
        except jwt.PyJWTError:
            return httpx.Response(401, json={'detail': 'invalid attestation'})
        path_id = request.url.path.split('/')[3]
        if (
            claims['conversation_id'] != str(uuid.UUID(path_id))
            or claims['request_id'] != payload.get('request_id')
            or claims['accept'] is not payload.get('accept')
            or claims['client_decision_id'] != payload.get('client_decision_id')
            # SDK v13 recovery: a record with ``actions_digest`` needs the
            # same ``actions_sha256``; a record without one (older SDKs)
            # gets no such claim.
            or claims.get(ACTIONS_SHA256_CLAIM)
            != self._actions_digest(payload.get('request_id'))
        ):
            return httpx.Response(403, json={'detail': 'attestation mismatch'})
        self.attestations.append(claims)
        return None

    def _actions_digest(self, request_id: object) -> str | None:
        records = self.info.get('confirmation_records') or []
        for record in reversed(records):
            if isinstance(record, dict) and record.get('request_id') == request_id:
                return record.get('actions_digest')
        return None


class FakeResolver:
    def __init__(self) -> None:
        self.calls = 0
        # An isolated runtime (separate pod/VM); tests flip it to cover
        # process-mode topologies.
        self.isolated = True

    async def resolve(self, conversation_id):
        self.calls += 1
        return RuntimeTarget(
            agent_server_url=RUNTIME_URL,
            session_api_key=SESSION_KEY,
            isolated_from_app_server=self.isolated,
        )


@pytest.fixture(autouse=True)
def database(async_session_maker):
    with (
        patch(
            'storage.tool_confirmation_decision_store.a_session_maker',
            async_session_maker,
        ),
        patch('storage.user_store.a_session_maker', async_session_maker),
    ):
        yield


@pytest.fixture
def agent_server() -> FakeAgentServer:
    return FakeAgentServer()


@pytest.fixture
def resolver() -> FakeResolver:
    return FakeResolver()


@pytest.fixture
def caller():
    return SimpleNamespace(auth=None)


@pytest.fixture
def signer() -> ConfirmationAttestationSigner:
    return ephemeral_signer()


@pytest.fixture
def app(caller, agent_server, resolver, signer) -> FastAPI:
    app = FastAPI()
    app.include_router(tool_confirmation_decisions_router)
    app.dependency_overrides[get_user_auth] = lambda: caller.auth
    app.dependency_overrides[get_runtime_resolver] = lambda: resolver

    async def http_client():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(agent_server.handle)
        ) as client:
            yield client

    app.dependency_overrides[get_decision_http_client] = http_client
    app.dependency_overrides[get_attestation_signer] = lambda: signer
    agent_server.jwks = signer.public_jwks()
    return app


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test'
    ) as client:
        yield client


@pytest.fixture
def org(create_org):
    return create_org()


@pytest.fixture
def human(create_user, org):
    return create_user(
        current_org_id=org.id, email='ada@example.com', git_user_name='Ada L'
    )


@pytest.fixture
def service_account(create_user, org):
    return create_user(
        current_org_id=org.id, account_type='service', display_name='Deploy Bot'
    )


def add_conversation(session_maker, owner_id, org_id) -> uuid.UUID:
    conversation_id = uuid.uuid4()
    with session_maker() as session:
        session.add(
            StoredConversationMetadata(
                conversation_id=str(conversation_id),
                title='t',
                conversation_version='V1',
                sandbox_id='sb-1',
            )
        )
        session.add(
            StoredConversationMetadataSaas(
                conversation_id=str(conversation_id), user_id=owner_id, org_id=org_id
            )
        )
        session.commit()
    return conversation_id


def with_org(auth: SaasUserAuth, org_id) -> SaasUserAuth:
    auth._effective_org_id = org_id
    auth._effective_org_id_resolved = True
    return auth


def cookie_auth(user, org_id) -> SaasUserAuth:
    return with_org(
        SaasUserAuth(user_id=str(user.id), refresh_token=SecretStr('r')), org_id
    )


def key_auth(user, org_id, *, name: str, account_type: str) -> SaasUserAuth:
    return with_org(
        SaasUserAuth(
            user_id=str(user.id),
            refresh_token=SecretStr(''),
            auth_type=AuthType.BEARER,
            account_type=account_type,
            api_key_id=42,
            api_key_name=name,
        ),
        org_id,
    )


def url(conversation_id) -> str:
    return f'/api/v1/app-conversations/{conversation_id}/confirmation-decisions'


def rows(session_maker) -> list[ToolConfirmationDecision]:
    with session_maker() as session:
        return list(
            session.execute(
                select(ToolConfirmationDecision).order_by(
                    ToolConfirmationDecision.created_at
                )
            ).scalars()
        )


def sent_payload(request: httpx.Request) -> dict:
    return json.loads(request.content)


# --- Verified principals ---


async def test_human_session_decision_is_attributed(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)

    response = await client.post(
        url(conversation_id),
        json={'request_id': REQUEST_ID, 'accept': True, 'reason': 'secret reason'},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body['attribution'] == 'attributed'
    assert body['decision'] == 'accept'
    assert body['sdk_decision_id'] == 'dec-1'
    assert body['actor'] == {
        'type': 'human',
        'user_id': str(human.id),
        'display_name': 'Ada L',
    }
    # The server picked the runtime and its session key; the id it sent is the
    # submission that the agent server echoed back.
    [post] = agent_server.posts
    assert post.url.host == 'runtime.test'
    assert post.headers['X-Session-API-Key'] == SESSION_KEY
    # The submission id travels with an App Server attestation, never with
    # the session key alone; the fake agent server verified it.
    payload = sent_payload(post)
    assert payload['client_decision_id'] == body['submission_id']
    assert agent_server.attestations == [
        {
            'conversation_id': str(conversation_id),
            'request_id': REQUEST_ID,
            'accept': True,
            'client_decision_id': body['submission_id'],
            'exp': agent_server.attestations[0]['exp'],
        }
    ]
    assert payload['reason'] == 'secret reason'

    [row] = rows(session_maker)
    assert row.status == 'attributed'
    assert row.actor_type == 'human'
    assert row.actor_user_id == human.id
    assert row.credential == 'session'
    assert row.org_id == org.id
    assert row.sdk_decision_id == 'dec-1'
    # Neither the reason nor the sandbox key is stored anywhere on the row.
    stored = {c.name: getattr(row, c.key) for c in row.__table__.columns}
    assert 'secret reason' not in map(str, stored.values())
    assert SESSION_KEY not in map(str, stored.values())


async def test_service_account_key_decision_is_attributed(
    client, caller, service_account, org, session_maker
):
    conversation_id = add_conversation(session_maker, service_account.id, org.id)
    caller.auth = key_auth(
        service_account, org.id, name='deploy-key', account_type='service'
    )

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': False}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body['attribution'] == 'attributed'
    assert body['decision'] == 'reject'
    assert body['actor'] == {
        'type': 'service_account',
        'user_id': str(service_account.id),
        'display_name': 'Deploy Bot',
    }
    [row] = rows(session_maker)
    assert (row.actor_type, row.credential, row.api_key_id) == (
        'service_account',
        'api_key',
        42,
    )


@pytest.mark.parametrize(
    'key_name, account_type',
    [
        # The sandbox-injected keys: an agent must not approve its own calls.
        ('__SYSTEM__:OPENHANDS_API_KEY', 'human'),
        ('__SYSTEM__:OPENHANDS_API_KEY', 'service'),
        ('MCP_API_KEY', 'human'),
        ('MCP_API_KEY', 'service'),
        # A human's personal API key is not a supported decision path yet.
        ('my-script-key', 'human'),
    ],
)
async def test_unsupported_credentials_are_refused(
    client, caller, human, org, session_maker, agent_server, key_name, account_type
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = key_auth(human, org.id, name=key_name, account_type=account_type)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 403
    assert agent_server.posts == []
    assert rows(session_maker) == []


def test_non_saas_auth_is_refused():
    with pytest.raises(Exception) as exc:
        resolve_decision_actor(SimpleNamespace(user_id='x'))  # type: ignore[arg-type]
    assert getattr(exc.value, 'status_code', None) == 403


# --- Conversation, org and write access ---


async def test_wrong_org_is_not_found(
    client, caller, human, org, create_org, session_maker, agent_server, resolver
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, create_org().id)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 404
    assert resolver.calls == 0
    assert agent_server.posts == []
    assert rows(session_maker) == []


async def test_other_member_with_read_access_cannot_decide(
    client, caller, human, org, create_user, session_maker, agent_server
):
    """An org admin can read org conversations elsewhere, but cannot decide."""
    conversation_id = add_conversation(session_maker, human.id, org.id)
    admin = create_user(current_org_id=org.id, email='admin@example.com')
    caller.auth = cookie_auth(admin, org.id)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 404
    assert agent_server.posts == []
    assert rows(session_maker) == []


@pytest.mark.parametrize(
    'extra',
    [
        {'actor_user_id': str(uuid.uuid4())},
        {'actor': {'type': 'human', 'user_id': str(uuid.uuid4())}},
        {'org_id': str(uuid.uuid4())},
        {'runtime_url': 'http://evil.test'},
        {'conversation_url': 'http://evil.test'},
        {'session_api_key': 'stolen'},
        {'client_decision_id': str(uuid.uuid4())},
        # The action digest comes from the runtime only.
        {'actions_digest': ACTIONS_DIGEST},
        {'actions_sha256': ACTIONS_DIGEST},
    ],
)
async def test_caller_supplied_identity_or_runtime_is_rejected(
    client, caller, human, org, session_maker, agent_server, extra
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)

    response = await client.post(
        url(conversation_id),
        json={'request_id': REQUEST_ID, 'accept': True, **extra},
    )

    assert response.status_code == 422
    assert agent_server.posts == []
    assert rows(session_maker) == []


# --- Retries, concurrency and prior decisions ---


async def test_retry_by_same_principal_keeps_one_attributed_decision(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    body = {'request_id': REQUEST_ID, 'accept': True}

    first = await client.post(url(conversation_id), json=body)
    second = await client.post(url(conversation_id), json=body)

    assert first.status_code == second.status_code == 200
    assert second.json()['attribution'] == 'attributed'
    assert second.json()['submission_id'] == first.json()['submission_id']
    assert len(agent_server.posts) == 1
    assert [r.status for r in rows(session_maker)] == ['attributed']


async def test_timeout_after_commit_then_retry_attributes_the_first_submission(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    body = {'request_id': REQUEST_ID, 'accept': True}

    agent_server.mode = 'timeout_after_commit'
    first = await client.post(url(conversation_id), json=body)
    assert first.status_code == 504
    [pending] = rows(session_maker)
    assert pending.status == 'unknown'

    agent_server.mode = 'ok'
    retry = await client.post(url(conversation_id), json=body)

    assert retry.status_code == 200
    assert retry.json()['attribution'] == 'attributed'
    # The commit belongs to the first submission, which the record echoes.
    assert retry.json()['submission_id'] == str(pending.id)
    statuses = {r.id: r.status for r in rows(session_maker)}
    assert statuses[pending.id] == 'attributed'
    assert sorted(statuses.values()) == ['attributed', 'superseded']


async def test_timeout_before_commit_then_retry_attributes_the_retry(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    body = {'request_id': REQUEST_ID, 'accept': True}

    agent_server.mode = 'timeout_before_commit'
    assert (await client.post(url(conversation_id), json=body)).status_code == 504
    agent_server.mode = 'ok'
    retry = await client.post(url(conversation_id), json=body)

    assert retry.json()['attribution'] == 'attributed'
    first, second = rows(session_maker)
    assert (first.status, second.status) == ('unknown', 'attributed')
    assert retry.json()['submission_id'] == str(second.id)


async def test_prior_direct_decision_is_not_ascribed_to_enterprise_retry(
    client, caller, human, org, session_maker, agent_server
):
    """Someone decided straight against the agent server first; the same
    decision submitted later through Enterprise returns that record."""
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.commit_directly(REQUEST_ID, accept=True)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 200
    assert response.json()['attribution'] == 'not_attributed'
    assert response.json()['actor'] is None
    assert [r.status for r in rows(session_maker)] == ['not_attributed']


@pytest.mark.parametrize(
    'capabilities, info_changes',
    [
        # SDK v10 alone: confirmation records, no mode booleans, no managed
        # capabilities.
        ([], {'explicit_confirmation': None, 'managed_confirmation': None}),
        # One half of the capabilities is not enough.
        ([CLIENT_DECISION_ID_CAPABILITY], {}),
        ([MANAGED_MODE_CAPABILITY], {}),
        # Capable agent server, but this conversation is not managed.
        (MANAGED, {'managed_confirmation': False}),
        (MANAGED, {'managed_confirmation': None}),
        # Managed claimed without an authoritative explicit flag.
        (MANAGED, {'explicit_confirmation': None}),
        (MANAGED, {'explicit_confirmation': 'true'}),
        # Not explicit: the legacy path, never the attributed one.
        (MANAGED, {'explicit_confirmation': False, 'managed_confirmation': False}),
        # Records missing although everything else claims managed.
        (MANAGED, {'confirmation_records': None}),
    ],
)
async def test_not_managed_runtime_gets_no_decision(
    client, caller, human, org, session_maker, agent_server, capabilities, info_changes
):
    """Never forward a decision that could not be attributed."""
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.capabilities = capabilities
    for key, value in info_changes.items():
        if value is None:
            agent_server.info.pop(key, None)
        else:
            agent_server.info[key] = value

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 409
    assert agent_server.posts == []
    assert rows(session_maker) == []


async def test_unreadable_snapshot_gets_no_decision(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.info_status = 500

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 502
    assert agent_server.posts == []
    assert rows(session_maker) == []


async def test_pre_explicit_success_only_response_is_not_attributed(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.mode = 'legacy'

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.json()['attribution'] == 'not_attributed'
    assert [r.status for r in rows(session_maker)] == ['not_attributed']


async def test_opposite_decision_conflicts(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.commit_directly(REQUEST_ID, accept=True)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': False}
    )

    assert response.status_code == 409
    assert [r.status for r in rows(session_maker)] == ['conflict']


async def test_decision_committed_by_another_principal_is_not_relabelled(
    client, caller, human, service_account, org, session_maker, agent_server
):
    """Another principal's submission was recorded and committed (its
    response was lost). The current caller's identical submission returns
    that record: the commit stays with the first principal."""
    conversation_id = add_conversation(session_maker, human.id, org.id)
    earlier = ToolConfirmationDecision(
        org_id=org.id,
        conversation_id=str(conversation_id),
        request_id=REQUEST_ID,
        decision='accept',
        actor_type='service_account',
        actor_user_id=service_account.id,
        credential='api_key',
        api_key_id=7,
        status='pending',
    )
    with session_maker() as session:
        session.add(earlier)
        session.commit()
        session.refresh(earlier)
        earlier_id = earlier.id
    agent_server._commit(REQUEST_ID, True, str(earlier_id))
    caller.auth = cookie_auth(human, org.id)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 200
    assert response.json()['attribution'] == 'superseded'
    assert response.json()['actor'] is None
    statuses = {r.id: (r.status, r.actor_user_id) for r in rows(session_maker)}
    assert statuses[earlier_id] == ('attributed', service_account.id)
    assert ('superseded', human.id) in statuses.values()


async def test_already_attributed_to_another_principal_is_a_conflict(
    client, caller, human, service_account, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    with session_maker() as session:
        session.add(
            ToolConfirmationDecision(
                org_id=org.id,
                conversation_id=str(conversation_id),
                request_id=REQUEST_ID,
                decision='accept',
                actor_type='service_account',
                actor_user_id=service_account.id,
                credential='api_key',
                status='attributed',
            )
        )
        session.commit()
    caller.auth = cookie_auth(human, org.id)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 409
    assert agent_server.posts == []
    assert len(rows(session_maker)) == 1


# --- Confirmation state (the snapshot the web client decides from) ---


def state_url(conversation_id) -> str:
    return f'/api/v1/app-conversations/{conversation_id}/confirmation-state'


async def test_state_reports_managed_pending_request_from_server_side_snapshot(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.info['confirmation_records'] = [
        pending_record(
            arguments={'command': 'rm -rf /secret'}, reason='free text', secret='x'
        )
    ]

    response = await client.get(state_url(conversation_id))

    assert response.status_code == 200, response.text
    assert response.json() == {
        'mode': 'managed',
        'pending': {
            'request_id': REQUEST_ID,
            'action_ids': ['a-1'],
            'tool_call_ids': ['t-1'],
        },
    }
    # Read on the server with the sandbox key; nothing else is passed through.
    [info_request] = agent_server.info_requests
    assert info_request.headers['X-Session-API-Key'] == SESSION_KEY
    assert 'rm -rf' not in response.text and 'free text' not in response.text


@pytest.mark.parametrize(
    'records',
    [
        [],
        # Only the last record counts, even when an earlier one looks pending.
        [pending_record('old'), pending_record(REQUEST_ID, decision='accept')],
        [pending_record(requires_confirmation=False)],
        [pending_record(retired=True)],
        [pending_record(retired='yes')],
        [pending_record(request_id='')],
        ['not-a-record'],
    ],
)
async def test_state_has_no_pending_request_unless_last_record_is_pending(
    client, caller, human, org, session_maker, agent_server, records
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.info['confirmation_records'] = records

    response = await client.get(state_url(conversation_id))

    assert response.json() == {'mode': 'managed', 'pending': None}


async def test_state_uses_last_record_when_it_is_the_pending_one(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.info['confirmation_records'] = [
        pending_record('old', decision='reject'),
        pending_record('req-2'),
    ]

    response = await client.get(state_url(conversation_id))

    assert response.json()['pending']['request_id'] == 'req-2'


async def test_state_reports_v10_runtime_as_unsupported(
    client, caller, human, org, session_maker, agent_server
):
    """Explicit records without the managed contract: the client must not
    decide, directly or through Enterprise."""
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.capabilities = []
    agent_server.info.pop('explicit_confirmation')
    agent_server.info.pop('managed_confirmation')

    response = await client.get(state_url(conversation_id))

    assert response.json()['mode'] == 'unsupported'
    assert response.json()['pending']['request_id'] == REQUEST_ID


@pytest.mark.parametrize(
    'capabilities, info, expected',
    [
        # Authoritatively not explicit: the legacy path.
        ([], {'explicit_confirmation': False, 'confirmation_records': []}, 'legacy'),
        ([], {'explicit_confirmation': False}, 'legacy'),
        (
            MANAGED,
            {'explicit_confirmation': False, 'managed_confirmation': False},
            'legacy',
        ),
        # An empty records list proves nothing either way.
        ([], {'confirmation_records': []}, 'unsupported'),
        (MANAGED, {'confirmation_records': []}, 'unsupported'),
        # No authoritative flag at all (pre-explicit or v10): fail closed.
        ([], {}, 'unsupported'),
        # Contradictions fail closed.
        (
            MANAGED,
            {
                'explicit_confirmation': False,
                'managed_confirmation': True,
                'confirmation_records': [],
            },
            'unsupported',
        ),
        ([], {'explicit_confirmation': 'false'}, 'unsupported'),
        # Explicit and managed, with an empty list: managed, nothing pending.
        (
            MANAGED,
            {
                'explicit_confirmation': True,
                'managed_confirmation': True,
                'confirmation_records': [],
            },
            'managed',
        ),
    ],
)
async def test_state_mode_comes_from_authoritative_flags_only(
    client,
    caller,
    human,
    org,
    session_maker,
    agent_server,
    capabilities,
    info,
    expected,
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.capabilities = capabilities
    agent_server.info = {'id': 'conv', **info}

    response = await client.get(state_url(conversation_id))

    assert response.json() == {'mode': expected, 'pending': None}


async def test_state_unreadable_runtime_is_an_error(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.info_status = 503

    response = await client.get(state_url(conversation_id))

    assert response.status_code == 502


async def test_state_wrong_org_or_other_member_is_not_found(
    client, caller, human, org, create_org, create_user, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)

    caller.auth = cookie_auth(human, create_org().id)
    assert (await client.get(state_url(conversation_id))).status_code == 404
    caller.auth = cookie_auth(create_user(current_org_id=org.id), org.id)
    assert (await client.get(state_url(conversation_id))).status_code == 404
    assert agent_server.info_requests == []


async def test_state_refuses_sandbox_key(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = key_auth(
        human, org.id, name='__SYSTEM__:OPENHANDS_API_KEY', account_type='human'
    )

    assert (await client.get(state_url(conversation_id))).status_code == 403
    assert agent_server.info_requests == []


def test_pending_derivation_ignores_non_list_records():
    assert current_pending_confirmation(None) is None
    assert current_pending_confirmation({'request_id': REQUEST_ID}) is None


# --- Response shape and transport outcomes ---


@pytest.mark.parametrize(
    'mode',
    [
        # v2's mistaken flat shape: a record without the ConfirmationResponse
        # wrapper is not trusted.
        'flat_record',
        'success_false',
    ],
)
async def test_unexpected_response_shape_is_unknown_not_attributed(
    client, caller, human, org, session_maker, agent_server, mode
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.mode = mode

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 502
    assert [r.status for r in rows(session_maker)] == ['unknown']


async def test_wrapped_record_without_decision_id_is_unknown(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)

    def no_decision_id(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith('/events/respond_to_confirmation'):
            agent_server.posts.append(request)
            return httpx.Response(
                200, json={'success': True, 'record': {'request_id': REQUEST_ID}}
            )
        return original(request)

    original = agent_server.handle
    agent_server.handle = no_decision_id  # type: ignore[method-assign]

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 502
    assert [r.status for r in rows(session_maker)] == ['unknown']


async def test_429_after_commit_then_retry_attributes_the_original_submitter(
    client, caller, human, org, session_maker, agent_server
):
    """The SDK committed the approval, then had no capacity to schedule the
    run and answered 429. The retry's record echoes the first submission."""
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    body = {'request_id': REQUEST_ID, 'accept': True}

    agent_server.mode = '429_after_commit'
    first = await client.post(url(conversation_id), json=body)

    assert first.status_code == 429
    assert first.headers['Retry-After'] == '2'
    [original] = rows(session_maker)
    assert original.status == 'unknown'
    assert agent_server.records[REQUEST_ID]['client_decision_id'] == str(original.id)

    agent_server.mode = 'ok'
    retry = await client.post(url(conversation_id), json=body)

    assert retry.status_code == 200
    assert retry.json()['attribution'] == 'attributed'
    assert retry.json()['submission_id'] == str(original.id)
    assert retry.json()['actor']['user_id'] == str(human.id)
    statuses = {r.id: (r.status, r.actor_user_id) for r in rows(session_maker)}
    assert statuses[original.id] == ('attributed', human.id)
    assert sorted(status for status, _ in statuses.values()) == [
        'attributed',
        'superseded',
    ]


async def test_429_before_commit_then_retry_attributes_the_retry(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    body = {'request_id': REQUEST_ID, 'accept': True}

    agent_server.mode = '429_before_commit'
    assert (await client.post(url(conversation_id), json=body)).status_code == 429
    agent_server.mode = 'ok'
    retry = await client.post(url(conversation_id), json=body)

    first, second = rows(session_maker)
    assert (first.status, second.status) == ('unknown', 'attributed')
    assert retry.json()['submission_id'] == str(second.id)


# --- App Server attestation (SDK v11) ---


async def test_attestation_wire_format_is_es256_with_kid_and_bound_claims(
    client, caller, human, org, session_maker, agent_server, signer
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    before = int(time.time())

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': False}
    )

    assert response.status_code == 200, response.text
    [post] = agent_server.posts
    token = post.headers[CONFIRMATION_ATTESTATION_HEADER]
    assert token.count('.') == 2
    assert jwt.get_unverified_header(token) == {
        'alg': 'ES256',
        'kid': 'test-kid',
        'typ': 'JWT',
    }
    claims = verify_attestation(token, signer.public_jwks())
    assert set(claims) == CLAIM_NAMES
    assert claims['conversation_id'] == str(conversation_id)
    assert claims['request_id'] == REQUEST_ID
    assert claims['accept'] is False
    assert claims['client_decision_id'] == response.json()['submission_id']
    assert before < claims['exp'] <= int(time.time()) + MAX_TTL_SECONDS
    # The session key still routes access; both headers go on the request.
    assert post.headers['X-Session-API-Key'] == SESSION_KEY
    # The public JWKS has no private part.
    assert all('d' not in key for key in signer.public_jwks()['keys'])


async def test_every_attempt_carries_its_own_attestation(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.mode = 'timeout_before_commit'
    first = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )
    agent_server.mode = 'ok'
    second = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert (first.status_code, second.status_code) == (504, 200)
    tokens = [p.headers[CONFIRMATION_ATTESTATION_HEADER] for p in agent_server.posts]
    assert len(tokens) == 2 and tokens[0] != tokens[1]
    ids = [
        jwt.decode(t, options={'verify_signature': False})['client_decision_id']
        for t in tokens
    ]
    assert ids == [sent_payload(p)['client_decision_id'] for p in agent_server.posts]
    assert ids[0] != ids[1]


async def test_runtime_refuses_attestation_from_an_untrusted_key(
    client, caller, human, org, session_maker, agent_server
):
    """A signer whose key the agent server does not trust commits nothing."""
    agent_server.jwks = ephemeral_signer().public_jwks()  # same kid, other key
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 502
    assert agent_server.records == {}
    [row] = rows(session_maker)
    assert row.status == 'rejected'


async def test_runtime_refuses_attestation_with_an_unknown_kid(
    client, caller, human, org, session_maker, agent_server, signer
):
    jwks = signer.public_jwks()
    jwks['keys'][0]['kid'] = 'rotated-away'
    agent_server.jwks = jwks
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 502
    assert agent_server.records == {}
    assert [r.status for r in rows(session_maker)] == ['rejected']


async def test_without_signer_managed_decisions_stay_disabled(
    app, client, caller, human, org, session_maker, agent_server
):
    """Absent or invalid signer configuration: nothing claims a submission id
    under the session key alone, and nothing is sent unsigned."""
    app.dependency_overrides[get_attestation_signer] = lambda: None
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)

    state = await client.get(state_url(conversation_id))
    decision = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert state.json()['mode'] == 'unsupported'
    assert decision.status_code == 409
    assert agent_server.posts == []
    assert rows(session_maker) == []


async def test_misconfigured_signer_from_env_disables_managed_decisions(
    app, client, caller, human, org, session_maker, agent_server, monkeypatch
):
    """The real dependency, with only one of the two settings present."""
    from server.auth import confirmation_attestation

    del app.dependency_overrides[get_attestation_signer]
    monkeypatch.setenv(confirmation_attestation.KEY_ID_ENV, 'kid-only')
    monkeypatch.delenv(confirmation_attestation.PRIVATE_KEY_ENV, raising=False)
    confirmation_attestation.get_confirmation_attestation_signer.cache_clear()
    try:
        conversation_id = add_conversation(session_maker, human.id, org.id)
        caller.auth = cookie_auth(human, org.id)
        state = await client.get(state_url(conversation_id))
        decision = await client.post(
            url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
        )
    finally:
        confirmation_attestation.get_confirmation_attestation_signer.cache_clear()

    assert state.json()['mode'] == 'unsupported'
    assert decision.status_code == 409
    assert agent_server.posts == []
    assert rows(session_maker) == []


async def test_signing_failure_sends_nothing_and_marks_the_row_not_sent(
    app, client, caller, human, org, session_maker, agent_server, signer
):
    class BrokenSigner:
        def sign(self, **_):
            raise RuntimeError('hsm unavailable')

    app.dependency_overrides[get_attestation_signer] = lambda: BrokenSigner()
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 503
    assert agent_server.posts == []
    [row] = rows(session_maker)
    assert row.status == 'not_sent'
    # A not_sent row can never be attributed by a later echo.
    app.dependency_overrides[get_attestation_signer] = lambda: signer
    retry = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )
    assert retry.status_code == 200
    statuses = {str(r.id): r.status for r in rows(session_maker)}
    assert statuses[str(row.id)] == 'not_sent'
    assert statuses[retry.json()['submission_id']] == 'attributed'


# --- Runtime isolation (the signing key's boundary) ---


async def test_runtime_sharing_app_server_account_gets_no_managed_decision(
    client, caller, human, org, session_maker, agent_server, resolver
):
    """Process-mode agents share the App Server's OS account: scrubbing the
    signer settings from their environment is not a key boundary, so the
    runtime is unsupported even with a full managed contract and a signer."""
    resolver.isolated = False
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)

    state = await client.get(state_url(conversation_id))
    decision = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert state.json()['mode'] == 'unsupported'
    assert decision.status_code == 409
    assert agent_server.posts == []
    assert rows(session_maker) == []


def test_runtime_target_defaults_to_not_isolated():
    assert RuntimeTarget('http://x', None).isolated_from_app_server is False


@pytest.mark.parametrize(
    ('injector_name', 'isolated'),
    [
        ('K8sAgentSandboxServiceInjector', True),
        # Isolated hosts, but no verified managed launch path yet.
        ('RemoteSandboxServiceInjector', False),
        ('E2BSandboxServiceInjector', False),
        ('ProcessSandboxServiceInjector', False),
        ('DockerSandboxServiceInjector', False),
        ('SomethingNewSandboxServiceInjector', False),
    ],
)
def test_only_reviewed_sandbox_topologies_are_isolated(injector_name, isolated):
    injector = type(injector_name, (), {})()
    with patch(
        'server.routes.tool_confirmation_decisions.get_global_config',
        return_value=SimpleNamespace(sandbox=injector),
    ):
        assert sandbox_isolated_from_app_server() is isolated


def test_unconfigured_sandbox_is_not_isolated():
    with patch(
        'server.routes.tool_confirmation_decisions.get_global_config',
        return_value=SimpleNamespace(sandbox=None),
    ):
        assert sandbox_isolated_from_app_server() is False


async def test_state_treats_an_explicitly_unretired_record_as_pending(
    client, caller, human, org, session_maker, agent_server
):
    agent_server.info['confirmation_records'] = [pending_record(retired=False)]
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)

    response = await client.get(state_url(conversation_id))

    assert response.json()['pending']['request_id'] == REQUEST_ID


# --- Managed launch provider (registered by saas_server when opted in) ---


def _with_sandbox(injector_name: str):
    return patch(
        'server.routes.tool_confirmation_decisions.get_global_config',
        return_value=SimpleNamespace(sandbox=type(injector_name, (), {})()),
    )


def _with_signer(signer):
    return patch(
        'server.routes.tool_confirmation_decisions.get_confirmation_attestation_signer',
        return_value=signer,
    )


def test_launch_provider_hands_out_the_signers_public_jwks_only(signer):
    with _with_sandbox('K8sAgentSandboxServiceInjector'), _with_signer(signer):
        launch = managed_confirmation_launch()

    assert launch is not None
    assert launch.key_id == signer.key_id
    assert launch.jwks == signer.public_jwks()
    env = launch.env()
    assert env['OH_MANAGED_CONFIRMATION'] == '1'
    [key] = json.loads(env['OH_CONFIRMATION_ATTESTATION_JWKS'])['keys']
    assert 'd' not in key
    assert all('PRIVATE' not in value for value in env.values())


@pytest.mark.parametrize(
    'injector_name',
    [
        'ProcessSandboxServiceInjector',
        'DockerSandboxServiceInjector',
        'RemoteSandboxServiceInjector',
        'E2BSandboxServiceInjector',
    ],
)
def test_launch_provider_declines_unproven_topologies(signer, injector_name):
    with _with_sandbox(injector_name), _with_signer(signer):
        assert managed_confirmation_launch() is None


def test_launch_provider_declines_without_a_signer():
    with _with_sandbox('K8sAgentSandboxServiceInjector'), _with_signer(None):
        assert managed_confirmation_launch() is None


# --- Action-batch digest (SDK v13 recovery) ---


def claims_of(post: httpx.Request) -> dict:
    return jwt.decode(
        post.headers[CONFIRMATION_ATTESTATION_HEADER],
        options={'verify_signature': False},
    )


@pytest.mark.parametrize('accept', [True, False])
async def test_runtime_actions_digest_is_bound_into_the_attestation(
    client, caller, human, org, session_maker, agent_server, signer, accept
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.info['confirmation_records'] = [
        pending_record(actions_digest=ACTIONS_DIGEST)
    ]

    response = await client.post(
        url(conversation_id),
        json={'request_id': REQUEST_ID, 'accept': accept, 'reason': 'why'},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body['attribution'] == 'attributed'
    # The response shape is unchanged: no digest is returned to the browser.
    assert ACTIONS_DIGEST not in response.text
    [post] = agent_server.posts
    claims = verify_attestation(
        post.headers[CONFIRMATION_ATTESTATION_HEADER], signer.public_jwks()
    )
    assert claims == {
        'conversation_id': str(conversation_id),
        'request_id': REQUEST_ID,
        'accept': accept,
        'client_decision_id': body['submission_id'],
        'exp': claims['exp'],
        'actions_sha256': ACTIONS_DIGEST,
    }
    # The JSON body is the same as before; the digest travels signed only.
    assert set(sent_payload(post)) == {
        'accept',
        'request_id',
        'client_decision_id',
        'reason',
    }
    [row] = rows(session_maker)
    assert row.status == 'attributed'
    stored = {c.name: getattr(row, c.key) for c in row.__table__.columns}
    assert ACTIONS_DIGEST not in map(str, stored.values())


@pytest.mark.parametrize(
    'record',
    [
        pending_record(),  # SDK v11/v12: no field at all
        pending_record(actions_digest=None),  # optional field serialized as null
    ],
)
async def test_legacy_record_without_digest_keeps_the_exact_claim_set(
    client, caller, human, org, session_maker, agent_server, record
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.info['confirmation_records'] = [record]

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 200, response.text
    assert response.json()['attribution'] == 'attributed'
    [post] = agent_server.posts
    assert set(claims_of(post)) == CLAIM_NAMES


@pytest.mark.parametrize(
    'digest',
    [
        ACTIONS_DIGEST.upper(),
        ACTIONS_DIGEST[:-1],
        ACTIONS_DIGEST + '0',
        'sha256:' + ACTIONS_DIGEST,
        ' ' + ACTIONS_DIGEST,
        'g' * 64,
        '',
        12345,
        [ACTIONS_DIGEST],
        {'sha256': ACTIONS_DIGEST},
        True,
    ],
)
async def test_malformed_runtime_digest_fails_closed(
    client, caller, human, org, session_maker, agent_server, digest
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.info['confirmation_records'] = [
        pending_record(actions_digest=digest)
    ]

    decision = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )
    state = await client.get(state_url(conversation_id))

    # Nothing recorded, nothing signed or sent, and the action is not offered.
    assert decision.status_code == 502
    assert agent_server.posts == []
    assert rows(session_maker) == []
    assert state.status_code == 200
    assert state.json()['mode'] == 'unsupported'


async def test_retry_after_lost_response_carries_the_same_runtime_digest(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    # The request is decided on the first attempt; the snapshot keeps its
    # record (now decided) with the same digest.
    agent_server.info['confirmation_records'] = [
        pending_record(actions_digest=ACTIONS_DIGEST)
    ]
    agent_server.mode = 'timeout_after_commit'
    first = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )
    agent_server.mode = 'ok'
    agent_server.info['confirmation_records'] = [
        pending_record(decision='accept', actions_digest=ACTIONS_DIGEST)
    ]
    second = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert (first.status_code, second.status_code) == (504, 200)
    assert second.json()['attribution'] == 'attributed'
    assert [claims_of(p)[ACTIONS_SHA256_CLAIM] for p in agent_server.posts] == [
        ACTIONS_DIGEST,
        ACTIONS_DIGEST,
    ]
    assert [r.status for r in rows(session_maker)].count('attributed') == 1


async def test_digest_of_another_request_is_never_borrowed(
    client, caller, human, org, session_maker, agent_server
):
    conversation_id = add_conversation(session_maker, human.id, org.id)
    caller.auth = cookie_auth(human, org.id)
    agent_server.info['confirmation_records'] = [
        pending_record('other', decision='accept', actions_digest='b' * 64),
        pending_record(),
    ]

    response = await client.post(
        url(conversation_id), json={'request_id': REQUEST_ID, 'accept': True}
    )

    assert response.status_code == 200, response.text
    [post] = agent_server.posts
    assert ACTIONS_SHA256_CLAIM not in claims_of(post)


def test_runtime_digest_lookup_uses_the_latest_record_for_the_request():
    older = pending_record(actions_digest='c' * 64)
    newer = pending_record(actions_digest=ACTIONS_DIGEST)
    assert runtime_actions_digest([older, newer], REQUEST_ID) == ACTIONS_DIGEST
    assert runtime_actions_digest([newer, 'junk'], REQUEST_ID) == ACTIONS_DIGEST
    assert runtime_actions_digest([pending_record('other')], REQUEST_ID) is None
    assert runtime_actions_digest(None, REQUEST_ID) is None
    assert runtime_actions_digest({'records': [newer]}, REQUEST_ID) is None
