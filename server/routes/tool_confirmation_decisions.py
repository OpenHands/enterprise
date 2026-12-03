"""Explicit tool-confirmation decisions submitted through the App Server.

Opt-in: registered only when ``EXPLICIT_CONFIRMATION_ATTRIBUTION_ENABLED``.

* ``GET /api/v1/app-conversations/{conversation_id}/confirmation-state`` reads
  the conversation's agent server snapshot on the server and returns the
  confirmation mode and the pending explicit request, if any (ids only).
* ``POST /api/v1/app-conversations/{conversation_id}/confirmation-decisions``
  forwards one explicit decision (``request_id`` + accept/reject) to the
  conversation's own agent server and records which verified principal
  submitted it.

Managed mode (the only mode in which a decision is forwarded) needs all of the
agent-server contract below. The SDK v10 candidate provides only parts of 1
and 2, so against it the mode is ``unsupported`` and nothing is forwarded:

1. ``GET /api/conversations/{id}`` returns ``explicit_confirmation`` (bool),
   the effective ``managed_confirmation`` (bool) and an ordered
   ``confirmation_records`` list; the last record is the current one, pending
   when ``requires_confirmation`` is true, ``decision`` is absent and it is
   not ``retired``. Records alone never decide explicit vs legacy: an upgraded
   agent server may report an empty list in either mode.
2. ``respond_to_confirmation`` answers ``ConfirmationResponse``
   (``{"success": true, "record": {...}}``). It may commit a decision and
   then answer 429 when it cannot schedule the run; that outcome is unknown
   and retryable.
3. ``GET /server_info`` lists ``CLIENT_DECISION_ID_CAPABILITY``:
   ``client_decision_id`` is stored atomically with the decision it commits
   and echoed in every record returned (also for an identical retry).
4. ``GET /server_info`` lists ``MANAGED_MODE_CAPABILITY``: while
   ``managed_confirmation`` is true the agent server refuses an explicit
   decision unless it carries an ``X-Confirmation-Attestation`` JWS (ES256)
   signed by the App Server's private key and binding the conversation,
   request, decision and ``client_decision_id``
   (``server/auth/confirmation_attestation.py``). The browser holds the
   session key but not that private key. Without a configured signer, managed
   decisions stay disabled.
5. The agent server runs in a topology that is both isolated from the App
   Server and has a verified managed launch path
   (``ISOLATED_SANDBOX_SERVICES``: Kubernetes agent pods only; see
   ``openhands/app_server/sandbox/managed_confirmation.py``). Removing the
   signer settings from a launched sandbox's environment
   (``APP_SERVER_ONLY_ENV_VARS``) only prevents accidental forwarding. It is
   not a private-key boundary for an agent that shares the App Server's
   account. So process sandboxes are ``unsupported``. Docker, remote runtime
   and E2B stay ``unsupported`` until their topology and launch path are
   proven: no decision is forwarded.

Trust rules:

* The principal comes from server authentication only: a human browser session
  (``human``) or a service account's own API key (``service_account``). The
  sandbox-injected keys (``OPENHANDS_API_KEY``, ``MCP_API_KEY``) are refused,
  so an agent cannot approve its own tool calls through this route. Human API
  keys and every other credential are refused until they are supported
  explicitly.
* The body names only the request and the decision; extra fields (an actor,
  org, runtime URL or session key) are rejected. The conversation, its org and
  its agent server are resolved on the server, and the caller must own the
  conversation in their effective org, like every other conversation write.
* A submission row is committed *before* the forward. It is ``attributed``
  only when the agent server's decision record echoes that row's id as
  ``client_decision_id``. A record without the echo (an older agent server, or
  a decision someone made directly against the agent server, then returned
  again for an identical retry) is never ascribed to the caller.
* Action-batch binding (SDK v13 recovery, optional): when the agent server's
  latest confirmation record for the request carries ``actions_digest``, the
  attestation also carries it as ``actions_sha256``. It is read from the
  agent server's conversation info, which Enterprise fetches itself; the body
  cannot supply it. A malformed digest fails closed (nothing recorded or
  sent). A record without the field (older SDKs) leaves the attestation
  exactly as before.

Not stored: the free-text ``reason`` (forwarded only), tool arguments, the
action digest and the sandbox session key.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncGenerator, Protocol, cast
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from openhands.app_server.config import (
    get_app_conversation_info_service,
    get_global_config,
    get_httpx_client,
    get_sandbox_service,
)
from openhands.app_server.sandbox.managed_confirmation import (
    ManagedConfirmationLaunch,
)
from openhands.app_server.sandbox.sandbox_models import AGENT_SERVER, SandboxStatus
from openhands.app_server.user_auth.user_auth import AuthType, UserAuth, get_user_auth
from openhands.app_server.utils.docker_utils import sandbox_url_for_app_server
from server.auth.confirmation_attestation import (
    CONFIRMATION_ATTESTATION_HEADER,
    ConfirmationAttestationSigner,
    get_confirmation_attestation_signer,
    is_actions_sha256,
)
from server.auth.saas_user_auth import SaasUserAuth
from storage.api_key_store import ApiKeyStore
from storage.tool_confirmation_decision import (
    ACTOR_HUMAN,
    ACTOR_SERVICE_ACCOUNT,
    CREDENTIAL_API_KEY,
    CREDENTIAL_SESSION,
    DECISION_ACCEPT,
    DECISION_REJECT,
    STATUS_ATTRIBUTED,
    STATUS_CONFLICT,
    STATUS_NOT_ATTRIBUTED,
    STATUS_NOT_SENT,
    STATUS_REJECTED,
    STATUS_SUPERSEDED,
    STATUS_UNKNOWN,
    ToolConfirmationDecision,
)
from storage.tool_confirmation_decision_store import (
    ConversationScope,
    DecisionActor,
    ToolConfirmationDecisionStore,
)
from storage.user_store import UserStore
from utils.identity import display_name_for_user

logger = logging.getLogger(__name__)

# Agent-server capability (``GET /server_info`` -> ``capabilities``) saying the
# respond_to_confirmation endpoint accepts ``client_decision_id``, stores the
# value of the submission that committed the decision, and returns it in the
# decision record, including when it returns an existing record. Without it
# the App Server cannot tell its own commit from an earlier identical one, so
# nothing is attributed.
CLIENT_DECISION_ID_CAPABILITY = 'confirmation_client_decision_id_v1'
# Agent-server capability for the managed-mode guard: in a conversation whose
# info reports ``managed_confirmation: true``, explicit decisions without a
# ``client_decision_id`` are refused.
MANAGED_MODE_CAPABILITY = 'confirmation_managed_mode_v1'
MANAGED_CAPABILITIES = frozenset(
    {CLIENT_DECISION_ID_CAPABILITY, MANAGED_MODE_CAPABILITY}
)

# Confirmation modes reported to the web client.
MODE_MANAGED = 'managed'  # decide through the App Server only
MODE_LEGACY = 'legacy'  # positively pre-explicit agent server: direct path
MODE_UNSUPPORTED = 'unsupported'  # explicit, but not attributable: no decision

MCP_API_KEY_NAME = 'MCP_API_KEY'
FORWARD_TIMEOUT_SECONDS = 30.0
SERVER_INFO_TIMEOUT_SECONDS = 10.0

store = ToolConfirmationDecisionStore()

tool_confirmation_decisions_router = APIRouter(
    prefix='/api/v1/app-conversations', tags=['Conversations']
)


class ConfirmationDecisionRequest(BaseModel):
    # Anything but these fields is refused, so a caller cannot name an actor,
    # an org, a runtime URL or a session key.
    model_config = ConfigDict(extra='forbid')

    request_id: str = Field(min_length=1, max_length=255)
    accept: bool
    # Forwarded to the agent server, never stored or logged here.
    reason: str | None = Field(default=None, max_length=2000)


class PendingConfirmationResponse(BaseModel):
    """The current explicit request. Ids only: no tool arguments or reasons."""

    request_id: str
    action_ids: list[str]
    tool_call_ids: list[str]


class ConfirmationStateResponse(BaseModel):
    # ``managed``: decide via confirmation-decisions with ``pending.request_id``.
    # ``legacy``: the agent server predates explicit confirmation records.
    # ``unsupported``: explicit records without the managed-mode contract;
    # the web client must not decide (directly or here).
    mode: str
    pending: PendingConfirmationResponse | None = None


class DecisionActorResponse(BaseModel):
    type: str
    user_id: str | None
    display_name: str | None


class ConfirmationDecisionResponse(BaseModel):
    request_id: str
    decision: str
    # This submission's id (also the ``client_decision_id`` sent).
    submission_id: str
    # ``attributed``: this submission committed the decision and ``actor`` is
    # who decided. Any other value: ``actor`` is null; the decision may have
    # been made by someone else, directly against the agent server, or not
    # at all (``unknown``).
    attribution: str
    sdk_decision_id: str | None = None
    decided_at: datetime | None = None
    actor: DecisionActorResponse | None = None


# --- Principal ---


def resolve_decision_actor(user_auth: UserAuth) -> DecisionActor:
    """The verified principal for a decision, or 403.

    Only server-side authentication is read; nothing comes from the request
    body or headers the caller controls.
    """
    if not isinstance(user_auth, SaasUserAuth) or not user_auth.user_id:
        raise _unsupported_principal()
    try:
        user_id = UUID(user_auth.user_id)
    except ValueError:
        raise _unsupported_principal() from None

    auth_type = user_auth.get_auth_type()
    if auth_type == AuthType.COOKIE and not user_auth.is_service_account():
        return DecisionActor(ACTOR_HUMAN, user_id, CREDENTIAL_SESSION, None)
    if (
        auth_type == AuthType.BEARER
        and user_auth.is_service_account()
        and user_auth.api_key_id is not None
        and not _is_sandbox_key(user_auth.api_key_name)
    ):
        return DecisionActor(
            ACTOR_SERVICE_ACCOUNT, user_id, CREDENTIAL_API_KEY, user_auth.api_key_id
        )
    raise _unsupported_principal()


def _is_sandbox_key(key_name: str | None) -> bool:
    """Keys injected into sandboxes: whoever runs there can use them."""
    return ApiKeyStore.is_system_key_name(key_name) or key_name == MCP_API_KEY_NAME


def _unsupported_principal() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail='This credential cannot submit tool confirmation decisions',
    )


# --- Runtime resolution (overridable in tests) ---


# Sandbox services whose agent servers cannot read the App Server's process
# environment or files (separate pods) *and* whose launch path is verified to
# deliver the managed-confirmation settings. Allowlist; anything else
# (process, Docker, remote runtime, E2B, unknown or unconfigured) is not.
ISOLATED_SANDBOX_SERVICES = frozenset({'K8sAgentSandboxServiceInjector'})


def sandbox_isolated_from_app_server() -> bool:
    """Whether the configured sandbox topology keeps agents away from the
    App Server's signing key. Exact class names only: a subclass or a new
    service type stays unsupported until it is reviewed."""
    injector = get_global_config().sandbox
    return type(injector).__name__ in ISOLATED_SANDBOX_SERVICES


def managed_confirmation_launch() -> ManagedConfirmationLaunch | None:
    """The launch provider Enterprise registers when managed launch is opted
    in: the public JWKS of the configured signer, for an isolated topology
    only. ``None`` (an unmanaged launch) otherwise. Never the private key."""
    if not sandbox_isolated_from_app_server():
        return None
    signer = get_confirmation_attestation_signer()
    if signer is None:
        return None
    return ManagedConfirmationLaunch(key_id=signer.key_id, jwks=signer.public_jwks())


@dataclass(frozen=True)
class RuntimeTarget:
    agent_server_url: str
    session_api_key: str | None
    # Fail closed: only a resolver that checked the topology sets it.
    isolated_from_app_server: bool = False


class RuntimeResolver(Protocol):
    async def resolve(self, conversation_id: UUID) -> RuntimeTarget: ...


class AppServerRuntimeResolver:
    """The conversation's current agent server, from the App Server's records.

    The conversation is read through the request's (owner and org scoped)
    conversation service, so this cannot reach another user's runtime.
    """

    def __init__(self, request: Request) -> None:
        self.request = request

    async def resolve(self, conversation_id: UUID) -> RuntimeTarget:
        state = self.request.state
        async with get_app_conversation_info_service(
            state, self.request
        ) as info_service:
            info = await info_service.get_app_conversation_info(conversation_id)
        if info is None:
            raise _conversation_not_found()
        async with get_sandbox_service(state, self.request) as sandbox_service:
            sandbox = await sandbox_service.get_sandbox(info.sandbox_id)
        if sandbox is None:
            raise _conversation_not_found()
        if sandbox.status == SandboxStatus.MISSING:
            raise HTTPException(status.HTTP_410_GONE, 'Conversation is archived.')
        if sandbox.status != SandboxStatus.RUNNING:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f'Sandbox is {sandbox.status.value}; resume it before deciding.',
            )
        url = next(
            (u.url for u in sandbox.exposed_urls or [] if u.name == AGENT_SERVER),
            None,
        )
        if not url:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, 'Agent server URL not found.'
            )
        return RuntimeTarget(
            agent_server_url=sandbox_url_for_app_server(url),
            session_api_key=sandbox.session_api_key,
            isolated_from_app_server=sandbox_isolated_from_app_server(),
        )


async def get_runtime_resolver(request: Request) -> RuntimeResolver:
    return AppServerRuntimeResolver(request)


async def get_attestation_signer() -> ConfirmationAttestationSigner | None:
    """The App Server's attestation signer, or ``None`` (fail closed).

    A ``client_decision_id`` claims that Enterprise authenticated the decider,
    so it never reaches the agent server under the session key alone (the
    browser holds that key too): every forward carries a fresh attestation.
    """
    return get_confirmation_attestation_signer()


async def get_decision_http_client(
    request: Request,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    async with get_httpx_client(request.state, request) as client:
        yield client


def _conversation_not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, 'Conversation not found')


# --- Routes ---


async def _authorize(
    conversation_id: UUID, user_auth: UserAuth
) -> tuple[DecisionActor, ConversationScope]:
    """The verified principal and the conversation it owns in its org, or 403/404."""
    actor = resolve_decision_actor(user_auth)
    effective_org_id = await cast(SaasUserAuth, user_auth).get_effective_org_id()
    scope = await store.get_conversation_scope(str(conversation_id))
    if (
        scope is None
        or effective_org_id is None
        or scope.org_id != effective_org_id
        or scope.owner_user_id != actor.user_id
    ):
        # Same answer for "absent", "other org" and "not yours".
        raise _conversation_not_found()
    return actor, scope


@tool_confirmation_decisions_router.get(
    '/{conversation_id}/confirmation-state',
    response_model=ConfirmationStateResponse,
)
async def get_confirmation_state(
    conversation_id: UUID,
    user_auth: UserAuth = Depends(get_user_auth),
    runtime_resolver: RuntimeResolver = Depends(get_runtime_resolver),
    http_client: httpx.AsyncClient = Depends(get_decision_http_client),
    signer: ConfirmationAttestationSigner | None = Depends(get_attestation_signer),
) -> ConfirmationStateResponse:
    await _authorize(conversation_id, user_auth)
    target = await runtime_resolver.resolve(conversation_id)
    capabilities = await _runtime_capabilities(http_client, target)
    info = await _runtime_conversation_info(http_client, target, conversation_id)
    if capabilities is None or info is None:
        raise _snapshot_unavailable()
    mode = confirmation_mode(capabilities, info)
    if mode == MODE_MANAGED and (signer is None or not target.isolated_from_app_server):
        # The decision endpoint would refuse: do not offer the action.
        mode = MODE_UNSUPPORTED
    pending = current_pending_confirmation(info.get('confirmation_records'))
    if mode == MODE_MANAGED and pending is not None:
        try:
            runtime_actions_digest(
                info.get('confirmation_records'), pending.request_id
            )
        except MalformedActionsDigestError:
            # The decision endpoint would refuse: do not offer the action.
            logger.warning('tool_confirmation_actions_digest_malformed')
            mode = MODE_UNSUPPORTED
    return ConfirmationStateResponse(
        mode=mode, pending=pending if mode != MODE_LEGACY else None
    )


@tool_confirmation_decisions_router.post(
    '/{conversation_id}/confirmation-decisions',
    response_model=ConfirmationDecisionResponse,
)
async def submit_confirmation_decision(
    conversation_id: UUID,
    body: ConfirmationDecisionRequest,
    user_auth: UserAuth = Depends(get_user_auth),
    runtime_resolver: RuntimeResolver = Depends(get_runtime_resolver),
    http_client: httpx.AsyncClient = Depends(get_decision_http_client),
    signer: ConfirmationAttestationSigner | None = Depends(get_attestation_signer),
) -> ConfirmationDecisionResponse:
    actor, scope = await _authorize(conversation_id, user_auth)
    conversation_key = str(conversation_id)
    decision = DECISION_ACCEPT if body.accept else DECISION_REJECT

    attributed = await store.get_attributed(conversation_key, body.request_id)
    if attributed is not None:
        if (
            attributed.actor_user_id == actor.user_id
            and attributed.decision == decision
        ):
            # Retry of a decision this principal already committed.
            return await _response(attributed, STATUS_ATTRIBUTED)
        raise HTTPException(
            status.HTTP_409_CONFLICT, 'This request has already been decided.'
        )

    target = await runtime_resolver.resolve(conversation_id)
    capabilities = await _runtime_capabilities(http_client, target)
    info = await _runtime_conversation_info(http_client, target, conversation_id)
    if capabilities is None or info is None:
        raise _snapshot_unavailable()
    if (
        confirmation_mode(capabilities, info) != MODE_MANAGED
        or signer is None
        or not target.isolated_from_app_server
    ):
        # Never forward a decision the agent server could not attribute, and
        # never fall back to an unattributed one. Nothing is recorded.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            'This conversation does not support attributed confirmation decisions.',
        )
    try:
        # From the agent server's own snapshot, never from the request body.
        actions_sha256 = runtime_actions_digest(
            info.get('confirmation_records'), body.request_id
        )
    except MalformedActionsDigestError:
        # Fail closed before anything is recorded or sent.
        logger.warning('tool_confirmation_actions_digest_malformed')
        raise _snapshot_unavailable() from None

    row = await store.create_pending(
        org_id=scope.org_id,
        conversation_id=conversation_key,
        request_id=body.request_id,
        decision=decision,
        actor=actor,
    )
    try:
        attestation = signer.sign(
            conversation_id=conversation_id,
            request_id=body.request_id,
            accept=body.accept,
            client_decision_id=row.id,
            actions_sha256=actions_sha256,
        )
    except Exception:
        # Nothing was sent: the row can never be committed or echoed.
        await _finish(row, STATUS_NOT_SENT)
        logger.exception('tool_confirmation_attestation_failed')
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            'The decision could not be attested; nothing was sent.',
        ) from None
    payload: dict[str, Any] = {
        'accept': body.accept,
        'request_id': body.request_id,
        'client_decision_id': str(row.id),
    }
    if body.reason is not None:
        payload['reason'] = body.reason
    headers = {
        **_session_headers(target),
        CONFIRMATION_ATTESTATION_HEADER: attestation,
    }

    try:
        response = await http_client.post(
            f'{target.agent_server_url}/api/conversations/{conversation_id}'
            '/events/respond_to_confirmation',
            json=payload,
            headers=headers,
            timeout=FORWARD_TIMEOUT_SECONDS,
        )
    except httpx.RequestError as e:
        # The agent server may or may not have committed. Not attributed now;
        # a retry whose record echoes this row's id attributes it later.
        await _finish(row, STATUS_UNKNOWN)
        raise HTTPException(
            status.HTTP_504_GATEWAY_TIMEOUT,
            'The decision outcome is unknown; retry to confirm it.',
        ) from e

    if response.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
        # The agent server may have committed the decision and then found no
        # capacity to schedule the run. The outcome is unknown, and the row
        # stays eligible: a retry whose record echoes this row's id
        # attributes it to this submitter.
        await _finish(row, STATUS_UNKNOWN)
        retry_after = response.headers.get('Retry-After')
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            'The agent server is busy; the decision outcome is unknown. Retry.',
            headers={'Retry-After': retry_after} if retry_after else None,
        )
    if response.status_code == status.HTTP_409_CONFLICT:
        await _finish(row, STATUS_CONFLICT)
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            'The agent server refused the decision: stale or already decided.',
        )
    if 400 <= response.status_code < 500:
        await _finish(row, STATUS_REJECTED)
        passthrough = response.status_code in (
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
            status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
        raise HTTPException(
            response.status_code if passthrough else status.HTTP_502_BAD_GATEWAY,
            f'Agent server refused the decision: {response.status_code}',
        )
    if response.status_code >= 500 or not response.is_success:
        await _finish(row, STATUS_UNKNOWN)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            f'Agent server error: {response.status_code}; the outcome is unknown.',
        )

    return await _record_outcome(row, response)


# --- Outcome ---


async def _record_outcome(
    row: ToolConfirmationDecision, response: httpx.Response
) -> ConfirmationDecisionResponse:
    try:
        body = response.json()
    except ValueError:
        body = None
    # The agent server answers ``ConfirmationResponse``:
    # ``{"success": true, "record": {...}}`` for an explicit decision.
    if not isinstance(body, dict) or body.get('success') is not True:
        await _finish(row, STATUS_UNKNOWN)
        raise _bad_record()
    record = body.get('record')
    if record is None and 'record' not in body:
        # ``{"success": true}`` alone is the pre-explicit answer; a managed
        # agent server should not send it. Applied, nothing to attribute.
        await _finish(row, STATUS_NOT_ATTRIBUTED)
        return await _response(row, STATUS_NOT_ATTRIBUTED)
    if not isinstance(record, dict) or not record.get('decision_id'):
        await _finish(row, STATUS_UNKNOWN)
        raise _bad_record()

    record_decision = _normalize_decision(record.get('decision'))
    if record.get('request_id') != row.request_id or record_decision != row.decision:
        await _finish(row, STATUS_UNKNOWN)
        raise _bad_record()

    sdk_decision_id = _str_or_none(record.get('decision_id'))
    decided_at = _parse_datetime(record.get('decided_at'))
    echoed = _parse_uuid(record.get('client_decision_id'))

    if echoed == row.id:
        if await store.attribute(
            row.id,
            conversation_id=row.conversation_id,
            request_id=row.request_id,
            decision=row.decision,
            sdk_decision_id=sdk_decision_id,
            sdk_decided_at=decided_at,
        ):
            _log(row, STATUS_ATTRIBUTED)
            return await _response(row, STATUS_ATTRIBUTED, sdk_decision_id, decided_at)
        await _finish(row, STATUS_UNKNOWN)
        return await _response(row, STATUS_UNKNOWN, sdk_decision_id, decided_at)

    if echoed is not None:
        # Another submission committed this decision. Attribute that one (its
        # submitter was recorded before it was forwarded), never this caller.
        committed = await store.attribute(
            echoed,
            conversation_id=row.conversation_id,
            request_id=row.request_id,
            decision=row.decision,
            sdk_decision_id=sdk_decision_id,
            sdk_decided_at=decided_at,
        )
        await _finish(row, STATUS_SUPERSEDED)
        earlier = await store.get(echoed) if committed else None
        if earlier is not None and earlier.actor_user_id == row.actor_user_id:
            # This caller's own earlier submission (e.g. one that timed out)
            # committed; the retry reports that one.
            return await _response(earlier, STATUS_ATTRIBUTED)
        return await _response(row, STATUS_SUPERSEDED, sdk_decision_id, decided_at)

    # No echo although the agent server claims the managed contract (a
    # contract violation, or a decision made directly before managed mode was
    # on). Never ascribed to this caller.
    await _finish(row, STATUS_NOT_ATTRIBUTED)
    return await _response(row, STATUS_NOT_ATTRIBUTED, sdk_decision_id, decided_at)


# --- Agent server snapshot ---


def confirmation_mode(capabilities: frozenset[str], info: dict[str, Any]) -> str:
    """How the web client may decide for this conversation.

    Only the conversation info's own booleans decide explicit vs legacy: an
    upgraded agent server can report an empty ``confirmation_records`` list in
    either mode, so records (or their absence) prove nothing.

    * ``managed``: ``explicit_confirmation`` and the effective
      ``managed_confirmation`` are both ``true``, both managed capabilities
      are listed and ``confirmation_records`` is a list.
    * ``legacy``: ``explicit_confirmation`` is ``false`` (and managed mode is
      not claimed).
    * ``unsupported``: everything else, including an agent server that does
      not report ``explicit_confirmation`` at all. Fail closed.
    """
    explicit = info.get('explicit_confirmation')
    managed = info.get('managed_confirmation')
    if (
        explicit is True
        and managed is True
        and MANAGED_CAPABILITIES <= capabilities
        and isinstance(info.get('confirmation_records'), list)
    ):
        return MODE_MANAGED
    if explicit is False and managed is not True:
        return MODE_LEGACY
    return MODE_UNSUPPORTED


def current_pending_confirmation(
    records: object,
) -> PendingConfirmationResponse | None:
    """The pending explicit request: the *last* record only, as the SDK's
    ``RemoteConversation.current_confirmation`` does.

    Pending means ``requires_confirmation`` is true, there is no ``decision``
    and the record is not retired. Anything malformed is not pending.
    """
    if not isinstance(records, list) or not records:
        return None
    last = records[-1]
    if not isinstance(last, dict):
        return None
    if last.get('requires_confirmation') is not True:
        return None
    if last.get('decision') is not None:
        return None
    # SDK v11 ``retired``: anything but an absent or false value is retired.
    if last.get('retired', False) is not False:
        return None
    request_id = last.get('request_id')
    if not isinstance(request_id, str) or not 0 < len(request_id) <= 255:
        return None
    return PendingConfirmationResponse(
        request_id=request_id,
        action_ids=_string_list(last.get('action_ids')),
        tool_call_ids=_string_list(last.get('tool_call_ids')),
    )


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


ACTIONS_DIGEST_FIELD = 'actions_digest'


class MalformedActionsDigestError(ValueError):
    """The agent server reported an ``actions_digest`` that is not a SHA-256."""


def runtime_actions_digest(records: object, request_id: str) -> str | None:
    """The agent server's ``actions_digest`` for ``request_id``, or ``None``.

    Read from the latest record for that request in the agent server's own
    ``confirmation_records`` (the pending one, or, on a retry after a lost
    response, the same request already decided). ``None`` when there is no
    such record or the record has no digest (absent or null: an SDK before
    v13). Raises ``MalformedActionsDigestError`` for any other value, so a
    malformed digest is never signed and never silently dropped.
    """
    if not isinstance(records, list):
        return None
    for record in reversed(records):
        if not isinstance(record, dict) or record.get('request_id') != request_id:
            continue
        digest = record.get(ACTIONS_DIGEST_FIELD)
        if digest is None:
            return None
        if not is_actions_sha256(digest):
            raise MalformedActionsDigestError()
        return digest
    return None


async def _runtime_capabilities(
    http_client: httpx.AsyncClient, target: RuntimeTarget
) -> frozenset[str] | None:
    """``/server_info`` capabilities, or ``None`` when they cannot be read."""
    try:
        response = await http_client.get(
            f'{target.agent_server_url}/server_info',
            timeout=SERVER_INFO_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        capabilities = response.json().get('capabilities') or []
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    if not isinstance(capabilities, list):
        return None
    return frozenset(c for c in capabilities if isinstance(c, str))


async def _runtime_conversation_info(
    http_client: httpx.AsyncClient, target: RuntimeTarget, conversation_id: UUID
) -> dict[str, Any] | None:
    """The agent server's conversation info, or ``None`` when unreadable."""
    try:
        response = await http_client.get(
            f'{target.agent_server_url}/api/conversations/{conversation_id}',
            headers=_session_headers(target),
            timeout=SERVER_INFO_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        info = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def _snapshot_unavailable() -> HTTPException:
    return HTTPException(
        status.HTTP_502_BAD_GATEWAY,
        'The conversation confirmation state could not be read; refresh.',
    )


def _session_headers(target: RuntimeTarget) -> dict[str, str]:
    if not target.session_api_key:
        return {}
    return {'X-Session-API-Key': target.session_api_key}


async def _finish(row: ToolConfirmationDecision, outcome: str) -> None:
    await store.finish(row.id, outcome)
    _log(row, outcome)


def _log(row: ToolConfirmationDecision, outcome: str) -> None:
    logger.info(
        'tool_confirmation_decision',
        extra={
            'submission_id': str(row.id),
            'conversation_id': row.conversation_id,
            'request_id': row.request_id,
            'decision': row.decision,
            'actor_type': row.actor_type,
            'outcome': outcome,
        },
    )


async def _response(
    row: ToolConfirmationDecision,
    attribution: str,
    sdk_decision_id: str | None = None,
    decided_at: datetime | None = None,
) -> ConfirmationDecisionResponse:
    actor = None
    if attribution == STATUS_ATTRIBUTED:
        actor = DecisionActorResponse(
            type=row.actor_type,
            user_id=str(row.actor_user_id) if row.actor_user_id else None,
            display_name=await _display_name(row.actor_user_id),
        )
    return ConfirmationDecisionResponse(
        request_id=row.request_id,
        decision=row.decision,
        submission_id=str(row.id),
        attribution=attribution,
        sdk_decision_id=sdk_decision_id or row.sdk_decision_id,
        decided_at=decided_at or row.sdk_decided_at,
        actor=actor,
    )


async def _display_name(user_id: UUID | None) -> str | None:
    if user_id is None:
        return None
    user = await UserStore.get_user_by_id(str(user_id))
    if user is None:
        return None
    return display_name_for_user(
        user.git_user_name, user.email, display_name=user.display_name
    )


def _bad_record() -> HTTPException:
    return HTTPException(
        status.HTTP_502_BAD_GATEWAY,
        'Agent server returned an unexpected decision record; outcome unknown.',
    )


_ACCEPT_VALUES = {'accept', 'accepted', 'approve', 'approved'}
_REJECT_VALUES = {'reject', 'rejected', 'deny', 'denied'}


def _normalize_decision(value: object) -> str | None:
    if isinstance(value, bool):
        return DECISION_ACCEPT if value else DECISION_REJECT
    if not isinstance(value, str):
        return None
    lowered = value.lower()
    if lowered in _ACCEPT_VALUES:
        return DECISION_ACCEPT
    if lowered in _REJECT_VALUES:
        return DECISION_REJECT
    return None


def _str_or_none(value: object) -> str | None:
    return str(value)[:255] if value is not None else None


def _parse_uuid(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
