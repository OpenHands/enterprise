"""Runtime Containers router for OpenHands App Server."""

import asyncio
import logging
from typing import Annotated, Protocol, TypedDict, cast

import httpx
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.security import APIKeyHeader
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.agent_server.models import Success
from openhands.app_server.app_conversation.codex_credential_binding import (
    CredentialBindingReplacement,
    CredentialBindingValue,
    CredentialBindingVersion,
    credential_version,
    reactivate_sandbox_codex_credential_bindings,
)
from openhands.app_server.config import (
    depends_jwt_service,
    depends_sandbox_service,
    depends_sandbox_spec_service,
    depends_user_context,
    get_app_conversation_service,
    get_global_config,
    get_httpx_client,
    get_jwt_service,
    get_sandbox_service,
    get_sandbox_spec_service,
)
from openhands.app_server.integrations.provider import CustomSecret, SecretDelivery
from openhands.app_server.sandbox.sandbox_models import (
    AgentProfileSandboxStartRequest,
    SandboxInfo,
    SandboxPage,
    SandboxStartedBy,
    SecretNameItem,
    SecretNamesResponse,
    StartedSandboxInfo,
)
from openhands.app_server.sandbox.sandbox_service import (
    SandboxResumeOutcome,
    SandboxService,
)
from openhands.app_server.sandbox.sandbox_spec_models import AgentProfileSandboxSpec
from openhands.app_server.sandbox.sandbox_spec_service import (
    SandboxSpecService,
    agent_profile_spec_unavailable,
)
from openhands.app_server.sandbox.sandbox_store import CALLBACK_KEY_HEADER
from openhands.app_server.sandbox.session_auth import (
    validate_sandbox_access_token,
    validate_sandbox_or_client_credentials,
)
from openhands.app_server.sandbox.verification_resume import (
    reapply_verification_requirement,
)
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.secrets.secrets_router import _secrets_write_lock
from openhands.app_server.services.db_session import depends_db_session
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.services.jwt_service import JwtAudience, JwtService
from openhands.app_server.settings.settings_models import SandboxGroupingStrategy
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.specifiy_user_context import (
    ADMIN,
    USER_CONTEXT_ATTR,
)
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.user_auth import allows_sandbox_credentials
from openhands.app_server.user_auth.user_auth import (
    get_for_sandbox as get_user_auth_for_sandbox,
)
from openhands.app_server.utils.dependencies import get_dependencies
from openhands.app_server.utils.git import configure_git_user_settings
from openhands.sdk.agent.acp_file_credentials import (
    CODEX_AUTH_SECRET_NAME,
    is_valid_codex_auth,
)
from openhands.sdk.workspace.remote.async_remote_workspace import AsyncRemoteWorkspace

_logger = logging.getLogger(__name__)

# We use the get_dependencies method here to signal to the OpenAPI docs that this endpoint
# is protected. The actual protection is provided by SetAuthCookieMiddleware
router = APIRouter(
    prefix='/sandboxes', tags=['Sandbox'], dependencies=get_dependencies()
)
sandbox_service_dependency = depends_sandbox_service()
jwt_dependency = depends_jwt_service()
sandbox_spec_service_dependency = depends_sandbox_spec_service()
user_context_dependency = depends_user_context()
db_session_dependency = depends_db_session()


def _for_caller(info: SandboxInfo, credentials_allowed: bool) -> SandboxInfo:
    """``info`` as the caller may see it.

    A caller without sandbox access gets neither the session key nor the
    exposed URLs, one of which embeds that key.
    """
    if credentials_allowed:
        return info
    return info.model_copy(update={'session_api_key': None, 'exposed_urls': None})


# Read methods


@router.get('/search')
async def search_sandboxes(
    page_id: Annotated[
        str | None,
        Query(title='Optional next_page_id from the previously returned page'),
    ] = None,
    limit: Annotated[
        int,
        Query(title='The max number of results in the page', gt=0, le=100),
    ] = 100,
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_credentials_allowed: bool = Depends(allows_sandbox_credentials),
) -> SandboxPage:
    """Search / list sandboxes owned by the current user."""
    page = await sandbox_service.search_sandboxes(page_id=page_id, limit=limit)
    page.items = [_for_caller(item, sandbox_credentials_allowed) for item in page.items]
    return page


@router.get('')
async def batch_get_sandboxes(
    id: Annotated[list[str], Query()],
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_credentials_allowed: bool = Depends(allows_sandbox_credentials),
) -> list[SandboxInfo | None]:
    """Get a batch of sandboxes given their ids, returning null for any missing."""
    if len(id) > 100:
        raise HTTPException(
            status_code=400,
            detail=f'Cannot request more than 100 sandboxes at once, got {len(id)}',
        )
    sandboxes = await sandbox_service.batch_get_sandboxes(id)
    return [
        sandbox and _for_caller(sandbox, sandbox_credentials_allowed)
        for sandbox in sandboxes
    ]


# Write Methods


@router.post('')
async def start_sandbox(
    sandbox_spec_id: str | None = None,
    user_context: UserContext = user_context_dependency,
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_credentials_allowed: bool = Depends(allows_sandbox_credentials),
) -> SandboxInfo:
    # A client that starts a sandbox here starts its conversations on the
    # sandbox itself, which the check in the conversation start never sees.
    from server.licensing.limits import require_can_start_conversation

    await require_can_start_conversation(await user_context.get_user_id())
    info = await sandbox_service.start_sandbox(sandbox_spec_id)
    return _for_caller(info, sandbox_credentials_allowed)


# A separate route rather than a parameter on ``POST ''``: an app server that
# predates it answers 404/405 without starting anything, where an unknown
# query parameter would be ignored and a sandbox started on another spec.
@router.post(
    '/start-with-agent-profile',
    responses={
        404: {
            'description': "The Agent Profile is not in the caller's organization "
            "(detail code 'agent_profile_not_found')"
        },
        422: {
            'description': 'The Agent Profile cannot be launched, or its sandbox '
            'spec is not available to the organization'
        },
    },
)
async def start_sandbox_with_agent_profile(
    request: AgentProfileSandboxStartRequest,
    http_request: Request,
    user_context: UserContext = user_context_dependency,
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    sandbox_credentials_allowed: bool = Depends(allows_sandbox_credentials),
) -> StartedSandboxInfo:
    """Start a sandbox on an Agent Profile's sandbox spec.

    The profile resolves as a conversation launch with it would in the
    caller's effective organization, so a profile that cannot launch is
    refused here, before anything is allocated. A profile without a sandbox
    spec gets the organization's default, then the deployment's. With Agent
    Profiles off, the sandbox starts as ``POST ''`` would and
    ``agent_profile_id`` is None.

    With ``allow_shared_sandbox`` the profile's sandbox option applies as it
    does to a conversation launch. A profile set to "New workspace in an
    existing sandbox" gets the newest running sandbox that was started with
    it (``reused``), or a new one that later launches may join. Either is
    ``shared``. Without the flag, or for a "New sandbox" profile, the caller
    gets a sandbox of its own, as before.
    """
    from server.licensing.limits import require_can_start_conversation

    await require_can_start_conversation(await user_context.get_user_id())
    user = await user_context.get_user_info(
        override_agent_profile_id=request.agent_profile_id
    )
    launched = user.active_agent_profile_id
    if launched is None:
        info = _for_caller(
            await sandbox_service.start_sandbox(), sandbox_credentials_allowed
        )
        return StartedSandboxInfo(**info.model_dump())
    spec_id = user.active_agent_profile_sandbox_spec_id
    if spec_id is None:
        spec_id = (await sandbox_spec_service.get_default_sandbox_spec()).id
    elif await sandbox_spec_service.get_sandbox_spec(spec_id) is None:
        # The same refusal every other launch path gives (PRD-224).
        raise agent_profile_spec_unavailable(spec_id)
    profile_sandbox = AgentProfileSandboxSpec(
        spec_id=user.active_agent_profile_sandbox_spec_id,
        grouping_strategy=user.active_agent_profile_sandbox_grouping_strategy,
        profile_id=launched,
        permission_level=user.active_agent_profile_sandbox_permission_level,
    )
    shared = (
        request.allow_shared_sandbox
        and profile_sandbox.grouping_strategy == SandboxGroupingStrategy.GROUP_BY_NEWEST
    )
    found = (
        await _find_sandbox_to_share(http_request, profile_sandbox) if shared else None
    )
    info = found or await sandbox_service.start_sandbox(
        spec_id,
        profile_sandbox=profile_sandbox,
        # A sandbox started to be shared is joined by later launches, which
        # skip one that a sandbox API client may delete.
        started_by=(
            SandboxStartedBy.APP_CONVERSATION
            if shared
            else SandboxStartedBy.SANDBOX_API
        ),
    )
    # A sandbox that was already running is filtered like a new one.
    info = _for_caller(info, sandbox_credentials_allowed)
    return StartedSandboxInfo(
        **{
            **info.model_dump(),
            'agent_profile_id': launched,
            'shared': shared,
            'reused': found is not None,
        }
    )


async def _find_sandbox_to_share(
    http_request: Request, profile_sandbox: AgentProfileSandboxSpec
) -> SandboxInfo | None:
    """The running sandbox a conversation launch with this profile would join."""
    # Imported lazily: see _reactivate_codex_credential_bindings.
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        LiveStatusAppConversationService,
    )
    from openhands.app_server.sandbox.remote_sandbox_service import (
        RemoteSandboxService,
    )
    from server.workspace_capture import handoff, policy

    async with get_app_conversation_service(
        http_request.state, http_request
    ) as service:
        if not isinstance(service, LiveStatusAppConversationService):
            return None
        sandbox = await service.find_sandbox_to_share(profile_sandbox)
        if sandbox is None or not policy.enabled():
            return sandbox
        if policy.selected_sandbox(sandbox.id):
            return None
        sandbox_service = service.sandbox_service
        if isinstance(
            sandbox_service, RemoteSandboxService
        ) and await handoff.pending_release(
            sandbox_service.db_session,
            sandbox.id,
            sandbox_created_at=sandbox.created_at,
        ):
            return None
        return sandbox


@router.post('/{sandbox_id}/pause', responses={404: {'description': 'Item not found'}})
async def pause_sandbox(
    sandbox_id: str,
    sandbox_service: SandboxService = sandbox_service_dependency,
) -> Success:
    exists = await sandbox_service.pause_sandbox(sandbox_id)
    if not exists:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return Success()


@router.post(
    '/{sandbox_id}/resume',
    responses={
        404: {'description': 'Sandbox or its runtime was not found'},
        409: {
            'description': (
                'Sandbox exists but its runtime cannot be resumed from its '
                'current state'
            )
        },
        502: {'description': 'Runtime API lookup or resume failed'},
    },
)
async def resume_sandbox(
    sandbox_id: str,
    user_context: UserContext = user_context_dependency,
    sandbox_service: SandboxService = sandbox_service_dependency,
    db_session: AsyncSession = db_session_dependency,
) -> Success:
    """Resume a paused sandbox.

    Idempotent: a sandbox that is already STARTING or RUNNING returns 200
    without calling the runtime resume endpoint and without returning or
    rotating its session key, and without waiting for anything.

    A request that replaced a Remote Runtime API pod answers once the new
    pod's credentials and LLM profiles are restored, or after ``_RESUME_RESTORE_WAIT_SECONDS``,
    whichever is first; the restoration goes on either way.
    """
    restore_task, pod_replaced = await _resume_and_schedule_restore(
        sandbox_id, user_context, sandbox_service, db_session
    )
    if pod_replaced and restore_task is not None:
        await _join_restore(sandbox_id, restore_task)
    return Success()


# Below the common 60 second idle timeout of ingress proxies, so a slow pod
# start still gets the 200 it got before this wait existed.
_RESUME_RESTORE_WAIT_SECONDS = 45.0


async def _join_restore(sandbox_id: str, restore_task: asyncio.Task[None]) -> None:
    """Wait, bounded, for the restoration a pod-changing resume started.

    Shielded: the timeout or a client disconnect stops only the wait, never
    the restoration itself.
    """
    try:
        await asyncio.wait_for(
            asyncio.shield(restore_task), timeout=_RESUME_RESTORE_WAIT_SECONDS
        )
    except TimeoutError:
        _logger.warning(
            'sandbox_resume:restore_still_running',
            extra={
                'sandbox_id': sandbox_id,
                'waited_seconds': _RESUME_RESTORE_WAIT_SECONDS,
            },
        )


_pending_restores: set[asyncio.Task[None]] = set()


class _ResumeOptions(TypedDict, total=False):
    resumer_user_id: str | None
    pod_changed: bool


class _ScheduledResumeOptions(_ResumeOptions, total=False):
    reseed_profiles: bool


class _LegacyResumer(Protocol):
    """A sandbox service that only exposes the boolean resume outcome."""

    async def resume_sandbox(self, sandbox_id: str) -> bool: ...


async def resume_sandbox_for_user(
    sandbox_id: str,
    user_context: UserContext,
    sandbox_service: SandboxService,
    db_session: AsyncSession,
) -> asyncio.Task[None] | None:
    """Resume and commit rotated credentials, returning the restoration task.

    Callers delivering a message can wait for credential bindings and
    conversation hydration before sending it.
    """
    restore_task, _ = await _resume_and_schedule_restore(
        sandbox_id, user_context, sandbox_service, db_session
    )
    return restore_task


async def _resume_and_schedule_restore(
    sandbox_id: str,
    user_context: UserContext,
    sandbox_service: SandboxService,
    db_session: AsyncSession,
) -> tuple[asyncio.Task[None] | None, bool]:
    """``resume_sandbox_for_user``, also saying whether this call verifiably
    replaced the pod: only the Remote Runtime API backend reads the runtime to
    decide ``RESUMED``; the default reports any success as ``RESUMED``."""
    outcome = await _resume_with_outcome(sandbox_service, sandbox_id)
    if outcome == SandboxResumeOutcome.NOT_FOUND:
        raise HTTPException(status.HTTP_404_NOT_FOUND)

    await db_session.commit()
    pod_changed = outcome != SandboxResumeOutcome.ALREADY_ACTIVE
    pod_replaced = pod_changed and _replaces_pod_on_resume(sandbox_service)
    if pod_changed:
        # A resumed sandbox runs on a new pod: its relay lease must not
        # outlive the old one, whoever resumed it (OHE-4328). A no-op resume
        # keeps the pod, so its lease stays valid and is left alone.
        await _revoke_gitlab_relay_lease(sandbox_id)

    try:
        user_info = await user_context.get_user_info()
        # Who resumed matters only to a brokered GitLab sandbox whose pod
        # changed (OHE-4328); otherwise, with the beta off, the restore is
        # called exactly as before.
        resume_options: _ScheduledResumeOptions = {}
        if not pod_changed:
            # Nothing to re-check or mint: the running pod keeps its lease.
            resume_options['pod_changed'] = False
        elif _gitlab_relay_enabled():
            resume_options['resumer_user_id'] = await user_context.get_user_id()
        if pod_replaced:
            resume_options['reseed_profiles'] = True
        # Restore even without a saved identity: the default one is applied.
        restore_task = asyncio.create_task(
            _restore_git_user_settings_after_resume(
                sandbox_id,
                user_info.git_user_name,
                user_info.git_user_email,
                **resume_options,
            )
        )
        # The loop holds tasks weakly; one that outlives its request must not
        # be collected half way.
        _pending_restores.add(restore_task)
        restore_task.add_done_callback(_pending_restores.discard)
        return restore_task, pod_replaced
    except Exception:
        _logger.warning(
            'Failed to load Git identity after resuming sandbox %s',
            sandbox_id,
            exc_info=True,
        )

    return None, pod_replaced


def _replaces_pod_on_resume(sandbox_service: object) -> bool:
    """Whether a ``RESUMED`` from this backend means a new pod with an empty
    ``$HOME``: the Remote Runtime API backend, which decides it from the
    runtime state."""
    from openhands.app_server.sandbox.remote_sandbox_service import (
        RemoteSandboxService,
    )

    return isinstance(sandbox_service, RemoteSandboxService)


def _gitlab_relay_enabled() -> bool:
    from server.gitlab_relay.config import is_gitlab_relay_enabled

    return is_gitlab_relay_enabled()


def _resumer_options(
    resumer_user_id: str | None, pod_changed: bool = True
) -> _ResumeOptions:
    """``resumer_user_id`` and ``pod_changed`` as keyword arguments, each only
    when it differs from the default."""
    options: _ResumeOptions = {}
    if resumer_user_id is not None:
        options['resumer_user_id'] = resumer_user_id
    if not pod_changed:
        options['pod_changed'] = False
    return options


async def _resume_with_outcome(
    sandbox_service: SandboxService | _LegacyResumer, sandbox_id: str
) -> SandboxResumeOutcome:
    """Resume, reporting whether this call moved the runtime (OHE-4328).

    The outcome comes from the service's own decision point, the same runtime
    read that decides whether to call the Runtime API, never from a separate
    pre-read that a concurrent resume could invalidate. A service that is not
    a ``SandboxService`` (or cannot tell) reports success as ``RESUMED``: a
    pod change, the safe reading.
    """
    if isinstance(sandbox_service, SandboxService):
        return await sandbox_service.resume_sandbox_with_outcome(sandbox_id)
    if await sandbox_service.resume_sandbox(sandbox_id):
        return SandboxResumeOutcome.RESUMED
    return SandboxResumeOutcome.NOT_FOUND


async def _revoke_gitlab_relay_lease(sandbox_id: str) -> None:
    """Revoke a sandbox's active relay lease after its pod changed.

    Done whatever ``GITLAB_RELAY_ENABLED`` says: a lease issued while the beta
    was on must not survive a pod change made while it is off. A sandbox
    without a lease (every direct one) matches no row. A failure is logged:
    the relay also refuses the old lease, since its pod UID no longer matches
    the sandbox's pod.
    """
    try:
        from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

        await GitLabRelayLeaseStore.revoke_for_sandbox(sandbox_id)
    except Exception:
        _logger.warning(
            'gitlab_relay:revoke_on_resume_failed',
            extra={'sandbox_id': sandbox_id},
            exc_info=True,
        )


async def _restore_git_user_settings_after_resume(
    sandbox_id: str,
    git_user_name: str | None,
    git_user_email: str | None,
    resumer_user_id: str | None = None,
    pod_changed: bool = True,
    reseed_profiles: bool = False,
) -> None:
    """Restore Git identity and credentials after the sandbox's ephemeral home
    is recreated.

    ``pod_changed`` is False after a no-op resume (the runtime was already
    starting or running): a brokered sandbox then keeps its relay lease.

    Also re-sends the Codex credential bindings the resumed agent server waits
    for before it hydrates those conversations, then re-applies the owner's org
    verification floor. With ``reseed_profiles`` (a verified Remote Runtime API
    pod replacement), the owner's saved LLM profiles are mirrored back into
    the recreated profile store after the Git restore.
    The floor, the Git restore and the profiles are separate best-effort
    steps: no one's failure skips another.
    """
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)

    try:
        async with (
            get_sandbox_service(state) as sandbox_service,
            get_sandbox_spec_service(state) as sandbox_spec_service,
            get_httpx_client(state) as httpx_client,
            get_jwt_service(state) as jwt_service,
        ):
            sandbox = await sandbox_service.wait_for_sandbox_running(
                sandbox_id, httpx_client=httpx_client
            )
            sandbox_spec = await sandbox_spec_service.resolve_existing_sandbox_spec(
                sandbox.sandbox_spec_id, sandbox_id
            )
            if sandbox.session_api_key is None:
                raise ValueError(f'Sandbox session key unavailable: {sandbox_id}')

            await _reactivate_codex_credential_bindings(
                sandbox_service, httpx_client, jwt_service, sandbox
            )
            await _reapply_verification_requirement(
                sandbox,
                httpx_client,
                sandbox_service._get_agent_server_url(sandbox),
            )
            try:
                workspace = AsyncRemoteWorkspace(
                    host=sandbox_service._get_agent_server_url(sandbox),
                    api_key=sandbox.session_api_key,
                    working_dir=sandbox_spec.working_dir,
                )
                await configure_git_user_settings(
                    workspace,
                    git_user_name,
                    git_user_email,
                )
                await _restore_git_credentials(
                    sandbox,
                    workspace,
                    **_resumer_options(resumer_user_id, pod_changed),
                )
            except Exception:
                _logger.warning(
                    'Failed to restore Git identity after resuming sandbox %s',
                    sandbox_id,
                    exc_info=True,
                )
            if reseed_profiles:
                # Last, so slow profile requests never delay the Git helpers or
                # a GitLab lease. Only after a verified pod replacement: a
                # surviving profile store would only be re-pruned.
                await _restore_llm_profiles(sandbox)
    except Exception:
        _logger.warning(
            'Failed to restore Git identity after resuming sandbox %s',
            sandbox_id,
            exc_info=True,
        )


async def _restore_git_credentials(
    sandbox: SandboxInfo,
    workspace: AsyncRemoteWorkspace,
    resumer_user_id: str | None = None,
    pod_changed: bool = True,
) -> None:
    """Re-deliver the owner's git credential helpers to a resumed sandbox.

    They live under the ephemeral home as well, and without them the agent
    server cannot clone a private auto-load marketplace again after a resume,
    which loses the marketplace's sub-agents and hooks (OHE-3896). Best effort:
    a failure is logged and never undoes the identity restore.
    """
    if not sandbox.created_by_user_id:
        return
    # Imported lazily: see _reactivate_codex_credential_bindings.
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        LiveStatusAppConversationService,
    )

    try:
        # SandboxUserContext carries no provider tokens, so no credential-helper
        # JWT could be minted from it.
        user_context = await _get_user_context(sandbox)
        state = InjectorState()
        setattr(state, USER_CONTEXT_ATTR, user_context)
        async with get_app_conversation_service(state) as service:
            if isinstance(service, LiveStatusAppConversationService):
                await service.restore_git_credentials_after_resume(
                    sandbox,
                    workspace,
                    **_resumer_options(resumer_user_id, pod_changed),
                )
    except Exception:
        _logger.warning(
            'Failed to restore git credentials after resuming sandbox %s',
            sandbox.id,
            exc_info=True,
        )


async def _restore_llm_profiles(sandbox: SandboxInfo) -> None:
    """Mirror the owner's saved LLM profiles into a resumed sandbox.

    The profile store lives under the ephemeral home, so a resumed pod starts
    with none, and sub-agents with ``model: <profile>``, ``switch_llm`` and
    fallback profiles cannot resolve one. Seeded the way a conversation start
    seeds them, on the owner's behalf in the sandbox's credential org (never
    the resumer's), with the sandbox's current session key. Its own step and
    its own owner context: a failure is logged and never falls back to
    sending credentials any other way.
    """
    if not sandbox.created_by_user_id or not sandbox.session_api_key:
        return
    # Imported lazily: see _reactivate_codex_credential_bindings.
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        LiveStatusAppConversationService,
    )

    try:
        user_context = await _get_user_context(sandbox)
        state = InjectorState()
        setattr(state, USER_CONTEXT_ATTR, user_context)
        async with get_app_conversation_service(state) as service:
            if isinstance(service, LiveStatusAppConversationService):
                await service.restore_llm_profiles_after_resume(sandbox)
    except Exception:
        _logger.warning(
            'llm_profiles:resume_restore_failed',
            extra={'sandbox_id': sandbox.id},
            exc_info=True,
        )


async def _reapply_verification_requirement(
    sandbox: SandboxInfo,
    httpx_client: httpx.AsyncClient,
    agent_server_url: str,
) -> None:
    """Raise the resumed sandbox's conversations to the org's verification floor.

    The owner's settings carry the floor while their organization has *Require
    confirmation* on (see ``verification_resume``). Its own step, with its own
    owner context: best effort, and a failure is logged and never stops the Git
    restore that follows, nor does a Git failure stop this.
    """
    if not sandbox.created_by_user_id or not sandbox.session_api_key:
        return
    try:
        user_context = await _get_user_context(sandbox)
        user_info = await user_context.get_user_info()
        await reapply_verification_requirement(
            httpx_client,
            agent_server_url=agent_server_url,
            session_api_key=sandbox.session_api_key,
            requirement=user_info.org_verification_requirement,
            sandbox_id=sandbox.id,
        )
    except Exception:
        _logger.warning(
            'Failed to re-apply verification requirement on resume of %s',
            sandbox.id,
            exc_info=True,
        )


async def _reactivate_codex_credential_bindings(
    sandbox_service: SandboxService,
    httpx_client: httpx.AsyncClient,
    jwt_service: JwtService,
    sandbox: SandboxInfo,
) -> None:
    """Re-send the Codex credential bindings a resumed agent server waits for."""
    # Imported lazily: the conversation service's module graph reaches back
    # into this package, so a module-level import would be circular.
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        get_sandbox_web_url,
    )

    web_url = get_sandbox_web_url(get_global_config(), sandbox_service)
    if web_url is None:
        return
    await reactivate_sandbox_codex_credential_bindings(
        httpx_client,
        sandbox=sandbox,
        agent_server_url=sandbox_service._get_agent_server_url(sandbox),
        web_url=web_url,
        jwt_service=jwt_service,
    )


@router.delete('/{sandbox_id}', responses={404: {'description': 'Item not found'}})
async def delete_sandbox(
    sandbox_id: str,
    sandbox_service: SandboxService = sandbox_service_dependency,
) -> Success:
    # delete_sandbox is sandbox-scoped (stop + delete) and never archives, so this
    # request handler can't block on a minutes-long capture. Workspace capture is
    # owned by the conversation-delete finalizer and the runtime-api idle reaper.
    exists = await sandbox_service.delete_sandbox(sandbox_id)
    if not exists:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return Success()


# ---------------------------------------------------------------------------
# Sandbox-scoped secrets (authenticated via X-Callback-Key or X-Session-API-Key)
# ---------------------------------------------------------------------------


def _require_sandbox_match(sandbox_info: SandboxInfo, sandbox_id: str) -> SandboxInfo:
    if sandbox_info.id != sandbox_id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail='Credential does not match sandbox',
        )
    return sandbox_info


async def _valid_sandbox_from_credentials(
    sandbox_id: str,
    callback_key: str | None = Depends(
        APIKeyHeader(name=CALLBACK_KEY_HEADER, auto_error=False)
    ),
    session_api_key: str | None = Depends(
        APIKeyHeader(name='X-Session-API-Key', auto_error=False)
    ),
) -> SandboxInfo:
    """Authenticate the sandbox's own call or a client's, and match ``sandbox_id``.

    The sandbox presents its callback key. A client outside the sandbox (the
    SDK's ``workspace.get_secrets()``) presents the plaintext session key it got
    from the app API.
    """
    return _require_sandbox_match(
        await validate_sandbox_or_client_credentials(callback_key, session_api_key),
        sandbox_id,
    )


async def _valid_sandbox_for_credential_binding(
    sandbox_id: str,
    access_token: str | None = Depends(
        APIKeyHeader(name='X-Access-Token', auto_error=False)
    ),
    callback_key: str | None = Depends(
        APIKeyHeader(name=CALLBACK_KEY_HEADER, auto_error=False)
    ),
    session_api_key: str | None = Depends(
        APIKeyHeader(name='X-Session-API-Key', auto_error=False)
    ),
    jwt_service: JwtService = jwt_dependency,
) -> SandboxInfo:
    """Authenticate a Codex credential binding call and match ``sandbox_id``.

    The agent server sends the headers it was given when the binding was
    activated: an access token Enterprise signed for the sandbox. Bindings
    activated before that carry the session key, which keeps working until the
    sandbox resumes and the binding is re-sent.
    """
    if access_token:
        sandbox_info = await validate_sandbox_access_token(
            access_token, jwt_service, JwtAudience.CODEX_CREDENTIAL_BINDING
        )
    else:
        sandbox_info = await validate_sandbox_or_client_credentials(
            callback_key, session_api_key
        )
    return _require_sandbox_match(sandbox_info, sandbox_id)


async def _get_user_context(sandbox_info: SandboxInfo) -> AuthUserContext:
    """Build a credential context from the persisted sandbox identity."""
    if not sandbox_info.created_by_user_id:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail='Sandbox has no associated user',
        )
    user_auth = await get_user_auth_for_sandbox(sandbox_info)
    return AuthUserContext(user_auth=user_auth)


async def _get_sandbox_secrets_context(sandbox_info: SandboxInfo) -> AuthUserContext:
    """The credential context the sandbox's own secret lookups resolve through.

    Scoped to the sandbox (OHE-4328): a brokered sandbox, or one in a
    broker-only org, finds no GitLab provider token (``GITLAB_TOKEN``) here,
    whichever runtime version asks. Custom secrets are unaffected.
    """
    from server.gitlab_relay.policy import scope_user_context_to_sandbox

    user_context = await _get_user_context(sandbox_info)
    await scope_user_context_to_sandbox(user_context, sandbox_info.id)
    return user_context


@router.get('/{sandbox_id}/settings/secrets')
async def list_secret_names(
    sandbox_info: SandboxInfo = Depends(_valid_sandbox_from_credentials),
) -> SecretNamesResponse:
    """List available secret names (no raw values).

    Includes both custom secrets and provider tokens (e.g. GITHUB_TOKEN).
    """
    user_context = await _get_sandbox_secrets_context(sandbox_info)

    items: list[SecretNameItem] = []

    # Custom secrets
    secret_sources = await user_context.get_secrets()
    for name, source in secret_sources.items():
        items.append(SecretNameItem(name=name, description=source.description))

    # Provider tokens (GITHUB_TOKEN, GITLAB_TOKEN, etc.); a custom secret of the
    # same name overrides the provider token, as in get_secret_value.
    provider_env_vars = cast(
        dict[str, str] | None,
        await user_context.get_provider_tokens(as_env_vars=True),
    )
    if provider_env_vars:
        for env_key in provider_env_vars:
            if env_key in secret_sources:
                continue
            items.append(
                SecretNameItem(name=env_key, description=f'{env_key} provider token')
            )

    return SecretNamesResponse(secrets=items)


@router.get('/{sandbox_id}/settings/secrets/{secret_name}')
async def get_secret_value(
    secret_name: str,
    sandbox_info: SandboxInfo = Depends(_valid_sandbox_from_credentials),
) -> Response:
    """Return a single secret value as plain text.

    Called by ``LookupSecret`` inside the sandbox. Checks custom secrets
    first, then falls back to provider tokens — always resolving the
    latest token at call time.
    """
    user_context = await _get_sandbox_secrets_context(sandbox_info)

    # Check custom secrets first
    secret_sources = await user_context.get_secrets()
    source = secret_sources.get(secret_name)
    if source is not None:
        value = source.get_value()
        if value is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail='Secret has no value')
        return Response(content=value, media_type='text/plain')

    # Fall back to provider tokens (resolved fresh per request)
    provider_env_vars = cast(
        dict[str, str] | None,
        await user_context.get_provider_tokens(as_env_vars=True),
    )
    if provider_env_vars:
        # SDK releases before the uppercase names request e.g. github_token.
        legacy_names = {key.lower(): key for key in provider_env_vars}
        env_key = legacy_names.get(secret_name, secret_name)
        token_value = provider_env_vars.get(env_key)
        if token_value is not None:
            return Response(content=token_value, media_type='text/plain')

    raise HTTPException(status.HTTP_404_NOT_FOUND, detail='Secret not found')


# ---------------------------------------------------------------------------
# Codex credential binding callback (authenticated by the binding's access token)
# ---------------------------------------------------------------------------

_CODEX_CREDENTIAL_BINDING_PATH = (
    '/{sandbox_id}/credential-bindings/' + CODEX_AUTH_SECRET_NAME
)
_INVALID_CODEX_AUTH_DETAIL = (
    'CODEX_AUTH_JSON must be ChatGPT-mode Codex auth JSON with a refresh token'
)


@router.get(_CODEX_CREDENTIAL_BINDING_PATH, include_in_schema=False)
async def load_codex_credential(
    sandbox_info: SandboxInfo = Depends(_valid_sandbox_for_credential_binding),
) -> CredentialBindingValue:
    """Serve the saved ``CODEX_AUTH_JSON`` to the sandbox's credential binding.

    The agent server probes this when a binding is activated and loads it at
    every Codex session start. Only the owner's personal secret is served: an
    org-shared one has no owner-writable row for a rotation to go back to.
    404 and 422 map to the SDK's re-authentication prompt.
    """
    user_context = await _get_user_context(sandbox_info)
    secrets_store = await user_context.user_auth.get_secrets_store()
    secrets = await secrets_store.load_personal()
    secret = secrets.custom_secrets.get(CODEX_AUTH_SECRET_NAME) if secrets else None
    # A proxy-delivered value never goes to a sandbox.
    if secret is None or secret.delivery == SecretDelivery.PROXY:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail='Secret not found')
    value = secret.secret.get_secret_value()
    if not is_valid_codex_auth(value):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, detail=_INVALID_CODEX_AUTH_DETAIL
        )
    return CredentialBindingValue(value=value, version=credential_version(value))


@router.put(_CODEX_CREDENTIAL_BINDING_PATH, include_in_schema=False)
async def replace_codex_credential(
    replacement: CredentialBindingReplacement,
    sandbox_info: SandboxInfo = Depends(_valid_sandbox_for_credential_binding),
) -> CredentialBindingVersion:
    """Persist a Codex credential the sandbox rotated.

    Compare-and-swap against the version the GET served: a stale version is a
    409 (the SDK reloads and converges or fails closed) and a secret that is no
    longer saved is a 404. The write takes the same per-user lock as the
    secrets API, so an edit of another secret cannot drop the rotation.
    """
    if not is_valid_codex_auth(replacement.value):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, detail=_INVALID_CODEX_AUTH_DETAIL
        )
    user_context = await _get_user_context(sandbox_info)
    secrets_store = await user_context.user_auth.get_secrets_store()
    async with _secrets_write_lock(sandbox_info.created_by_user_id, secrets_store):
        secrets = await secrets_store.load_personal()
        current = (
            secrets.custom_secrets.get(CODEX_AUTH_SECRET_NAME) if secrets else None
        )
        if (
            secrets is None
            or current is None
            or current.delivery == SecretDelivery.PROXY
        ):
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail='Secret not found')
        if credential_version(current.secret.get_secret_value()) != (
            replacement.expected_version
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT, detail='Credential version conflict'
            )
        custom_secrets = dict(secrets.custom_secrets)
        custom_secrets[CODEX_AUTH_SECRET_NAME] = CustomSecret(
            secret=SecretStr(replacement.value),
            description=current.description,
        )
        await secrets_store.store(
            Secrets(
                custom_secrets=custom_secrets,
                provider_tokens=secrets.provider_tokens,
            )
        )
    return CredentialBindingVersion(version=credential_version(replacement.value))
