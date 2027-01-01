"""Sandboxed Conversation router for OpenHands App Server."""

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, AsyncGenerator, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.agent_server.models import Success
from openhands.analytics import get_analytics_service, resolve_analytics_context
from openhands.app_server.acp_providers import validate_acp_provider_surfaced
from openhands.app_server.app_conversation.additional_repositories import (
    ConversationRoot,
    conversation_roots,
    select_root,
    skill_in_folder,
)
from openhands.app_server.app_conversation.app_conversation_info_service import (
    AppConversationInfoService,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    AddConversationMcpServersRequest,
    AddConversationSecretsRequest,
    AppConversation,
    AppConversationInfo,
    AppConversationPage,
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskPage,
    AppConversationStartTaskSortOrder,
    AppConversationUpdateRequest,
    AppSendMessageRequest,
    AppSendMessageResponse,
    GetHooksResponse,
    HookDefinitionResponse,
    HookEventResponse,
    HookMatcherResponse,
    SkillResponse,
    SwitchAcpEffortRequest,
    SwitchAcpModelRequest,
    SwitchProfileRequest,
)
from openhands.app_server.app_conversation.app_conversation_service import (
    AppConversationService,
    ConversationExportAlreadyRunning,
    ConversationExportLockUnavailable,
    ConversationExportTooLarge,
)
from openhands.app_server.app_conversation.app_conversation_service_base import (
    AppConversationServiceBase,
    compute_plan_path,
    get_project_dir,
)
from openhands.app_server.app_conversation.app_conversation_start_task_service import (
    AppConversationStartTaskService,
)
from openhands.app_server.app_conversation.workspace_file_discovery import (
    FileDiscoveryStatus,
    WorkspaceFileDiscoveryOptions,
    WorkspaceFileListing,
    build_workspace_list_command,
    classify_listing_status,
    count_unreadable_subtrees,
    normalize_options,
    parse_workspace_file_list,
    resolved_excluded_dirs,
)
from openhands.app_server.config import (
    depends_app_conversation_info_service,
    depends_app_conversation_service,
    depends_app_conversation_start_task_service,
    depends_db_session,
    depends_httpx_client,
    depends_sandbox_service,
    depends_sandbox_spec_service,
    depends_user_context,
    get_app_conversation_service,
    get_httpx_client,
)
from openhands.app_server.integrations.provider import (
    CustomSecretScope,
    custom_secret_to_static,
    secret_scope_fields,
)
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    SandboxInfo,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_service import SandboxService
from openhands.app_server.sandbox.sandbox_spec_models import SandboxSpecInfo
from openhands.app_server.sandbox.sandbox_spec_service import SandboxSpecService
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.secrets.secrets_store import SecretsStore
from openhands.app_server.services.db_session_injector import set_db_session_keep_open
from openhands.app_server.services.httpx_client_injector import (
    set_httpx_client_keep_open,
)
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.settings.llm_profiles import (
    detach_provider_connection,
    resolve_profile_llm,
)
from openhands.app_server.settings.marketplace_composition import (
    resolve_registered_marketplaces,
)
from openhands.app_server.settings.provider_connections import (
    ProviderConnectionNotFoundError,
)
from openhands.app_server.settings.settings_models import Settings
from openhands.app_server.settings.settings_router import LITE_LLM_API_URL
from openhands.app_server.user.auth_user_context import is_broker_withheld_secret_name
from openhands.app_server.user.specifiy_user_context import USER_CONTEXT_ATTR
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.user_auth import (
    allows_sandbox_credentials,
    get_secrets,
    get_secrets_store,
    get_user_settings,
)
from openhands.app_server.utils import customer_gateway_hooks, secret_proxy_hooks
from openhands.app_server.utils.dependencies import get_dependencies
from openhands.app_server.utils.docker_utils import (
    sandbox_url_for_app_server,
)
from openhands.sdk.agent.acp_file_credentials import is_valid_codex_auth
from openhands.sdk.mcp.config import MCPServer, dump_mcp_config
from openhands.sdk.secret import StaticSecret
from openhands.sdk.settings import ACPAgentSettings
from openhands.sdk.skills import KeywordTrigger, TaskTrigger
from openhands.sdk.workspace.remote.async_remote_workspace import AsyncRemoteWorkspace

# Handle anext compatibility for Python < 3.10
if sys.version_info >= (3, 10):
    from builtins import anext
else:

    async def anext(async_iterator):
        """Compatibility function for anext in Python < 3.10"""
        return await async_iterator.__anext__()


# We use the get_dependencies method here to signal to the OpenAPI docs that this endpoint
# is protected. The actual protection is provided by SetAuthCookieMiddleware
router = APIRouter(
    prefix='/app-conversations', tags=['Conversations'], dependencies=get_dependencies()
)
logger = logging.getLogger(__name__)
app_conversation_service_dependency = depends_app_conversation_service()
app_conversation_info_service_dependency = depends_app_conversation_info_service()
app_conversation_start_task_service_dependency = (
    depends_app_conversation_start_task_service()
)
user_context_dependency = depends_user_context()
db_session_dependency = depends_db_session()
httpx_client_dependency = depends_httpx_client()
sandbox_service_dependency = depends_sandbox_service()
sandbox_spec_service_dependency = depends_sandbox_spec_service()
CONFIGURATION_ADDITIONS_CAPABILITY = 'conversation_configuration_additions_v1'
CONVERSATION_MCP_INSTALL_CAPABILITY = 'conversation_mcp_install_v1'
MODEL_ROUTER_ROUTES_CAPABILITY = 'conversation_model_router_routes_v1'


def _custom_secret_value(secrets: Secrets | None, name: str) -> str | None:
    custom_secret = secrets.custom_secrets.get(name) if secrets else None
    if custom_secret is None:
        return None
    return custom_secret.secret.get_secret_value()


def _has_api_key(value: str | None) -> bool:
    return bool(value and value.strip())


def _request_or_stored_secret_value(
    secrets: Secrets | None,
    request_secrets: dict[str, SecretStr],
    name: str,
) -> str | None:
    if name in request_secrets:
        return request_secrets[name].get_secret_value()
    return _custom_secret_value(secrets, name)


async def _resolve_acp_agent_settings(
    request: AppConversationStartRequest,
    user_context: UserContext,
) -> ACPAgentSettings | None:
    user = await user_context.get_user_info(
        resolve_agent_profile=True,
        override_agent_profile_id=request.agent_profile_id,
    )
    agent_settings = user.agent_settings
    if isinstance(agent_settings, ACPAgentSettings):
        return agent_settings
    return None


async def _validate_codex_credentials(
    agent_settings: ACPAgentSettings | None,
    request: AppConversationStartRequest,
    secrets_store: SecretsStore,
) -> None:
    if not (agent_settings is not None and agent_settings.acp_server == 'codex'):
        return

    secrets = await secrets_store.load()
    api_secrets = request.secrets or {}
    codex_auth = _request_or_stored_secret_value(
        secrets, api_secrets, 'CODEX_AUTH_JSON'
    )
    api_keys = (
        _request_or_stored_secret_value(secrets, api_secrets, 'OPENAI_API_KEY'),
        _request_or_stored_secret_value(secrets, api_secrets, 'CODEX_API_KEY'),
    )
    if is_valid_codex_auth(codex_auth) or any(map(_has_api_key, api_keys)):
        return

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=(
            'Connect your Codex account or set an API key before starting a '
            'Codex conversation.'
        ),
    )


async def _validate_acp_start(
    request: AppConversationStartRequest,
    user_context: UserContext,
    secrets_store: SecretsStore,
) -> None:
    """Pre-flight the ACP agent settings a conversation is about to start with."""
    agent_settings = await _resolve_acp_agent_settings(request, user_context)
    validate_acp_provider_surfaced(agent_settings)
    await _validate_codex_credentials(agent_settings, request, secrets_store)


@dataclass
class AgentServerContext:
    """Context for accessing the agent server for a conversation."""

    conversation: AppConversationInfo
    sandbox: SandboxInfo
    sandbox_spec: SandboxSpecInfo
    agent_server_url: str
    session_api_key: str | None


async def _get_agent_server_context(
    conversation_id: UUID,
    app_conversation_service: AppConversationService,
    sandbox_service: SandboxService,
    sandbox_spec_service: SandboxSpecService,
) -> AgentServerContext | JSONResponse | None:
    """Get the agent server context for a conversation.

    This helper retrieves all necessary information to communicate with the
    agent server for a given conversation, including the sandbox info,
    sandbox spec, and agent server URL.

    Args:
        conversation_id: The conversation ID
        app_conversation_service: Service for conversation operations
        sandbox_service: Service for sandbox operations
        sandbox_spec_service: Service for sandbox spec operations

    Returns:
        AgentServerContext if successful, JSONResponse(404) if conversation
        not found, or None if sandbox is not running (e.g. closed conversation).
    """
    # Get the conversation info
    conversation = await app_conversation_service.get_app_conversation(conversation_id)
    if not conversation:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={'error': f'Conversation {conversation_id} not found'},
        )

    # Get the sandbox info
    sandbox = await sandbox_service.get_sandbox(conversation.sandbox_id)
    if not sandbox:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={'error': f'Sandbox not found for conversation {conversation_id}'},
        )
    # Return None for paused sandboxes (closed conversation)
    if sandbox.status == SandboxStatus.PAUSED:
        return None
    # Return 404 for other non-running states (STARTING, ERROR, MISSING)
    if sandbox.status != SandboxStatus.RUNNING:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={'error': f'Sandbox not ready for conversation {conversation_id}'},
        )

    # Get the sandbox spec to find the working directory
    sandbox_spec = await sandbox_spec_service.resolve_existing_sandbox_spec(
        sandbox.sandbox_spec_id, sandbox.id
    )

    # Get the agent server URL
    if not sandbox.exposed_urls:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={'error': 'No agent server URL found for sandbox'},
        )

    agent_server_url = None
    for exposed_url in sandbox.exposed_urls:
        if exposed_url.name == AGENT_SERVER:
            agent_server_url = exposed_url.url
            break

    if not agent_server_url:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={'error': 'Agent server URL not found in sandbox'},
        )

    agent_server_url = sandbox_url_for_app_server(agent_server_url)

    return AgentServerContext(
        conversation=conversation,
        sandbox=sandbox,
        sandbox_spec=sandbox_spec,
        agent_server_url=agent_server_url,
        session_api_key=sandbox.session_api_key,
    )


# Query parameter shared by the endpoints that read a conversation's workspace.
RepositoryQuery = Annotated[
    str | None,
    Query(
        description=(
            'Folder name of the repository to read, as returned in the '
            "conversation's ``repositories[].folder``. Defaults to the primary "
            'repository, or the working folder when there is none.'
        ),
    ),
]


# Sandboxes started before the workspace moved into the home directory still
# report the frontend's old ``/workspace/project`` convention.
LEGACY_WORKING_DIR_ROOT = '/workspace'


def _conversation_working_dir(ctx: AgentServerContext) -> str:
    """The conversation's authoritative working directory.

    At launch the service pins the *actual* working directory — the one the
    runtime cloned into, nested under the conversation id under any grouping
    strategy — into the ``archiveworkspacepath`` tag. That is the value every
    read endpoint must anchor on; the sandbox spec's base ``working_dir`` is
    only the bare ``/workspace/project`` and is wrong under grouping.

    Falls back to the sandbox-spec working directory only when the tag is
    missing (e.g. a conversation started before the tag was pinned), so the
    endpoint degrades to the previous behavior rather than 500-ing.
    """
    pinned = ctx.conversation.tags.get(ARCHIVE_WORKSPACE_PATH_TAG_KEY)
    if pinned:
        return pinned
    return ctx.sandbox_spec.working_dir


def _conversation_roots(ctx: AgentServerContext) -> list[ConversationRoot]:
    """The folders this conversation's read endpoints serve, in order.

    Anchored on the conversation's authoritative (launch-pinned) working
    directory so the roots are correct under every grouping strategy; the
    sandbox spec's base ``working_dir`` is only the bare ``/workspace/project``
    and is wrong when the workspace is nested under the conversation id.
    """
    return conversation_roots(
        _conversation_working_dir(ctx),
        ctx.conversation.selected_repository,
        ctx.conversation.additional_repositories,
    )


def _select_root(ctx: AgentServerContext, repository: str | None) -> ConversationRoot:
    """The folder a read request is about: the primary's by default.

    Every repository of a multi-repository conversation has its own folder
    under the working directory; ``repository`` names one of them. A name that
    is not one of the conversation's cloned repositories is a 404.

    Roots are anchored on ``_conversation_working_dir`` (the launch-pinned,
    grouping-correct working directory) rather than the sandbox spec's bare
    ``working_dir``; see ``_conversation_roots``.
    """
    root = select_root(_conversation_roots(ctx), repository)
    if root is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'Repository folder {repository!r} is not part of this conversation',
        )
    return root


# Read methods


def _parse_tag_filters(items: list[str] | None) -> dict[str, str] | None:
    """Parse repeatable ``key=value`` tag filter items into a dict."""
    if not items:
        return None
    tags: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition('=')
        if not sep or not key:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid tags__contains filter '{item}': expected key=value",
            )
        tags[key] = value
    return tags


def _for_caller(
    conversation: AppConversation, credentials_allowed: bool
) -> AppConversation:
    """``conversation`` as the caller may see it: without the session key of
    its sandbox when the caller has no sandbox access."""
    if credentials_allowed:
        return conversation
    return conversation.model_copy(update={'session_api_key': None})


@router.get('/search')
async def search_app_conversations(
    title__contains: Annotated[
        str | None,
        Query(title='Filter by title containing this string'),
    ] = None,
    created_at__gte: Annotated[
        datetime | None,
        Query(title='Filter by created_at greater than or equal to this datetime'),
    ] = None,
    created_at__lt: Annotated[
        datetime | None,
        Query(title='Filter by created_at less than this datetime'),
    ] = None,
    updated_at__gte: Annotated[
        datetime | None,
        Query(title='Filter by updated_at greater than or equal to this datetime'),
    ] = None,
    updated_at__lt: Annotated[
        datetime | None,
        Query(title='Filter by updated_at less than this datetime'),
    ] = None,
    sandbox_id__eq: Annotated[
        str | None,
        Query(title='Filter by exact sandbox_id'),
    ] = None,
    tags__contains: Annotated[
        list[str] | None,
        Query(title='Filter by tags as repeatable key=value items; all must match'),
    ] = None,
    page_id: Annotated[
        str | None,
        Query(title='Optional next_page_id from the previously returned page'),
    ] = None,
    limit: Annotated[
        int,
        Query(
            title='The max number of results in the page',
            gt=0,
            le=100,
        ),
    ] = 100,
    include_sub_conversations: Annotated[
        bool,
        Query(
            title='If True, include sub-conversations in the results. If False (default), exclude all sub-conversations.'
        ),
    ] = False,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_credentials_allowed: bool = Depends(allows_sandbox_credentials),
) -> AppConversationPage:
    """Search / List sandboxed conversations."""
    page = await app_conversation_service.search_app_conversations(
        title__contains=title__contains,
        created_at__gte=created_at__gte,
        created_at__lt=created_at__lt,
        updated_at__gte=updated_at__gte,
        updated_at__lt=updated_at__lt,
        sandbox_id__eq=sandbox_id__eq,
        tags__contains=_parse_tag_filters(tags__contains),
        page_id=page_id,
        limit=limit,
        include_sub_conversations=include_sub_conversations,
    )
    page.items = [_for_caller(item, sandbox_credentials_allowed) for item in page.items]
    return page


@router.get('/count')
async def count_app_conversations(
    title__contains: Annotated[
        str | None,
        Query(title='Filter by title containing this string'),
    ] = None,
    created_at__gte: Annotated[
        datetime | None,
        Query(title='Filter by created_at greater than or equal to this datetime'),
    ] = None,
    created_at__lt: Annotated[
        datetime | None,
        Query(title='Filter by created_at less than this datetime'),
    ] = None,
    updated_at__gte: Annotated[
        datetime | None,
        Query(title='Filter by updated_at greater than or equal to this datetime'),
    ] = None,
    updated_at__lt: Annotated[
        datetime | None,
        Query(title='Filter by updated_at less than this datetime'),
    ] = None,
    sandbox_id__eq: Annotated[
        str | None,
        Query(title='Filter by exact sandbox_id'),
    ] = None,
    tags__contains: Annotated[
        list[str] | None,
        Query(title='Filter by tags as repeatable key=value items; all must match'),
    ] = None,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
) -> int:
    """Count sandboxed conversations matching the given filters."""
    return await app_conversation_service.count_app_conversations(
        title__contains=title__contains,
        created_at__gte=created_at__gte,
        created_at__lt=created_at__lt,
        updated_at__gte=updated_at__gte,
        updated_at__lt=updated_at__lt,
        sandbox_id__eq=sandbox_id__eq,
        tags__contains=_parse_tag_filters(tags__contains),
    )


@router.get('')
async def batch_get_app_conversations(
    ids: Annotated[list[str], Query()],
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_credentials_allowed: bool = Depends(allows_sandbox_credentials),
) -> list[AppConversation | None]:
    """Get a batch of sandboxed conversations given their ids. Return None for any missing.

    Accepts UUIDs as strings (with or without dashes) and converts them internally.
    Returns 400 Bad Request if any string cannot be converted to a valid UUID.
    """
    if len(ids) >= 100:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Too many ids requested. Maximum is 99.',
        )

    uuids: list[UUID] = []
    invalid_ids: list[str] = []
    for id_str in ids:
        try:
            uuids.append(UUID(id_str))
        except ValueError:
            invalid_ids.append(id_str)

    if invalid_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Invalid UUID format for ids: {invalid_ids}',
        )

    app_conversations = await app_conversation_service.batch_get_app_conversations(
        uuids
    )
    return [
        conversation and _for_caller(conversation, sandbox_credentials_allowed)
        for conversation in app_conversations
    ]


@router.post('')
async def start_app_conversation(
    request: Request,
    start_request: AppConversationStartRequest,
    user_context: UserContext = user_context_dependency,
    secrets_store: SecretsStore = Depends(get_secrets_store),
    db_session: AsyncSession = db_session_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
) -> AppConversationStartTask:
    await _validate_acp_start(start_request, user_context, secrets_store)

    # Because we are processing after the request finishes, keep the db connection open
    set_db_session_keep_open(request.state, True)
    set_httpx_client_keep_open(request.state, True)

    try:
        """Start an app conversation start task and return it."""
        async_iter = app_conversation_service.start_app_conversation(start_request)
        result = await anext(async_iter)

        # Analytics: conversation requested (V1)
        try:
            analytics = get_analytics_service()
            if analytics:
                user_id = await user_context.get_user_id()
                if user_id:
                    ctx = await resolve_analytics_context(user_id)
                    analytics.track_conversation_requested(
                        ctx=ctx,
                        request_id=result.id,
                        trigger=start_request.trigger.value
                        if start_request.trigger
                        else None,
                        agent_type='default',
                        has_repository=start_request.selected_repository is not None,
                    )
        except Exception:
            logger.exception('analytics:conversation_requested:failed', stack_info=True)

        asyncio.create_task(_consume_remaining(async_iter, db_session, httpx_client))
        return result
    except BaseException:
        await db_session.close()
        await httpx_client.aclose()
        raise


@router.patch('/{conversation_id}')
async def update_app_conversation(
    conversation_id: str,
    update_request: AppConversationUpdateRequest,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_credentials_allowed: bool = Depends(allows_sandbox_credentials),
) -> AppConversation:
    try:
        info = await app_conversation_service.update_app_conversation(
            UUID(conversation_id), update_request
        )
    except ValueError as e:
        # Invalid repository or branch values are a client error, not a 500.
        logger.warning(f'Rejected conversation update {conversation_id}: {e}')
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    if info is None:
        raise HTTPException(404, 'unknown_app_conversation')
    return _for_caller(info, sandbox_credentials_allowed)


_MAYBE_SAVED = (
    'The message may have been saved; check the conversation events before '
    'sending it again.'
)


async def _forward_message(
    httpx_client: httpx.AsyncClient,
    agent_server_url: str,
    conversation_id: UUID,
    payload: dict[str, Any],
    session_api_key: str | None,
) -> str | None:
    """Forward the message; return a note for the caller or raise HTTPException."""
    try:
        response = await httpx_client.post(
            f'{agent_server_url}/api/conversations/{conversation_id}/events',
            json=payload,
            headers=({'X-Session-API-Key': session_api_key} if session_api_key else {}),
            timeout=30.0,
        )
    except (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
        httpx.UnsupportedProtocol,
    ) as e:
        logger.exception('Failed to reach agent server', stack_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Failed to reach agent server. The message was not sent.',
        ) from e
    except httpx.RequestError as e:
        logger.exception('No answer from agent server', stack_info=True)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=f'No answer from agent server ({type(e).__name__}). {_MAYBE_SAVED}',
        ) from e

    code = response.status_code
    if 200 <= code < 300:
        return None
    logger.error(
        f'Agent server returned error when sending message: {code} - {response.text}'
    )
    if code == status.HTTP_429_TOO_MANY_REQUESTS:
        # The agent server saves the message before it checks run capacity.
        return (
            'Message saved, but the agent did not start: the agent server '
            'reached its run limit. Do not resend the message.'
        )
    if code >= 500:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=f'Agent server error: {code}. {_MAYBE_SAVED}',
        )
    if code == status.HTTP_409_CONFLICT:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Agent server refused the message (409). The message was not saved.',
        )
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=f'Agent server error: {code}. The message was not saved.',
    )


@router.post(
    '/{conversation_id}/send-message',
    responses={
        404: {'description': 'Conversation or sandbox not found'},
        409: {
            'description': (
                'Not saved: the sandbox is not running (resume it first via '
                'POST /sandboxes/{id}/resume) or the agent server refused the '
                'message'
            )
        },
        410: {'description': 'Conversation is archived (sandbox no longer exists)'},
        502: {
            'description': (
                'Not saved: the agent server could not be reached or rejected '
                'the message'
            )
        },
        503: {'description': 'Sandbox is in error state or agent server unavailable'},
        504: {
            'description': (
                'The message may have been saved: the agent server gave no '
                'definitive answer'
            )
        },
    },
)
async def send_message_to_conversation(
    conversation_id: UUID,
    request: AppSendMessageRequest,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> AppSendMessageResponse:
    """Send a follow-up message to an existing conversation.

    This REST endpoint provides a simplified way to send messages to a running
    conversation without requiring a WebSocket connection.

    **Alternative Approaches:**

    This endpoint is a convenience wrapper. You can also interact with the agent
    server directly using:

    1. **WebSocket**: Connect to the agent server's WebSocket endpoint for
       real-time bidirectional communication
    2. **Agent Server REST API**: Call the agent server's REST endpoints directly
       using the `conversation_url` from `GET /api/v1/app-conversations/{id}`

    **Design Note:**

    This endpoint is intentionally a thin proxy that forwards messages to the
    agent server without additional processing logic. Any custom processing
    (validation, transformation, side effects) should be implemented via
    webhook callbacks, not in this endpoint. This ensures that direct agent
    server invocation and this convenience endpoint remain functionally equivalent.

    **Prerequisites:**

    - The sandbox must be in RUNNING state
    - If the sandbox is PAUSED, call `POST /api/v1/sandboxes/{sandbox_id}/resume` first
    - If the sandbox is STARTING, wait for it to reach RUNNING state

    **Error responses:**

    - 404: Conversation or sandbox not found
    - 409: Not saved. The sandbox exists but is not running (PAUSED, STARTING,
      STOPPING), or the agent server refused the message
    - 410: Conversation is archived (sandbox no longer exists)
    - 502: Not saved. The agent server could not be reached or rejected the
      message; retrying is safe
    - 503: Sandbox is in ERROR state or agent server is unavailable
    - 504: The message was forwarded but the agent server gave no definitive
      answer, so it may have been saved. Check the conversation events before
      sending it again

    Args:
        conversation_id: The UUID of the conversation to send the message to
        request: The message content and options

    Returns:
        AppSendMessageResponse with success status and sandbox state
    """
    # Get conversation info
    conversation = await app_conversation_service.get_app_conversation(conversation_id)
    if not conversation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'Conversation {conversation_id} not found',
        )

    # Get sandbox info
    sandbox = await sandbox_service.get_sandbox(conversation.sandbox_id)
    if not sandbox:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'Sandbox not found for conversation {conversation_id}',
        )

    # Check sandbox status - require RUNNING state
    if sandbox.status == SandboxStatus.MISSING:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail='Conversation is archived. The sandbox no longer exists.',
        )

    if sandbox.status == SandboxStatus.ERROR:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Sandbox is in an error state and cannot accept messages.',
        )

    if sandbox.status != SandboxStatus.RUNNING:
        # Sandbox exists but is not running (PAUSED, STARTING, STOPPING, etc.)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f'Sandbox is {sandbox.status.value}. '
                f'Use POST /api/v1/sandboxes/{sandbox.id}/resume to resume it first.'
            ),
        )

    # Get agent server URL from sandbox
    if not sandbox.exposed_urls:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='No agent server URL found for sandbox.',
        )

    agent_server_url = None
    for exposed_url in sandbox.exposed_urls:
        if exposed_url.name == AGENT_SERVER:
            agent_server_url = exposed_url.url
            break

    if not agent_server_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Agent server URL not found in sandbox.',
        )

    agent_server_url = sandbox_url_for_app_server(agent_server_url)

    payload = {
        'role': request.role,
        'content': [item.model_dump() for item in request.content],
        'run': request.run,
    }
    message = await _forward_message(
        httpx_client,
        agent_server_url,
        conversation_id,
        payload,
        sandbox.session_api_key,
    )
    return AppSendMessageResponse(
        success=True,
        sandbox_status=sandbox.status,
        message=message,
    )


def _sandbox_router_profile_name(profile_name: str, content_hash: str) -> str:
    """Return a stable agent-server profile/route name for this LLM snapshot."""
    safe_profile = re.sub(r'[^A-Za-z0-9._-]+', '-', profile_name).lstrip('.-_')
    safe_profile = safe_profile or 'profile'
    suffix = f'-{content_hash}'
    max_prefix_length = 64 - len(suffix)
    safe_profile = safe_profile[:max_prefix_length].rstrip('.-_') or 'profile'
    return f'{safe_profile}{suffix}'


async def _raise_agent_server_status(response: httpx.Response) -> None:
    response.raise_for_status()


async def _ensure_agent_server_capability(
    httpx_client: httpx.AsyncClient,
    *,
    agent_server_url: str,
    required_capability: str,
    action: str,
) -> None:
    try:
        response = await httpx_client.get(
            f'{agent_server_url}/server_info', timeout=10.0
        )
        await _raise_agent_server_status(response)
    except httpx.HTTPStatusError as e:
        raise HTTPException(
            status_code=_agent_server_error_status(e.response.status_code),
            detail=f'Agent server error: {e.response.status_code}',
        ) from e
    except httpx.RequestError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Failed to reach agent server.',
        ) from e

    server_info = response.json()
    capabilities = server_info.get('capabilities') or []
    if required_capability in capabilities:
        return

    version = server_info.get('version') or server_info.get('sdk_version') or 'unknown'
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f'This conversation is running agent-server {version}, which does not '
            f'support {action}. Start a new conversation to use this feature.'
        ),
    )


async def _save_router_profile(
    httpx_client: httpx.AsyncClient,
    *,
    agent_server_url: str,
    profile_name: str,
    llm_payload: dict[str, Any],
    headers: dict[str, str],
) -> None:
    response = await httpx_client.post(
        f'{agent_server_url}/api/profiles/{profile_name}',
        json={'include_secrets': True, 'llm': llm_payload},
        headers=headers,
        timeout=30.0,
    )
    await _raise_agent_server_status(response)


async def _delete_router_profile(
    httpx_client: httpx.AsyncClient,
    *,
    agent_server_url: str,
    profile_name: str,
    headers: dict[str, str],
) -> None:
    response = await httpx_client.delete(
        f'{agent_server_url}/api/profiles/{profile_name}',
        headers=headers,
        timeout=30.0,
    )
    await _raise_agent_server_status(response)


async def _cleanup_router_profile(
    httpx_client: httpx.AsyncClient,
    *,
    agent_server_url: str,
    profile_name: str,
    headers: dict[str, str],
) -> None:
    try:
        await _delete_router_profile(
            httpx_client,
            agent_server_url=agent_server_url,
            profile_name=profile_name,
            headers=headers,
        )
    except httpx.HTTPStatusError as e:
        if e.response.status_code != status.HTTP_404_NOT_FOUND:
            logger.warning(
                'Failed to delete transient router profile %r: %s - %s',
                profile_name,
                e.response.status_code,
                e.response.text,
            )
    except httpx.RequestError:
        logger.warning(
            'Failed to reach agent server while deleting transient router profile %r',
            profile_name,
        )


async def _model_router_has_route(
    httpx_client: httpx.AsyncClient,
    *,
    agent_server_url: str,
    conversation_id: UUID,
    route_name: str,
    headers: dict[str, str],
) -> bool:
    response = await httpx_client.get(
        f'{agent_server_url}/api/conversations/{conversation_id}/model_router',
        headers=headers,
        timeout=30.0,
    )
    await _raise_agent_server_status(response)
    routes = response.json().get('routes', [])
    return any(route.get('name') == route_name for route in routes)


async def _add_model_router_route(
    httpx_client: httpx.AsyncClient,
    *,
    agent_server_url: str,
    conversation_id: UUID,
    profile_name: str,
    route_name: str,
    headers: dict[str, str],
) -> None:
    response = await httpx_client.post(
        f'{agent_server_url}/api/conversations/{conversation_id}/model_router/routes',
        json={'profile_name': profile_name, 'route_name': route_name},
        headers=headers,
        timeout=30.0,
    )
    await _raise_agent_server_status(response)


async def _switch_model_router_route(
    httpx_client: httpx.AsyncClient,
    *,
    agent_server_url: str,
    conversation_id: UUID,
    route_name: str,
    headers: dict[str, str],
) -> None:
    response = await httpx_client.patch(
        f'{agent_server_url}/api/conversations/{conversation_id}/model_router',
        json={'selection': {'mode': 'manual', 'manual_route_name': route_name}},
        headers=headers,
        timeout=30.0,
    )
    await _raise_agent_server_status(response)


def _session_headers(ctx: 'AgentServerContext') -> dict[str, str]:
    return {'X-Session-API-Key': ctx.session_api_key} if ctx.session_api_key else {}


async def _get_running_agent_server_context(
    conversation_id: UUID,
    *,
    action: str,
    app_conversation_service: AppConversationService,
    sandbox_service: SandboxService,
    sandbox_spec_service: SandboxSpecService,
) -> 'AgentServerContext':
    ctx = await _get_agent_server_context(
        conversation_id,
        app_conversation_service,
        sandbox_service,
        sandbox_spec_service,
    )
    if isinstance(ctx, JSONResponse):
        raise HTTPException(
            status_code=ctx.status_code,
            detail=f'Conversation {conversation_id} is not reachable',
        )
    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f'Sandbox is paused; resume it before {action}.',
        )
    return ctx


def _agent_server_error_status(status_code: int) -> int:
    if status_code in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_404_NOT_FOUND,
        status.HTTP_422_UNPROCESSABLE_ENTITY,
    ):
        return status_code
    return status.HTTP_502_BAD_GATEWAY


def _model_router_switch_error_status(response: httpx.Response) -> int:
    if response.status_code == status.HTTP_409_CONFLICT:
        return status.HTTP_409_CONFLICT
    return _agent_server_error_status(response.status_code)


def _model_router_switch_error_detail(response: httpx.Response) -> str:
    if response.status_code == status.HTTP_409_CONFLICT:
        if 'Profile limit reached' in response.text:
            return (
                'The conversation sandbox cannot save another temporary LLM '
                'profile because its agent-server profile store is full. Start '
                'a new conversation to switch profiles.'
            )
        return 'Agent server conflict while switching profiles.'
    return f'Agent server error: {response.status_code}'


async def _post_agent_server_conversation_config(
    httpx_client: httpx.AsyncClient,
    *,
    agent_server_url: str,
    conversation_id: UUID,
    path_suffix: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    log_name: str,
) -> None:
    try:
        response = await httpx_client.post(
            f'{agent_server_url}/api/conversations/{conversation_id}/{path_suffix}',
            json=payload,
            headers=headers,
            timeout=30.0,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as e:
        logger.exception(
            'Agent server returned error while adding conversation %s: %s - %s',
            log_name,
            e.response.status_code,
            e.response.text,
            stack_info=True,
        )
        raise HTTPException(
            status_code=_agent_server_error_status(e.response.status_code),
            detail=f'Agent server error: {e.response.status_code}',
        ) from e
    except httpx.RequestError as e:
        logger.exception(
            'Failed to reach agent server while adding conversation %s',
            log_name,
            stack_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Failed to reach agent server.',
        ) from e


def _serialize_static_secret(secret: StaticSecret) -> dict[str, Any]:
    return secret.model_dump(mode='json', context={'expose_secrets': True})


def _select_existing_conversation_secrets(
    stored_secrets: Secrets | None,
    names: list[str],
) -> dict[str, dict[str, Any]]:
    available = stored_secrets.custom_secrets if stored_secrets else {}
    missing = [name for name in names if name not in available]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Secret '{missing[0]}' not found",
        )
    return {
        name: _serialize_static_secret(custom_secret_to_static(available[name]))
        for name in names
    }


def _serialize_custom_conversation_secret(
    value: SecretStr | StaticSecret,
) -> dict[str, Any]:
    if isinstance(value, StaticSecret):
        return _serialize_static_secret(value)
    return _serialize_static_secret(
        StaticSecret(
            value=value,
            **secret_scope_fields(CustomSecretScope.PERSONAL),
        )
    )


def _select_mcp_servers(
    user_settings: Settings | None,
    names: list[str],
) -> dict[str, MCPServer]:
    if user_settings is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Settings not found',
        )
    available = user_settings.agent_settings.mcp_config or {}
    missing = [name for name in names if name not in available]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"MCP server '{missing[0]}' not found",
        )
    return {name: available[name] for name in names}


def _serialize_mcp_servers(mcp_servers: dict[str, MCPServer]) -> dict[str, Any]:
    return dump_mcp_config(mcp_servers, context={'expose_secrets': 'plaintext'})


async def _persist_conversation_model(
    app_conversation_info_service: AppConversationInfoService,
    conversation_id: UUID,
    model: str,
) -> None:
    """Persist ``llm_model`` on the conversation record so the UI chip/header
    reflects a model switch on the next fetch.

    Best-effort: a save failure is logged but never undoes the switch the
    agent-server already accepted.
    """
    try:
        info = await app_conversation_info_service.get_app_conversation_info(
            conversation_id,
        )
        if info is not None and info.llm_model != model:
            info.llm_model = model
            await app_conversation_info_service.save_app_conversation_info(info)
    except Exception:
        logger.exception(
            'Failed to persist new llm_model on conversation %s after model '
            'switch — chip may be stale until the next refresh.',
            conversation_id,
            stack_info=True,
        )


@router.post(
    '/{conversation_id}/secrets',
    response_model=Success,
)
async def add_conversation_secrets(
    conversation_id: UUID,
    request: AddConversationSecretsRequest,
    user_secrets: Secrets | None = Depends(get_secrets),
    user_context: UserContext = user_context_dependency,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> Success:
    """Attach saved or one-off secrets to a running conversation only.

    Existing secret names are resolved server-side from the user's personal and
    organization-accessible secret store. Inline values are forwarded to the
    agent server without being persisted in Enterprise settings. A saved secret
    with proxy delivery is attached as a placeholder, never as its value.
    """
    ctx = await _get_running_agent_server_context(
        conversation_id,
        action='adding secrets',
        app_conversation_service=app_conversation_service,
        sandbox_service=sandbox_service,
        sandbox_spec_service=sandbox_spec_service,
    )
    requested_names = [*request.secret_names, *request.secrets]
    if any(is_broker_withheld_secret_name(name) for name in requested_names):
        from server.gitlab_relay.policy import gitlab_suppressed_for_sandbox

        if await gitlab_suppressed_for_sandbox(ctx.sandbox.id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='Restricted credentials cannot be attached to this sandbox.',
            )
    proxy_secrets: dict[str, StaticSecret] = {}
    if secret_proxy_hooks.enabled():
        get_effective_org_id = getattr(user_context, 'get_effective_org_id', None)
        proxy_secrets = await secret_proxy_hooks.launch_secrets(
            user_id=await user_context.get_user_id(),
            org_id=await get_effective_org_id() if get_effective_org_id else None,
            org_only=False,
            names=request.secret_names,
            taken=(),
            sandbox_id=ctx.sandbox.id,
            conversation_id=conversation_id,
            sandbox_service=sandbox_service,
            fail_on_egress=True,
        )
    payload_secrets = _select_existing_conversation_secrets(
        user_secrets,
        [name for name in request.secret_names if name not in proxy_secrets],
    )
    payload_secrets.update(
        {
            name: _serialize_static_secret(secret)
            for name, secret in proxy_secrets.items()
        }
    )
    payload_secrets.update(
        {
            name: _serialize_custom_conversation_secret(value)
            for name, value in request.secrets.items()
        }
    )
    await _ensure_agent_server_capability(
        httpx_client,
        agent_server_url=ctx.agent_server_url,
        required_capability=CONFIGURATION_ADDITIONS_CAPABILITY,
        action='adding secrets to a running conversation',
    )
    await _post_agent_server_conversation_config(
        httpx_client,
        agent_server_url=ctx.agent_server_url,
        conversation_id=conversation_id,
        path_suffix='secrets',
        payload={'secrets': payload_secrets},
        headers=_session_headers(ctx),
        log_name='secrets',
    )
    return Success()


@router.post(
    '/{conversation_id}/mcp',
    response_model=Success,
)
async def add_conversation_mcp_servers(
    conversation_id: UUID,
    request: AddConversationMcpServersRequest,
    user_settings: Settings | None = Depends(get_user_settings),
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> Success:
    """Attach saved or one-off MCP servers to a running conversation only.

    Existing MCP server names are resolved from effective user settings, which
    include personal and organization-accessible entries. Inline definitions are
    forwarded to the agent server without being persisted in Enterprise settings.
    """
    ctx = await _get_running_agent_server_context(
        conversation_id,
        action='adding MCP servers',
        app_conversation_service=app_conversation_service,
        sandbox_service=sandbox_service,
        sandbox_spec_service=sandbox_spec_service,
    )
    selected_servers = _select_mcp_servers(user_settings, request.mcp_server_names)
    selected_servers.update(request.mcp_servers)
    await _ensure_agent_server_capability(
        httpx_client,
        agent_server_url=ctx.agent_server_url,
        required_capability=CONVERSATION_MCP_INSTALL_CAPABILITY,
        action='adding MCP servers to a running conversation',
    )
    await _post_agent_server_conversation_config(
        httpx_client,
        agent_server_url=ctx.agent_server_url,
        conversation_id=conversation_id,
        path_suffix='mcp',
        payload={'mcp_servers': _serialize_mcp_servers(selected_servers)},
        headers=_session_headers(ctx),
        log_name='MCP servers',
    )
    return Success()


@router.post(
    '/{conversation_id}/switch_profile',
    responses={
        404: {'description': 'Conversation, sandbox, or profile not found'},
        409: {'description': 'Sandbox is not running'},
        422: {'description': 'Profile links to a missing provider connection'},
        502: {'description': 'Agent server returned an error'},
    },
)
async def switch_conversation_profile(
    conversation_id: UUID,
    request: SwitchProfileRequest,
    user_settings: Settings | None = Depends(get_user_settings),
    user_context: UserContext = user_context_dependency,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    app_conversation_info_service: AppConversationInfoService = (
        app_conversation_info_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> Success:
    """Switch the running conversation's LLM to a saved profile.

    Profiles live in the app-server's user settings, not on the sandbox FS,
    so we resolve the profile here, save a content-addressed sandbox profile
    long enough for the model router to load it, and pin the conversation's
    model router to that profile's route.
    """
    if user_settings is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Settings not found',
        )

    profile_llm = user_settings.llm_profiles.get(request.profile_name)
    if profile_llm is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Profile '{request.profile_name}' not found",
        )

    # Resolve the saved profile for the agent server: provider-default base_url,
    # plus the effective settings key when the profile carries none (managed
    # profiles persist a masked key, so without this the agent server would hit
    # the litellm proxy unauthenticated). Locally, profiles carry their own key.
    # A linked profile takes its key and base_url from its provider connection;
    # a missing connection is a config problem, so 422 before the switch.
    settings_llm = getattr(user_settings.agent_settings, 'llm', None)
    try:
        profile_llm = resolve_profile_llm(
            profile_llm,
            managed_proxy_url=LITE_LLM_API_URL,
            fallback_api_key=getattr(settings_llm, 'api_key', None),
            connections=await user_context.get_provider_connections(),
            strict=True,
        )
    except ProviderConnectionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.profile_detail,
        ) from exc
    profile_llm = detach_provider_connection(profile_llm)

    # The agent-server's model router route API loads profiles from the sandbox
    # profile store and registers them by profile-name-derived usage_id. Use a
    # content-addressed sandbox profile name so profile edits create a fresh
    # registry slot and repeated switches to the same snapshot reuse the route.
    fingerprint = profile_llm.model_dump(
        mode='json',
        exclude={'usage_id'},
        exclude_none=True,
        context={'expose_secrets': True},
    )
    content_hash = hashlib.sha1(
        json.dumps(fingerprint, sort_keys=True, default=str).encode('utf-8'),
    ).hexdigest()[:12]
    router_profile_name = _sandbox_router_profile_name(
        request.profile_name, content_hash
    )
    route_name = router_profile_name
    profile_llm = profile_llm.model_copy(
        update={'usage_id': f'profile:{router_profile_name}'},
    )

    ctx = await _get_agent_server_context(
        conversation_id,
        app_conversation_service,
        sandbox_service,
        sandbox_spec_service,
    )
    if isinstance(ctx, JSONResponse):
        # Helper already framed a 404 response; mirror its status code.
        raise HTTPException(
            status_code=ctx.status_code,
            detail=f'Conversation {conversation_id} is not reachable',
        )
    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Sandbox is paused; resume it before switching profiles.',
        )

    try:
        profile_llm = await customer_gateway_hooks.bind_profile_llm(
            profile_llm, ctx.sandbox
        )
    except Exception as exc:
        if not customer_gateway_hooks.is_gateway_error(exc):
            raise
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='Profile is not available through the customer gateway',
        ) from exc

    llm_payload = profile_llm.model_dump(
        mode='json',
        exclude_none=True,
        context={'expose_secrets': True},
    )
    headers = {'X-Session-API-Key': ctx.session_api_key} if ctx.session_api_key else {}

    await _ensure_agent_server_capability(
        httpx_client,
        agent_server_url=ctx.agent_server_url,
        required_capability=MODEL_ROUTER_ROUTES_CAPABILITY,
        action='switching LLM profiles in a running conversation',
    )

    router_profile_saved = False
    try:
        await _save_router_profile(
            httpx_client,
            agent_server_url=ctx.agent_server_url,
            profile_name=router_profile_name,
            llm_payload=llm_payload,
            headers=headers,
        )
        router_profile_saved = True
        if not await _model_router_has_route(
            httpx_client,
            agent_server_url=ctx.agent_server_url,
            conversation_id=conversation_id,
            route_name=route_name,
            headers=headers,
        ):
            await _add_model_router_route(
                httpx_client,
                agent_server_url=ctx.agent_server_url,
                conversation_id=conversation_id,
                profile_name=router_profile_name,
                route_name=route_name,
                headers=headers,
            )
        await _switch_model_router_route(
            httpx_client,
            agent_server_url=ctx.agent_server_url,
            conversation_id=conversation_id,
            route_name=route_name,
            headers=headers,
        )
        logger.info(
            'Switched conversation %s to profile %r through model-router route %r '
            '(model=%s, base_url=%s, usage_id=%s)',
            conversation_id,
            request.profile_name,
            route_name,
            profile_llm.model,
            profile_llm.base_url,
            profile_llm.usage_id,
        )
    except httpx.HTTPStatusError as e:
        logger.exception(
            'Agent server returned error during model-router profile switch: '
            f'{e.response.status_code} - {e.response.text}',
            stack_info=True,
        )
        raise HTTPException(
            status_code=_model_router_switch_error_status(e.response),
            detail=_model_router_switch_error_detail(e.response),
        ) from e
    except httpx.RequestError as e:
        logger.exception(
            'Failed to reach agent server during model-router profile switch',
            stack_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Failed to reach agent server.',
        ) from e
    finally:
        if router_profile_saved:
            await _cleanup_router_profile(
                httpx_client,
                agent_server_url=ctx.agent_server_url,
                profile_name=router_profile_name,
                headers=headers,
            )

    # Persist the new model so the chat header reflects the swap on next fetch.
    await _persist_conversation_model(
        app_conversation_info_service, conversation_id, profile_llm.model
    )

    return Success()


async def _proxy_acp_switch(
    conversation_id: UUID,
    endpoint: str,
    payload: dict[str, str],
    noun: str,
    app_conversation_service: AppConversationService,
    sandbox_service: SandboxService,
    sandbox_spec_service: SandboxSpecService,
    httpx_client: httpx.AsyncClient,
) -> None:
    """POST ``payload`` to the conversation's agent-server ``endpoint``.

    Raises the HTTPException the switch routes return: 409 for a paused
    sandbox, the agent-server's own 400/504, and 502 for anything else.
    """
    ctx = await _get_agent_server_context(
        conversation_id,
        app_conversation_service,
        sandbox_service,
        sandbox_spec_service,
    )
    if isinstance(ctx, JSONResponse):
        raise HTTPException(
            status_code=ctx.status_code,
            detail=f'Conversation {conversation_id} is not reachable',
        )
    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f'Sandbox is paused; resume it before switching {noun}.',
        )

    headers = {'X-Session-API-Key': ctx.session_api_key} if ctx.session_api_key else {}

    try:
        switch_response = await httpx_client.post(
            f'{ctx.agent_server_url}/api/conversations/{conversation_id}/{endpoint}',
            json=payload,
            headers=headers,
            timeout=30.0,
        )
        switch_response.raise_for_status()
        logger.info('ACP conversation %s: %s %r', conversation_id, endpoint, payload)
    except httpx.HTTPStatusError as e:
        logger.exception(
            f'Agent server returned error during {endpoint}: '
            f'{e.response.status_code} - {e.response.text}',
            stack_info=True,
        )
        # Surface agent-server's 400/504 directly (not-ACP or unsupported
        # value, timeout). A pre-run switch persists and returns 200 (SDK
        # #3764), so the agent-server no longer 409s here.
        if e.response.status_code in (400, 504):
            raise HTTPException(
                status_code=e.response.status_code,
                detail=f'Agent server error: {e.response.status_code}',
            ) from e
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f'Agent server error: {e.response.status_code}',
        ) from e
    except httpx.RequestError as e:
        logger.exception(
            f'Failed to reach agent server during {endpoint}', stack_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Failed to reach agent server.',
        ) from e


@router.post(
    '/{conversation_id}/switch_acp_model',
    responses={
        400: {
            'description': 'Agent is not ACP, or provider does not support model switching'
        },
        404: {'description': 'Conversation or sandbox not found'},
        409: {'description': 'Sandbox is paused; resume it before switching models'},
        502: {'description': 'Agent server returned an error'},
        504: {'description': 'ACP server did not respond to the model switch in time'},
    },
)
async def switch_conversation_acp_model(
    conversation_id: UUID,
    request: SwitchAcpModelRequest,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    app_conversation_info_service: AppConversationInfoService = (
        app_conversation_info_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> Success:
    """Switch the model of a running ACP conversation in place.

    Proxies to the agent-server's ``switch_acp_model`` endpoint, which issues
    a protocol-level ``session/set_model`` call to the ACP subprocess so the
    new model applies to subsequent turns without losing context. Persists the
    new model on the conversation record so the UI chip stays current.
    """
    await _proxy_acp_switch(
        conversation_id,
        'switch_acp_model',
        {'model': request.model},
        'models',
        app_conversation_service,
        sandbox_service,
        sandbox_spec_service,
        httpx_client,
    )
    # Persist so the conversation's model chip reflects the switch on next load.
    await _persist_conversation_model(
        app_conversation_info_service, conversation_id, request.model
    )

    return Success()


@router.post(
    '/{conversation_id}/switch_acp_effort',
    responses={
        400: {
            'description': "Agent is not ACP, or its current model doesn't offer the effort"
        },
        404: {'description': 'Conversation or sandbox not found'},
        409: {'description': 'Sandbox is paused; resume it before switching'},
        502: {'description': 'Agent server returned an error'},
        504: {'description': 'ACP server did not respond to the switch in time'},
    },
)
async def switch_conversation_acp_effort(
    conversation_id: UUID,
    request: SwitchAcpEffortRequest,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> Success:
    """Switch the reasoning effort of an ACP conversation.

    Proxies to the agent-server's ``switch_acp_effort`` endpoint, which applies
    the effort to subsequent turns of the live session (or persists it for a
    conversation not yet run). The agent-server reports the session's effort on
    the conversation itself, so nothing is stored here.
    """
    await _proxy_acp_switch(
        conversation_id,
        'switch_acp_effort',
        {'effort': request.effort},
        'reasoning effort',
        app_conversation_service,
        sandbox_service,
        sandbox_spec_service,
        httpx_client,
    )
    return Success()


async def _finalize_sandbox_delete(
    sandbox_service: SandboxService,
    app_conversation_info_service: AppConversationInfoService,
    sandbox_id: str,
    db_session: AsyncSession,
    httpx_client: httpx.AsyncClient,
    conversation_id: UUID | None = None,
    workspace_path: str | None = None,
) -> None:
    """Archive the conversation's workspace, then delete the sandbox if unreferenced.

    Runs detached (background task) AFTER the delete response was already returned.
    The workspace is captured FIRST — a conversation-scoped step, while the runtime
    is still up — and only if that succeeds (or archiving is not REQUIRED) is the
    sandbox torn down, and only when no other conversation still references it
    (under grouping a sibling conversation keeps it alive). When archiving is
    REQUIRED and fails, the sandbox + running runtime are kept so the runtime-api
    idle reap captures the workspace later (the durability backstop). delete_sandbox
    is sandbox-scoped (stop + delete) and knows nothing about conversations.
    """
    try:
        archived = await sandbox_service.archive_conversation_workspace(
            sandbox_id,
            conversation_id=conversation_id.hex if conversation_id else None,
            workspace_path=workspace_path,
        )
        if not archived:
            # REQUIRED archive failed: keep the sandbox + running runtime for the
            # runtime-api idle reap to capture (the durability backstop).
            logger.warning(
                'Workspace archive required but failed for %s; leaving the '
                'sandbox + runtime for the idle reap',
                sandbox_id,
            )
        else:
            conversation_count = (
                await app_conversation_info_service.count_conversations_by_sandbox_id(
                    sandbox_id
                )
            )
            if conversation_count == 0:
                await sandbox_service.delete_sandbox(sandbox_id)
        await db_session.commit()
    except Exception:
        # Any failure in the finalizer (a transient stop/lookup error, the count
        # query, the commit itself): do NOT commit a half-done delete, so no
        # orphaned row is left; the row + running runtime stay for the runtime-api
        # idle reap to capture + reap.
        logger.exception(
            'Deferred sandbox cleanup failed for %s; kept for retry',
            sandbox_id,
            stack_info=True,
        )
        await db_session.rollback()
    finally:
        await asyncio.gather(
            db_session.aclose(),
            httpx_client.aclose(),
        )


@router.delete('/{conversation_id}', responses={404: {'description': 'Item not found'}})
async def delete_app_conversation(
    request: Request,
    conversation_id: str,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    app_conversation_info_service: AppConversationInfoService = (
        app_conversation_info_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    db_session: AsyncSession = db_session_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> Success:
    """Delete an app conversation and its associated data.

    This endpoint deletes the conversation and cleans up sandbox resources
    if no other conversations are using the same sandbox.
    """
    try:
        conversation_uuid = UUID(conversation_id)
    except ValueError:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, 'Invalid conversation ID format'
        )

    # Get conversation info to check if it exists and get sandbox_id
    app_conversation_info = (
        await app_conversation_info_service.get_app_conversation_info(conversation_uuid)
    )
    if not app_conversation_info:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Conversation not found')

    sandbox_id = app_conversation_info.sandbox_id

    # Check if sandbox is shared with other conversations
    sandbox_is_shared = False
    if sandbox_id:
        conversation_count = (
            await app_conversation_info_service.count_conversations_by_sandbox_id(
                sandbox_id
            )
        )
        sandbox_is_shared = conversation_count > 1

    # Delete the conversation (skip agent server DELETE if sandbox is shared)
    deleted = await app_conversation_service.delete_app_conversation(
        conversation_uuid,
        skip_agent_server_delete=sandbox_is_shared,
    )
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Failed to delete conversation')

    # Analytics: conversation deleted (V1)
    try:
        analytics = get_analytics_service()
        if analytics and app_conversation_info.created_by_user_id:
            ctx = await resolve_analytics_context(
                app_conversation_info.created_by_user_id
            )
            analytics.track_conversation_deleted(
                ctx=ctx,
                conversation_id=conversation_id,
            )
    except Exception:
        logger.exception('analytics:conversation_deleted:failed', stack_info=True)

    # Commit the deletion
    await db_session.commit()

    # Keep connections open for background task
    set_db_session_keep_open(request.state, True)
    set_httpx_client_keep_open(request.state, True)

    # Delete the sandbox in the background if no other conversations reference it
    if sandbox_id:
        # Path pinned at creation; the finalizer archives exactly this directory.
        workspace_path = app_conversation_info.tags.get(ARCHIVE_WORKSPACE_PATH_TAG_KEY)
        asyncio.create_task(
            _finalize_sandbox_delete(
                sandbox_service,
                app_conversation_info_service,
                sandbox_id,
                db_session,
                httpx_client,
                conversation_id=conversation_uuid,
                workspace_path=workspace_path,
            )
        )

    return Success()


@router.post('/stream-start')
async def stream_app_conversation_start(
    request: AppConversationStartRequest,
    user_context: UserContext = user_context_dependency,
    secrets_store: SecretsStore = Depends(get_secrets_store),
) -> list[AppConversationStartTask]:
    """Start an app conversation start task and stream updates from it.
    Leaves the connection open until either the conversation starts or there was an error
    """
    await _validate_acp_start(request, user_context, secrets_store)
    response = StreamingResponse(
        _stream_app_conversation_start(request, user_context),
        media_type='application/json',
    )
    return response


@router.get('/start-tasks/search')
async def search_app_conversation_start_tasks(
    conversation_id__eq: Annotated[
        UUID | None,
        Query(title='Filter by conversation ID equal to this value'),
    ] = None,
    created_at__gte: Annotated[
        datetime | None,
        Query(title='Filter by created_at greater than or equal to this datetime'),
    ] = None,
    sort_order: Annotated[
        AppConversationStartTaskSortOrder,
        Query(title='Sort order for the results'),
    ] = AppConversationStartTaskSortOrder.CREATED_AT_DESC,
    page_id: Annotated[
        str | None,
        Query(title='Optional next_page_id from the previously returned page'),
    ] = None,
    limit: Annotated[
        int,
        Query(
            title='The max number of results in the page',
            gt=0,
            le=100,
        ),
    ] = 100,
    app_conversation_start_task_service: AppConversationStartTaskService = (
        app_conversation_start_task_service_dependency
    ),
) -> AppConversationStartTaskPage:
    """Search / List conversation start tasks."""
    return (
        await app_conversation_start_task_service.search_app_conversation_start_tasks(
            conversation_id__eq=conversation_id__eq,
            created_at__gte=created_at__gte,
            sort_order=sort_order,
            page_id=page_id,
            limit=limit,
        )
    )


@router.get('/start-tasks/count')
async def count_app_conversation_start_tasks(
    conversation_id__eq: Annotated[
        UUID | None,
        Query(title='Filter by conversation ID equal to this value'),
    ] = None,
    created_at__gte: Annotated[
        datetime | None,
        Query(title='Filter by created_at greater than or equal to this datetime'),
    ] = None,
    app_conversation_start_task_service: AppConversationStartTaskService = (
        app_conversation_start_task_service_dependency
    ),
) -> int:
    """Count conversation start tasks matching the given filters."""
    return await app_conversation_start_task_service.count_app_conversation_start_tasks(
        conversation_id__eq=conversation_id__eq,
        created_at__gte=created_at__gte,
    )


@router.get('/start-tasks')
async def batch_get_app_conversation_start_tasks(
    ids: Annotated[list[UUID], Query()],
    app_conversation_start_task_service: AppConversationStartTaskService = (
        app_conversation_start_task_service_dependency
    ),
) -> list[AppConversationStartTask | None]:
    """Get a batch of start app conversation tasks given their ids. Return None for any missing."""
    if len(ids) > 100:
        raise HTTPException(
            status_code=400,
            detail=f'Cannot request more than 100 start tasks at once, got {len(ids)}',
        )
    start_tasks = await app_conversation_start_task_service.batch_get_app_conversation_start_tasks(
        ids
    )
    return start_tasks


@router.get('/{conversation_id}/file')
async def read_conversation_file(
    conversation_id: UUID,
    file_path: Annotated[
        str,
        Query(
            title='Path to the file to read within the sandbox workspace; '
            'an empty value reads the conversation plan artifact'
        ),
    ] = '',
    repository: RepositoryQuery = None,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
) -> str:
    """Read a file from a specific conversation's sandbox workspace.

    Returns the content of the file at the specified path if it exists,
    otherwise returns an empty string. A path outside the conversation
    workspace is a 404 rather than an empty string.

    Args:
        conversation_id: The UUID of the conversation
        file_path: Path to the file to read within the sandbox workspace; an
            empty value defaults to the resolved plan artifact (see
            ``get_conversation_plan``)
        repository: Folder name of the repository the path is relative to;
            the primary repository by default. Ignored when ``file_path`` is
            empty, since the planner is only ever given the default root's
            plan path.

    Returns:
        The content of the file, or an empty string if the file doesn't exist.
    """
    # Get the conversation info
    conversation = await app_conversation_service.get_app_conversation(conversation_id)
    if not conversation:
        return ''

    # Get the sandbox info
    sandbox = await sandbox_service.get_sandbox(conversation.sandbox_id)
    if not sandbox or sandbox.status != SandboxStatus.RUNNING:
        return ''

    # Get the sandbox spec to find the working directory
    sandbox_spec = await sandbox_spec_service.resolve_existing_sandbox_spec(
        sandbox.sandbox_spec_id, sandbox.id
    )

    # Get the agent server URL
    if not sandbox.exposed_urls:
        return ''

    agent_server_url = None
    for exposed_url in sandbox.exposed_urls:
        if exposed_url.name == AGENT_SERVER:
            agent_server_url = exposed_url.url
            break

    if not agent_server_url:
        return ''

    agent_server_url = sandbox_url_for_app_server(agent_server_url)

    # Create remote workspace anchored on the conversation's authoritative
    # working directory (the launch-pinned ``archiveworkspacepath`` tag), not
    # the sandbox spec's bare base — the two differ under grouping.
    ctx = AgentServerContext(
        conversation=conversation,
        sandbox=sandbox,
        sandbox_spec=sandbox_spec,
        agent_server_url=agent_server_url,
        session_api_key=sandbox.session_api_key,
    )
    remote_workspace = AsyncRemoteWorkspace(
        host=agent_server_url,
        api_key=sandbox.session_api_key,
        working_dir=_conversation_working_dir(ctx),
    )

    # The runtime's file_download requires an absolute path that already points
    # at the file. The frontend may have rooted ``file_path`` at its own
    # working-dir convention (e.g. ``/workspace/project/enterprise/...``)
    # rather than the runtime's actual clone location
    # (``{working_dir}/{repo_name}/...``); remap it onto the resolved project
    # dir so the download resolves the right file instead of 404-ing into "".
    # With no ``file_path`` the plan artifact is the default read, resolved
    # the same way the planner wrote it (provider-aware config dir). The
    # planner is only ever given the *default* root's plan path (see
    # ``get_conversation_plan``), so the default read ignores ``repository``
    # too — otherwise it would resolve a path the planner never wrote.
    if not file_path:
        file_path = compute_plan_path(
            _select_root(ctx, None).path, conversation.git_provider
        )
        resolved_path = _resolve_file_path(file_path, ctx, None)
    else:
        resolved_path = _resolve_file_path(file_path, ctx, repository)

    # Read the file at the specified path
    temp_file_path = None
    try:
        # Create a temporary file path to download the remote file
        with tempfile.NamedTemporaryFile(mode='w+b', delete=False) as temp_file:
            temp_file_path = temp_file.name

        # Download the file from remote system
        result = await remote_workspace.file_download(
            source_path=resolved_path,
            destination_path=temp_file_path,
        )

        if result.success:
            # Read the content from the temporary file
            with open(temp_file_path, 'rb') as f:
                content = f.read()
            # Decode bytes to string
            return content.decode('utf-8')
    except Exception:
        # If there's any error reading the file, return empty string
        pass
    finally:
        # Clean up the temporary file
        if temp_file_path:
            try:
                os.unlink(temp_file_path)
            except Exception:
                # Ignore errors during cleanup
                pass

    return ''


class ConversationPlanArtifact(BaseModel):
    """The resolved plan artifact for a conversation's Preview→Build flow.

    ``path`` is the absolute PLAN.md path the planner wrote at launch —
    provider-aware (``.agents_tmp`` vs ``agents-tmp-config``) and anchored on
    the launch-resolved project root, so it is correct under every grouping
    strategy. ``content`` is the file's text, or ``""`` when no plan exists
    yet. ``exists`` is ``False`` only when the runtime reports the file as not
    found; read failures are returned as a 502 so the caller can tell "no plan
    written" apart from "plan unreadable". This is the authoritative typed
    contract the frontend and Build consume instead of reconstructing the path
    from a sandbox base + repo name.
    """

    path: str
    exists: bool
    content: str


@router.get('/{conversation_id}/plan')
async def get_conversation_plan(
    conversation_id: UUID,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> ConversationPlanArtifact:
    """Resolve and read the conversation's PLAN.md plan artifact.

    The path is computed exactly as the planner computed it at launch — the
    primary repository's folder (or the working folder when there is none)
    resolved from the launch-pinned working directory, joined with the
    provider-specific plan config directory — so Preview and Build read the
    file the planner wrote rather than a guessed location. The planner is
    only ever given one plan path (the default root's), so this endpoint
    takes no ``repository`` parameter: one would resolve
    ``{that folder}/.../PLAN.md``, a path the planner never writes. Returns
    ``exists=False`` and ``content=""`` when the runtime reports no plan file;
    any other runtime failure is a 502.
    """
    ctx = await _get_agent_server_context(
        conversation_id,
        app_conversation_service,
        sandbox_service,
        sandbox_spec_service,
    )
    if isinstance(ctx, JSONResponse):
        raise HTTPException(
            status_code=ctx.status_code,
            detail=f'Conversation {conversation_id} is not reachable',
        )
    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Sandbox is paused; resume it before reading the plan.',
        )

    project_dir = _select_root(ctx, None).path
    plan_path = compute_plan_path(project_dir, ctx.conversation.git_provider)

    headers = {'X-Session-API-Key': ctx.session_api_key} if ctx.session_api_key else {}
    try:
        upstream = await httpx_client.get(
            f'{ctx.agent_server_url}/api/file/download',
            params={'path': plan_path},
            headers=headers,
            timeout=60.0,
        )
    except httpx.RequestError as e:
        logger.exception('Failed to reach agent server reading plan: %s', e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Failed to reach agent server.',
        ) from e

    if upstream.status_code == status.HTTP_404_NOT_FOUND:
        return ConversationPlanArtifact(path=plan_path, exists=False, content='')
    if upstream.is_error:
        logger.error(
            'Agent server returned error reading plan: %s - %s',
            upstream.status_code,
            upstream.text,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f'Agent server error: {upstream.status_code}',
        )
    try:
        content = upstream.content.decode('utf-8')
    except UnicodeDecodeError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Plan file is not valid UTF-8.',
        ) from e
    return ConversationPlanArtifact(path=plan_path, exists=True, content=content)


def _mirror_upstream_status(status_code: int) -> int:
    """Return the status to send the client for an agent-server error.

    The agent-server answers 4xx for conditions the caller caused and can act
    on: a missing or untracked file, a file over the 1 MiB diff cap, a bad
    ref. Reporting those as 502 claims the gateway failed when it did not, and
    it inflates the 5xx error rate that production alerting watches, so mirror
    the upstream status instead.

    401 and 403 are deliberately excluded. They mean our own call to the
    agent-server was rejected (bad or missing session key), which is a gateway
    fault, and surfacing them would read as the end user being unauthorized.
    """
    if 400 <= status_code < 500 and status_code not in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    ):
        return status_code
    return status.HTTP_502_BAD_GATEWAY


async def _proxy_git_runtime_call(
    conversation_id: UUID,
    runtime_path: str,
    path: str | None,
    ref: str | None,
    repository: str | None,
    app_conversation_service: AppConversationService,
    sandbox_service: SandboxService,
    sandbox_spec_service: SandboxSpecService,
    httpx_client: httpx.AsyncClient,
) -> Any:
    """Resolve the conversation's runtime and proxy a GET to ``runtime_path``.

    Browsers can't reach runtime sandboxes directly (no CORS for non-localhost
    origins on most paths), so the frontend hits these endpoints on the cloud
    API host instead and we make the runtime hop server-side using the
    sandbox's session API key.

    A caller-supplied ``path`` without ``repository`` is forwarded as is. With
    ``repository``, or without a path, it is resolved against the selected
    repository's folder: the folder itself for ``/api/git/changes``, a file
    under it for ``/api/git/diff``.
    """
    ctx = await _get_agent_server_context(
        conversation_id,
        app_conversation_service,
        sandbox_service,
        sandbox_spec_service,
    )
    if isinstance(ctx, JSONResponse):
        raise HTTPException(
            status_code=ctx.status_code,
            detail=f'Conversation {conversation_id} is not reachable',
        )
    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Sandbox is paused; resume it before reading git state.',
        )

    if repository is not None or path is None:
        if runtime_path == '/api/git/changes':
            path = _resolve_workspace_dir(path, ctx, repository)
        else:
            path = _resolve_file_path(path or '', ctx, repository)

    headers = {'X-Session-API-Key': ctx.session_api_key} if ctx.session_api_key else {}
    params: dict[str, str] = {'path': path}
    if ref is not None:
        params['ref'] = ref

    try:
        upstream = await httpx_client.get(
            f'{ctx.agent_server_url}{runtime_path}',
            params=params,
            headers=headers,
            timeout=30.0,
        )
        upstream.raise_for_status()
        return upstream.json()
    except httpx.HTTPStatusError as e:
        upstream_status = e.response.status_code
        logger.exception(
            'Agent server returned error during %s: %s - %s',
            runtime_path,
            upstream_status,
            e.response.text,
            stack_info=True,
        )
        raise HTTPException(
            status_code=_mirror_upstream_status(upstream_status),
            detail=f'Agent server error: {upstream_status}',
        ) from e
    except (json.JSONDecodeError, httpx.DecodingError) as e:
        logger.exception(
            'Agent server returned non-JSON during %s: %s',
            runtime_path,
            e,
            stack_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Agent server returned unexpected response.',
        ) from e
    except httpx.RequestError as e:
        logger.exception(
            'Failed to reach agent server during %s: %s',
            runtime_path,
            e,
            stack_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Failed to reach agent server.',
        ) from e


@router.get('/{conversation_id}/git/changes')
async def get_conversation_git_changes(
    conversation_id: UUID,
    path: Annotated[
        str | None,
        Query(
            description=(
                'Absolute path to the git repository root (e.g. /home/openhands/project). '
                "Defaults to the selected repository's folder."
            ),
        ),
    ] = None,
    ref: Annotated[
        str | None, Query(description='Optional git ref to diff against')
    ] = None,
    repository: RepositoryQuery = None,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> Any:
    """Proxy ``GET /api/git/changes`` on the conversation's runtime."""
    return await _proxy_git_runtime_call(
        conversation_id,
        '/api/git/changes',
        path,
        ref,
        repository,
        app_conversation_service,
        sandbox_service,
        sandbox_spec_service,
        httpx_client,
    )


@router.get('/{conversation_id}/git/diff')
async def get_conversation_git_diff(
    conversation_id: UUID,
    path: Annotated[
        str,
        Query(
            description=(
                'The file path to diff; relative to the selected repository '
                'when ``repository`` is given'
            ),
        ),
    ],
    ref: Annotated[
        str | None, Query(description='Optional git ref to diff against')
    ] = None,
    repository: RepositoryQuery = None,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> Any:
    """Proxy ``GET /api/git/diff`` on the conversation's runtime."""
    return await _proxy_git_runtime_call(
        conversation_id,
        '/api/git/diff',
        path,
        ref,
        repository,
        app_conversation_service,
        sandbox_service,
        sandbox_spec_service,
        httpx_client,
    )


def _resolve_workspace_file_discovery_options(
    user_settings: Settings | None,
    working_dir: str | None,
) -> WorkspaceFileDiscoveryOptions:
    """Resolve the effective discovery preferences for a listing request.

    Persistence is workspace-scoped at the user level (the frontend stores it
    under ``workspace_file_discovery`` keyed by absolute working dir); the
    org/workspace scope and concurrency are owned by the SDK contract
    (software-agent-sdk#6079). Here we only read the user-persisted preference
    for the resolved working dir and normalize it against the server ceiling,
    so a corrupt or oversized stored value can never disable the bound or the
    mandatory exclusions. An unknown/missing working dir yields the bounded
    defaults.
    """
    raw = None
    if user_settings is not None and working_dir:
        per_workspace = getattr(user_settings, 'workspace_file_discovery', None)
        if isinstance(per_workspace, dict):
            raw = per_workspace.get(working_dir)
    return normalize_options(raw)


_WORKSPACE_LIST_SCAN_TIMEOUT = 40.0
_WORKSPACE_LIST_REQUEST_TIMEOUT = 2 * _WORKSPACE_LIST_SCAN_TIMEOUT + 5.0


def _resolve_workspace_dir(
    path: str | None, ctx: AgentServerContext, repository: str | None = None
) -> str:
    """Resolve the directory to list files in.

    The caller may pass ``path`` (e.g. the value the frontend computed from its
    working-dir convention), but that convention does not always match the
    runtime's actual working directory — different deployments clone the repo
    at ``{working_dir}/{repo_name}``, ``{working_dir}/{conversation_id}``, or
    plain ``working_dir``. The authoritative root is the selected repository's
    folder, derived from the launch-pinned working directory (the
    ``archiveworkspacepath`` tag) and the conversation's repositories (the
    same resolution the skills/hooks endpoints use), so prefer it. ``path`` is
    only honored when it points at a real subdirectory the runtime exposes —
    i.e. it is the resolved root or a descendant of it — which keeps "list a
    subdirectory of the workspace" working without ever listing outside the
    selected repository.
    """
    project_dir = _select_root(ctx, repository).path
    if not path:
        return project_dir
    # Accept the caller's path only when it is the resolved root or a
    # descendant of it, so "list a subdirectory of the workspace" still works
    # without ever listing outside the selected repository. The bare
    # ``working_dir`` is deliberately NOT a candidate when a repository is
    # selected: it is a *parent* of the clone, so treating it as an anchor
    # would accept any sibling path (e.g. ``/workspace/project`` under
    # ``/workspace``) and list the wrong — often nonexistent — directory.
    # Another repository of the conversation is read through ``repository``.
    # Canonicalize first so a ``..`` segment cannot smuggle a path that is
    # textually under the root but resolves outside it (e.g.
    # ``{root}/../sibling``).
    base = project_dir.rstrip('/')
    normalized = os.path.normpath(path)
    if normalized == base or normalized.startswith(base.rstrip('/') + '/'):
        return normalized
    return project_dir


def _resolve_file_path(
    file_path: str, ctx: AgentServerContext, repository: str | None = None
) -> str:
    """Resolve a file path to an absolute path inside the selected repository.

    The runtime's ``/api/file/download`` requires an **absolute** path and does
    not join it with the workspace's ``working_dir``, so the path we hand it
    must already point at the right place. The frontend builds its request path
    as ``{workspaceRoot}/{relativePath}``, where ``relativePath`` is correct
    (it comes from the ``/files`` tree, which is relative to the real project
    dir) but ``workspaceRoot`` is the frontend's working-dir convention. When
    the cloud conversation response does not expose ``workspace.working_dir``
    that convention falls back to ``{DEFAULT_WORKING_DIR}[/{repoName}]`` (e.g.
    ``/workspace/project/enterprise``), which does not match the runtime's
    actual clone location (``{working_dir}/{repo_name}``, e.g.
    ``/workspace/enterprise``). The download then 404s and the endpoint
    silently returns ``""``.

    This remaps the path onto the authoritative root: the selected
    repository's folder (the primary's by default), the same resolution
    ``_resolve_workspace_dir`` and the skills/hooks endpoints use:

    * an absolute path already inside the root is used as-is;
    * an absolute path rooted at a stale frontend default is re-anchored by
      stripping the stale root prefix (longest match first, so
      ``/workspace/project/enterprise`` is preferred over ``/workspace``) and
      re-joining under the root;
    * a relative path is joined under the root (the runtime rejects
      relative paths, so this also fixes that case);
    * any other absolute path is outside the workspace and is a 404.

    The path is canonicalized first so a ``..`` segment cannot pass the
    containment checks textually and resolve outside the root.
    """
    working_dir = ctx.sandbox_spec.working_dir
    selected = _select_root(ctx, repository)
    repo_name = selected.folder
    project_dir = selected.path

    if not file_path:
        return project_dir

    project_base = project_dir.rstrip('/')
    if not file_path.startswith('/'):
        file_path = f'{project_base}/{file_path}'
    normalized = os.path.normpath(file_path)
    if normalized == project_base or normalized.startswith(project_base + '/'):
        return normalized

    # The path is absolute but not under the project dir. It is likely rooted
    # at one of the frontend's stale defaults; strip the longest matching
    # stale root and re-anchor under the project dir. Ordered longest-first so
    # a more specific root (``/workspace/project/enterprise``) wins over its
    # parent (``/workspace/project``), and the bare ``working_dir`` (which is
    # a parent of the clone) is only a last resort.
    stale_roots: list[str] = []
    for base in (working_dir, LEGACY_WORKING_DIR_ROOT):
        if repo_name:
            stale_roots.append(f'{base}/project/{repo_name}')
            stale_roots.append(f'{base}/{repo_name}')
        stale_roots.append(f'{base}/project')
    stale_roots.append(working_dir)
    for root in sorted({r.rstrip('/') for r in stale_roots}, key=len, reverse=True):
        if normalized == root or normalized.startswith(root + '/'):
            remainder = normalized[len(root) :].lstrip('/')
            return f'{project_dir}/{remainder}' if remainder else project_dir

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail='Path is outside the conversation workspace.',
    )


# Typed (``typed=true``) HTTP status per discovery outcome.
_DISCOVERY_HTTP_STATUS = {
    FileDiscoveryStatus.MISSING: status.HTTP_404_NOT_FOUND,
    FileDiscoveryStatus.FORBIDDEN: status.HTTP_403_FORBIDDEN,
    FileDiscoveryStatus.COMMAND_ERROR: status.HTTP_502_BAD_GATEWAY,
    FileDiscoveryStatus.TIMEOUT: status.HTTP_504_GATEWAY_TIMEOUT,
    FileDiscoveryStatus.INVALID_RESPONSE: status.HTTP_502_BAD_GATEWAY,
    FileDiscoveryStatus.TRANSPORT_ERROR: status.HTTP_502_BAD_GATEWAY,
}


class _WorkspaceListingError(HTTPException):
    """Upstream listing failure.

    Un-typed callers get the plain ``HTTPException`` (always 502); typed callers
    read ``discovery_status`` for the truthful status.
    """

    def __init__(
        self, discovery_status: FileDiscoveryStatus, detail: str, status_code: int
    ) -> None:
        super().__init__(status_code=status_code, detail=detail)
        self.discovery_status = discovery_status


class _WorkspaceListing:
    task: asyncio.Task[Any]
    started: bool = False


_workspace_listings: dict[
    tuple[UUID, str, str, str, str, SecretStr | None], _WorkspaceListing
] = {}


async def _run_workspace_listing(
    cwd: str, command: str, ctx: AgentServerContext
) -> Any:
    headers = {'X-Session-API-Key': ctx.session_api_key} if ctx.session_api_key else {}
    try:
        async with (
            asyncio.timeout(_WORKSPACE_LIST_SCAN_TIMEOUT),
            get_httpx_client(InjectorState()) as httpx_client,
        ):
            upstream = await httpx_client.post(
                f'{ctx.agent_server_url}/api/bash/execute_bash_command',
                json={
                    'command': command,
                    'cwd': cwd,
                    'timeout': 30,
                },
                headers=headers,
                timeout=_WORKSPACE_LIST_SCAN_TIMEOUT,
            )
        upstream.raise_for_status()
        return upstream.json()
    except httpx.HTTPStatusError as e:
        logger.exception(
            'Agent server returned error listing files: %s - %s',
            e.response.status_code,
            e.response.text,
            stack_info=True,
        )
        raise _WorkspaceListingError(
            FileDiscoveryStatus.INVALID_RESPONSE,
            f'Agent server error: {e.response.status_code}',
            status.HTTP_502_BAD_GATEWAY,
        ) from e
    except (json.JSONDecodeError, httpx.DecodingError) as e:
        logger.exception(
            'Agent server returned non-JSON listing files: %s', e, stack_info=True
        )
        raise _WorkspaceListingError(
            FileDiscoveryStatus.INVALID_RESPONSE,
            'Agent server returned unexpected response.',
            status.HTTP_502_BAD_GATEWAY,
        ) from e
    except (TimeoutError, httpx.ReadTimeout) as e:
        logger.exception('Agent server timed out listing files: %s', e, stack_info=True)
        raise _WorkspaceListingError(
            FileDiscoveryStatus.TIMEOUT,
            'Failed to reach agent server.',
            status.HTTP_502_BAD_GATEWAY,
        ) from e
    except httpx.RequestError as e:
        logger.exception(
            'Failed to reach agent server listing files: %s', e, stack_info=True
        )
        raise _WorkspaceListingError(
            FileDiscoveryStatus.TRANSPORT_ERROR,
            'Failed to reach agent server.',
            status.HTTP_502_BAD_GATEWAY,
        ) from e


def _shared_workspace_listing(
    conversation_id: UUID,
    cwd: str,
    command: str,
    ctx: AgentServerContext,
) -> asyncio.Task[Any]:
    key = (
        conversation_id,
        cwd,
        command,
        ctx.sandbox.id,
        ctx.agent_server_url,
        SecretStr(ctx.session_api_key) if ctx.session_api_key else None,
    )
    latest = _workspace_listings.get(key)
    if latest is not None and not latest.started:
        return latest.task

    running = latest.task if latest is not None else None
    listing = _WorkspaceListing()

    async def _run() -> Any:
        if running is not None:
            await asyncio.wait([running])
        listing.started = True
        return await _run_workspace_listing(cwd, command, ctx)

    def _forget(done: asyncio.Task[Any]) -> None:
        if _workspace_listings.get(key) is listing:
            del _workspace_listings[key]
        # Observe failures even if all waiters have disconnected.
        if not done.cancelled():
            done.exception()

    listing.task = asyncio.create_task(_run())
    _workspace_listings[key] = listing
    listing.task.add_done_callback(_forget)
    return listing.task


@router.get('/{conversation_id}/files')
async def list_conversation_files(
    conversation_id: UUID,
    path: Annotated[
        str | None,
        Query(
            description=(
                'Optional absolute path to the workspace directory to list. '
                'When omitted, or when it does not match the selected '
                "repository's folder, that folder is listed."
            ),
        ),
    ] = None,
    repository: RepositoryQuery = None,
    excluded_patterns: Annotated[
        list[str] | None,
        Query(
            description=(
                'Optional extra directory/path patterns to prune in addition '
                'to the mandatory security/bookkeeping exclusions. Bare names '
                'prune by ``-name``; patterns containing ``/`` prune by '
                '``-path``. Sanitized and shell-quoted server-side.'
            ),
        ),
    ] = None,
    max_files: Annotated[
        int | None,
        Query(
            description=(
                'Optional cap on the number of files returned. Clamped to the '
                'server ceiling; 0 or unset means the ceiling. The listing '
                'overfetches by one so truncation is detectable.'
            ),
        ),
    ] = None,
    include_symlinks: Annotated[
        bool | None,
        Query(
            description=(
                'When true, include symlinks resolving to regular files. '
                'Defaults to false.'
            ),
        ),
    ] = None,
    typed: Annotated[
        bool,
        Query(
            description=(
                'When true, return the typed ``WorkspaceFileListing`` payload '
                '(``{status, files, is_truncated, max_files, excluded_dirs, '
                'message}``) with discriminated HTTP status codes (404/403/502/'
                '504). When false (default), return the legacy bare '
                '``string[]`` of relative paths (``[]`` on a non-zero exit, an '
                'HTTP error on upstream failure) so the un-migrated Canvas '
                'Files tab keeps rendering. The bounded ``find`` execution, '
                'mandatory exclusions and injection sanitization apply '
                'identically to both shapes.'
            ),
        ),
    ] = False,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    user_settings: Settings | None = Depends(get_user_settings),
) -> JSONResponse:
    """List every regular file under a conversation workspace directory.

    Mirrors the git-proxy endpoints: browsers can't reach runtime sandboxes
    directly (no CORS for non-localhost origins), so the frontend hits this on
    the cloud API host and we make the runtime hop server-side using the
    sandbox's session API key. Unlike ``/git/changes`` (which only reports
    modified/untracked files), this enumerates the full tree so the Files tab
    matches the local-backend experience. Paths are returned relative to the
    listed directory (e.g. ``src/index.html``).

    The response shape depends on the ``typed`` query param. By default
    (``typed=false``) the endpoint returns the legacy bare ``string[]`` of
    relative paths — the un-migrated Canvas Files tab expects this shape. When
    ``typed=true`` the endpoint returns a typed ``WorkspaceFileListing`` payload
    with a ``status`` that distinguishes a successful empty workspace from a
    missing directory, a permission denial, an invalid runtime response, a
    command/timeout failure or a transport failure (enterprise#853); an
    ``is_truncated`` flag plus the effective ``max_files`` so the UI can render
    a truncation notice; and the effective ``excluded_dirs``. Discovery options
    (extra exclusions, cap, symlinks) come from query params and, when absent,
    from the user's persisted workspace-scoped preference, all normalized
    against the server ceiling. Mandatory security/bookkeeping exclusions are
    always applied and cannot be removed by preferences.
    """
    deadline = asyncio.timeout(_WORKSPACE_LIST_REQUEST_TIMEOUT)
    options: WorkspaceFileDiscoveryOptions | None = None
    try:
        async with deadline:
            ctx = await _get_agent_server_context(
                conversation_id,
                app_conversation_service,
                sandbox_service,
                sandbox_spec_service,
            )
            if isinstance(ctx, JSONResponse):
                raise HTTPException(
                    status_code=ctx.status_code,
                    detail=f'Conversation {conversation_id} is not reachable',
                )
            if ctx is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail='Sandbox is paused; resume it before listing files.',
                )

            cwd = _resolve_workspace_dir(path, ctx, repository)

            # Persisted preference for this workspace is the base; per-request
            # query params override individual fields. Both are normalized
            # against the server ceiling and the mandatory exclusions.
            options = _resolve_workspace_file_discovery_options(user_settings, cwd)
            if excluded_patterns is not None:
                options = options.model_copy(
                    update={'excluded_patterns': list(excluded_patterns)}
                )
            if max_files is not None:
                options = options.model_copy(update={'max_files': max_files})
            if include_symlinks is not None:
                options = options.model_copy(
                    update={'include_symlinks': include_symlinks}
                )
            options = normalize_options(options)

            data = await asyncio.shield(
                _shared_workspace_listing(
                    conversation_id, cwd, build_workspace_list_command(options), ctx
                )
            )
    except _WorkspaceListingError as e:
        if not typed:
            raise
        assert options is not None
        return _listing_error(
            e.discovery_status,
            options.max_files,
            resolved_excluded_dirs(options),
            'Listing command timed out.'
            if e.discovery_status == FileDiscoveryStatus.TIMEOUT
            else e.detail,
            typed=True,
        )
    except TimeoutError as e:
        if not deadline.expired():
            raise
        if typed and options is not None:
            return _listing_error(
                FileDiscoveryStatus.TIMEOUT,
                options.max_files,
                resolved_excluded_dirs(options),
                'Listing command timed out.',
                typed=True,
            )
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail='Timed out listing workspace files.',
        ) from e

    effective_excluded = resolved_excluded_dirs(options)
    if not isinstance(data, dict):
        if not typed:
            return JSONResponse(status_code=status.HTTP_200_OK, content=[])
        return _listing_error(
            FileDiscoveryStatus.INVALID_RESPONSE,
            options.max_files,
            effective_excluded,
            'Agent server returned unexpected response.',
            typed=True,
        )

    exit_code = data.get('exit_code')
    if not isinstance(exit_code, int):
        exit_code = None
    stderr = data.get('stderr') or ''
    if not isinstance(stderr, str):
        stderr = ''
    status_value = classify_listing_status(exit_code, stderr)

    if status_value == FileDiscoveryStatus.OK:
        stdout = data.get('stdout') or ''
        if not isinstance(stdout, str):
            stdout = ''
        files, is_truncated = parse_workspace_file_list(stdout, options.max_files)
        if not files:
            status_value = FileDiscoveryStatus.EMPTY
        if not typed:
            return JSONResponse(status_code=status.HTTP_200_OK, content=files)
        unreadable = count_unreadable_subtrees(stderr)
        result = WorkspaceFileListing(
            status=status_value,
            files=files,
            is_truncated=is_truncated,
            max_files=options.max_files,
            excluded_dirs=effective_excluded,
            is_partial=unreadable > 0,
            message=(
                f'{unreadable} unreadable subdirector'
                f'{"y was" if unreadable == 1 else "ies were"} skipped '
                '(permission denied).'
                if unreadable
                else None
            ),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=result.model_dump())

    # A non-zero exit (e.g. the directory doesn't exist yet) means nothing to
    # list for un-typed callers; typed callers get the truthful status.
    return _listing_error(
        status_value,
        options.max_files,
        effective_excluded,
        'Listing command timed out.'
        if status_value == FileDiscoveryStatus.TIMEOUT
        else stderr.strip() or None,
        typed=typed,
    )


def _listing_error(
    discovery_status: FileDiscoveryStatus,
    max_files: int,
    excluded_dirs: list[str],
    message: str | None,
    *,
    typed: bool,
) -> JSONResponse:
    """Build a truthful non-OK listing response.

    ``files`` is always present (empty) so clients keyed on the field don't
    KeyError; the ``status`` carries the discriminated outcome. When ``typed``
    is false the legacy empty ``string[]`` is returned instead.
    """
    if not typed:
        return JSONResponse(status_code=status.HTTP_200_OK, content=[])
    result = WorkspaceFileListing(
        status=discovery_status,
        files=[],
        is_truncated=False,
        max_files=max_files,
        excluded_dirs=excluded_dirs,
        message=message,
    )
    return JSONResponse(
        status_code=_DISCOVERY_HTTP_STATUS.get(
            discovery_status, status.HTTP_502_BAD_GATEWAY
        ),
        content=result.model_dump(),
    )


@router.get('/{conversation_id}/skills')
async def get_conversation_skills(
    conversation_id: UUID,
    repository: RepositoryQuery = None,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
) -> JSONResponse:
    """Get all skills associated with the conversation.

    This endpoint returns all skills that are loaded for the v1 conversation.
    Skills are loaded from multiple sources:
    - Sandbox skills (exposed URLs)
    - Public skills (OpenHands/extensions repository)
    - User skills (~/.openhands/skills/)
    - Organization skills (org/.openhands repository)
    - Repository skills (repo .agents/skills/, .openhands/microagents/, and legacy .openhands/skills/)
      of every repository of the conversation, additional ones scoped to their folder
    - Registered marketplaces (auto-load plugins from instance/org/user settings)

    With ``repository``, only that repository's project skills are returned.

    Returns:
        JSONResponse: A JSON response containing the list of skills.
        Returns an empty list if the sandbox is not running.
    """
    try:
        # Get agent server context (conversation, sandbox, sandbox_spec, agent_server_url)
        ctx = await _get_agent_server_context(
            conversation_id,
            app_conversation_service,
            sandbox_service,
            sandbox_spec_service,
        )
        if isinstance(ctx, JSONResponse):
            return ctx
        if ctx is None:
            return JSONResponse(status_code=status.HTTP_200_OK, content={'skills': []})
        root = _select_root(ctx, repository) if repository is not None else None

        # Load skills from all sources
        logger.info(f'Loading skills for conversation {conversation_id}')

        # Prefer the shared loader to avoid duplication; otherwise return empty list.
        all_skills: list = []
        if isinstance(app_conversation_service, AppConversationServiceBase):
            project_dir = get_project_dir(
                _conversation_working_dir(ctx), ctx.conversation.selected_repository
            )
            # Same marketplaces conversation start hands to the agent-server, so
            # the listing includes auto-loaded marketplace plugin skills.
            user = await app_conversation_service.user_context.get_user_info()
            registered_marketplaces = await resolve_registered_marketplaces(
                app_conversation_service.user_context, user
            )
            all_skills = await app_conversation_service.load_and_merge_all_skills(
                ctx.sandbox,
                ctx.conversation.selected_repository,
                project_dir,
                ctx.agent_server_url,
                registered_marketplaces=registered_marketplaces,
                additional_repositories=ctx.conversation.additional_repositories,
            )
        if root is not None:
            all_skills = [s for s in all_skills if skill_in_folder(s, root.path)]

        logger.info(
            f'Loaded {len(all_skills)} skills for conversation {conversation_id}: '
            f'{[s.name for s in all_skills]}'
        )

        # Transform skills to response format
        skills_response = []
        for skill in all_skills:
            # Determine type based on AgentSkills format and trigger
            skill_type: Literal['repo', 'knowledge', 'agentskills']
            if skill.is_agentskills_format:
                skill_type = 'agentskills'
            elif skill.trigger is None:
                skill_type = 'repo'
            else:
                skill_type = 'knowledge'

            # Extract triggers
            triggers: list[str] = []
            if isinstance(skill.trigger, (KeywordTrigger, TaskTrigger)):
                if hasattr(skill.trigger, 'keywords'):
                    triggers = skill.trigger.keywords
                elif hasattr(skill.trigger, 'triggers'):
                    triggers = skill.trigger.triggers

            skills_response.append(
                SkillResponse(
                    name=skill.name,
                    type=skill_type,
                    content=skill.content,
                    triggers=triggers,
                )
            )

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={'skills': [s.model_dump() for s in skills_response]},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(
            f'Error getting skills for conversation {conversation_id}',
            stack_info=True,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={'error': f'Error getting skills: {str(e)}'},
        )


@router.get('/{conversation_id}/hooks')
async def get_conversation_hooks(
    conversation_id: UUID,
    repository: RepositoryQuery = None,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    sandbox_service: SandboxService = sandbox_service_dependency,
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
    httpx_client: httpx.AsyncClient = httpx_client_dependency,
) -> JSONResponse:
    """Get hooks currently configured in the workspace for this conversation.

    This endpoint loads hooks from the conversation's project directory in the
    workspace (i.e. `{project_dir}/.openhands/hooks.json`) at request time.
    ``repository`` reads another repository's `.openhands/hooks.json` instead;
    only the primary repository's hooks are loaded when a conversation starts.

    Note:
        This is intentionally a "live" view of the workspace configuration.
        If `.openhands/hooks.json` changes over time, this endpoint reflects the
        latest file content and may not match the hooks that were used when the
        conversation originally started.

    Returns:
        JSONResponse: A JSON response containing the list of hook event types.
        Returns an empty list if the sandbox is not running.
    """
    try:
        # Get agent server context (conversation, sandbox, sandbox_spec, agent_server_url)
        ctx = await _get_agent_server_context(
            conversation_id,
            app_conversation_service,
            sandbox_service,
            sandbox_spec_service,
        )
        if isinstance(ctx, JSONResponse):
            return ctx
        if ctx is None:
            return JSONResponse(status_code=status.HTTP_200_OK, content={'hooks': []})

        from openhands.app_server.app_conversation.hook_loader import (
            fetch_hooks_from_agent_server,
        )

        project_dir = _select_root(ctx, repository).path

        # Load hooks from agent-server (using the error-raising variant so
        # HTTP/connection failures are surfaced to the user, not hidden).
        logger.debug(
            f'Loading hooks for conversation {conversation_id}, '
            f'agent_server_url={ctx.agent_server_url}, '
            f'project_dir={project_dir}'
        )

        try:
            hook_config = await fetch_hooks_from_agent_server(
                agent_server_url=ctx.agent_server_url,
                session_api_key=ctx.session_api_key,
                project_dir=project_dir,
                httpx_client=httpx_client,
            )
        except httpx.HTTPStatusError as e:
            logger.warning(
                f'Agent-server returned {e.response.status_code} when loading hooks '
                f'for conversation {conversation_id}: {e.response.text}'
            )
            return JSONResponse(
                status_code=status.HTTP_502_BAD_GATEWAY,
                content={
                    'error': f'Agent-server returned status {e.response.status_code} when loading hooks'
                },
            )
        except httpx.RequestError as e:
            logger.warning(
                f'Failed to reach agent-server when loading hooks '
                f'for conversation {conversation_id}: {e}'
            )
            return JSONResponse(
                status_code=status.HTTP_502_BAD_GATEWAY,
                content={'error': 'Failed to reach agent-server when loading hooks'},
            )

        # Transform hook_config to response format
        hooks_response: list[HookEventResponse] = []

        if hook_config:
            # Define the event types to check
            event_types = [
                'pre_tool_use',
                'post_tool_use',
                'user_prompt_submit',
                'session_start',
                'session_end',
                'stop',
            ]

            for field_name in event_types:
                matchers = getattr(hook_config, field_name, [])
                if matchers:
                    matcher_responses = []
                    for matcher in matchers:
                        hook_defs = [
                            HookDefinitionResponse(
                                type=hook.type.value
                                if hasattr(hook.type, 'value')
                                else str(hook.type),
                                command=hook.command,
                                timeout=hook.timeout,
                                async_=hook.async_,
                            )
                            for hook in matcher.hooks
                        ]
                        matcher_responses.append(
                            HookMatcherResponse(
                                matcher=matcher.matcher,
                                hooks=hook_defs,
                            )
                        )
                    hooks_response.append(
                        HookEventResponse(
                            event_type=field_name,
                            matchers=matcher_responses,
                        )
                    )

        logger.debug(
            f'Loaded {len(hooks_response)} hook event types for conversation {conversation_id}'
        )

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=GetHooksResponse(hooks=hooks_response).model_dump(by_alias=True),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(
            f'Error getting hooks for conversation {conversation_id}',
            stack_info=True,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={'error': f'Error getting hooks: {str(e)}'},
        )


@router.get('/{conversation_id}/download')
async def export_conversation(
    conversation_id: UUID,
    app_conversation_service: AppConversationService = (
        app_conversation_service_dependency
    ),
    user_context: UserContext = user_context_dependency,
):
    """Download a conversation trajectory as a zip file.

    Returns a zip file containing all events and metadata for the conversation.

    Args:
        conversation_id: The UUID of the conversation to download

    Returns:
        A zip file containing the conversation trajectory
    """
    try:
        # Prepare the zip stream before sending headers so lock and validation
        # errors can still be returned as HTTP status codes.
        zip_stream = await app_conversation_service.open_conversation_export(
            conversation_id
        )

        # Analytics: track trajectory download
        try:
            analytics = get_analytics_service()
            user_id = await user_context.get_user_id()
            if analytics and user_id:
                from openhands.analytics.analytics_context import AnalyticsContext

                user_info = await user_context.get_user_info()
                ctx = AnalyticsContext(
                    user_id=user_id,
                    consented=user_info.user_consents_to_analytics
                    if user_info and user_info.user_consents_to_analytics is not None
                    else False,
                    org_id=None,
                    user=None,
                )
                analytics.track_trajectory_downloaded(
                    ctx=ctx,
                    conversation_id=str(conversation_id),
                )
        except Exception:
            logger.exception('analytics:trajectory_downloaded:failed', stack_info=True)

        return StreamingResponse(
            zip_stream,
            media_type='application/zip',
            headers={
                'Content-Disposition': f'attachment; filename="conversation_{conversation_id}.zip"'
            },
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ConversationExportAlreadyRunning as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ConversationExportLockUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except ConversationExportTooLarge as e:
        raise HTTPException(status_code=413, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Failed to download trajectory: {str(e)}'
        ) from e


async def _consume_remaining(
    async_iter,
    db_session: AsyncSession,
    httpx_client: httpx.AsyncClient,
):
    """Consume the remaining items from an async iterator"""
    try:
        async for _ in async_iter:
            pass
    finally:
        await db_session.close()
        await httpx_client.aclose()


async def _stream_app_conversation_start(
    request: AppConversationStartRequest,
    user_context: UserContext,
) -> AsyncGenerator[str, None]:
    """Stream a json list, item by item."""
    # Because the original dependencies are closed after the method returns, we need
    # a new dependency context which will continue until the stream finishes.
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, user_context)
    try:
        async with get_app_conversation_service(state) as app_conversation_service:
            yield '[\n'
            comma = False
            async for task in app_conversation_service.start_app_conversation(request):
                chunk = task.model_dump_json()
                if comma:
                    chunk = ',\n' + chunk
                comma = True
                yield chunk
            yield ']'
    except BaseException:
        raise
