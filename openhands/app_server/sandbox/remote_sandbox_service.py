import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, ClassVar
from urllib.parse import quote, urlparse
from uuid import UUID

import anyio
import base62
import httpx
from fastapi import Request
from pydantic import Field
from sqlalchemy import Exists, and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.agent_server.models import (
    ConversationInfo,
    EventPage,
)
from openhands.agent_server.utils import utc_now
from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    AppConversationInfo,
    AppConversationStartTaskStatus,
    SandboxWorkspace,
)
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
    StoredAppConversationStartTask,
)
from openhands.app_server.errors import SandboxDeleteRetryError, SandboxError
from openhands.app_server.sandbox import workspace_archive
from openhands.app_server.sandbox.final_metrics import persist_sandbox_final_metrics
from openhands.app_server.sandbox.instance_limits import instance_sandbox_limit
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    VSCODE,
    WORKER_1,
    WORKER_2,
    ExposedUrl,
    SandboxInfo,
    SandboxPage,
    SandboxRecord,
    SandboxStartedBy,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_service import (
    ALLOW_CORS_ORIGINS_VARIABLE,
    LLM_API_KEY_REFRESH_BASE_URLS_VARIABLE,
    LLM_API_KEY_REFRESH_HEADERS_VALUE_REMOTE,
    LLM_API_KEY_REFRESH_HEADERS_VARIABLE,
    LLM_API_KEY_REFRESH_URL_VARIABLE,
    WEBHOOK_CALLBACK_VARIABLE,
    SandboxResumeOutcome,
    SandboxService,
    SandboxServiceInjector,
)
from openhands.app_server.sandbox.sandbox_spec_models import (
    DEFAULT_FS_GROUP,
    DEFAULT_RUN_AS_GROUP,
    DEFAULT_RUN_AS_USER,
    AgentProfileSandboxSpec,
    RemoteSandboxSpecInfo,
    SandboxSpecInfo,
    spec_egress_group,
)
from openhands.app_server.sandbox.sandbox_spec_service import (
    SandboxSpecService,
    agent_profile_spec_lookup,
    resolve_sandbox_spec,
)
from openhands.app_server.sandbox.sandbox_store import (
    CALLBACK_KEY_HEADER,
    REMOTE_BACKEND,
    SandboxGitLabAccess,
    StoredSandbox,
    generate_callback_key,
    get_credential_org_id,
    get_stored_sandbox,
    get_stored_sandbox_by_callback_key,
    get_stored_sandbox_by_session_api_key,
    hash_callback_key,
    sandbox_started_by,
    search_stored_sandboxes,
    secure_select,
)
from openhands.app_server.sandbox.sandbox_store import (
    hash_session_api_key as _hash_session_api_key,
)
from openhands.app_server.sandbox.unload import unload_sandbox_conversations
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.settings.settings_models import (
    SandboxGroupingStrategy,
    grouped_workspace_dir,
)
from openhands.app_server.trajectory_archive import trajectory_upload_env
from openhands.app_server.user.specifiy_user_context import ADMIN, USER_CONTEXT_ATTR
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.utils import customer_gateway_hooks
from openhands.app_server.utils.docker_utils import (
    replace_localhost_hostname_for_docker,
)
from openhands.app_server.utils.public_extension_policy import apply_public_skill_policy
from openhands.sdk.utils.paging import page_iterator

_logger = logging.getLogger(__name__)
_SANDBOX_ASSIGNMENT_LOCK_NAMESPACE = 0x4F485743
polling_task: asyncio.Task | None = None
STATUS_MAPPING = {
    'running': SandboxStatus.RUNNING,
    'paused': SandboxStatus.PAUSED,
    'stopped': SandboxStatus.MISSING,
    'starting': SandboxStatus.STARTING,
    'error': SandboxStatus.ERROR,
}
# Resume dispatch: an active runtime makes resume an idempotent no-op, and the
# runtime API's /resume endpoint only accepts these two states.
_ACTIVE_SANDBOX_STATUSES = frozenset({SandboxStatus.STARTING, SandboxStatus.RUNNING})
_RESUMABLE_SANDBOX_STATUSES = frozenset({SandboxStatus.PAUSED, SandboxStatus.ERROR})
AGENT_SERVER_PORT = 60000
VSCODE_PORT = 60001
WORKER_1_PORT = 12000
WORKER_2_PORT = 12001


class SandboxRuntimeLookupError(Exception):
    """A live runtime-API lookup failed (timeout, connection error, 5xx, ...).

    Raised only by ``RemoteSandboxService.get_sandbox_or_raise`` -- distinct from
    the sandbox genuinely being gone -- so a caller that must fail closed on a
    confirmed-inactive sandbox can still tell that case apart from "status
    unknown right now" and respond accordingly (e.g. a retryable error).
    """


class WorkspaceCopyPending(SandboxError):
    CODE = 'workspace_copy_pending'
    RETRY_SECONDS = 4

    def __init__(self, message: str | None = None):
        super().__init__(
            status_code=409,
            detail={
                'code': self.CODE,
                'message': message
                or 'Workspace copy is starting. Retry resume shortly.',
            },
            headers={'Retry-After': str(self.RETRY_SECONDS)},
        )


def _to_sandbox_record(stored_sandbox: StoredSandbox) -> SandboxRecord:
    return SandboxRecord(
        id=stored_sandbox.id,
        created_by_user_id=stored_sandbox.created_by_user_id,
        credential_org_id=stored_sandbox.credential_org_id,
        has_callback_key=stored_sandbox.callback_key_hash is not None,
        sandbox_permission_level=stored_sandbox.sandbox_permission_level,
        session_api_key_hash=stored_sandbox.session_api_key_hash,
    )


def _runtime_api_error_detail(response: httpx.Response) -> str | dict[str, Any] | None:
    """Read the runtime's structured copy conflict or legacy detail."""
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    for key in ('error', 'detail'):
        value = data.get(key)
        if isinstance(value, dict) and value.get('code') == WorkspaceCopyPending.CODE:
            return value
    detail = data.get('detail')
    return detail if isinstance(detail, str) else None


def _runtime_api_error_message(response: httpx.Response) -> str:
    """runtime-api's own error text: its handlers answer ``{"error": ...}``."""
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        for key in ('error', 'detail'):
            if isinstance(data.get(key), str):
                return data[key]
    return response.text[:200]


def _pending_sandbox_starts(sandbox_id: str, owner_id: str | None) -> Exists:
    task = StoredAppConversationStartTask
    return exists().where(
        task.created_by_user_id == owner_id,
        or_(
            task.sandbox_id == sandbox_id,
            and_(
                task.sandbox_id.is_(None),
                task.request['sandbox_id'].as_string() == sandbox_id,
            ),
        ),
        task.deleted_at.is_(None),
        or_(
            task.status.is_(None),
            task.status.not_in(
                (
                    AppConversationStartTaskStatus.READY,
                    AppConversationStartTaskStatus.ERROR,
                )
            ),
        ),
    )


def _direct_capture_runtime_id(runtime: dict[str, Any], sandbox_id: str) -> str | None:
    if not isinstance(runtime, dict) or runtime.get('degraded') is True:
        raise ValueError('Unconfirmed runtime lookup response')
    capability = runtime.get('direct_workspace_capture', False)
    if capability is False:
        return None
    if capability is not True:
        raise ValueError('Invalid direct workspace capture capability')
    use_fuse_mount = runtime.get('use_fuse_mount')
    if use_fuse_mount is True:
        return None
    if use_fuse_mount is not False:
        raise ValueError('Unconfirmed runtime workspace storage')
    runtime_id = runtime.get('runtime_id')
    if (
        runtime.get('session_id') != sandbox_id
        or not isinstance(runtime_id, str)
        or not runtime_id
    ):
        raise ValueError('Unconfirmed runtime binding')
    return runtime_id


@dataclass
class RemoteSandboxService(SandboxService):
    """Sandbox service that uses HTTP to communicate with a remote runtime API.

    This service adapts the legacy RemoteRuntime HTTP protocol to work with
    the new Sandbox interface.

    The runtime API does not return some fields the app needs, and does not
    list stopped runtimes, so each sandbox also has a row in the shared
    sandbox table (see ``sandbox_store``). The runtime API is the source of
    truth for what is running now.
    """

    egress_group_support: ClassVar[bool | None] = True

    sandbox_spec_service: SandboxSpecService
    api_url: str
    api_key: str
    web_url: str | None
    resource_factor: int
    runtime_class: str | None
    start_sandbox_timeout: int
    max_num_sandboxes: int
    user_context: UserContext
    httpx_client: httpx.AsyncClient
    db_session: AsyncSession
    # Sandboxes started by this instance whose quota reservation is not yet
    # confirmed by the sandbox reaching RUNNING: sandbox_id -> user_id.
    # wait_for_sandbox_running settles each entry (keep on success, refund
    # on failure); entries for starts nobody waits on simply linger.
    _pending_quota: dict[str, str] = field(default_factory=dict)

    async def _send_runtime_api_request(
        self, method: str, path: str, **kwargs: Any
    ) -> httpx.Response:
        """Send a request to the remote runtime API."""
        url = self.api_url + path
        # A stalled runtime-api request (e.g. dead pooled DB connection on its
        # side) times out once, while a retry on a fresh connection succeeds —
        # so retry idempotent reads once instead of failing conversation start.
        attempts = 2 if method in ('GET', 'HEAD') else 1
        last_exc: httpx.TimeoutException | None = None
        for attempt in range(attempts):
            try:
                return await self.httpx_client.request(
                    method, url, headers={'X-API-Key': self.api_key}, **kwargs
                )
            except httpx.TimeoutException as e:
                last_exc = e
                if attempt + 1 < attempts:
                    _logger.warning(f'Timeout for URL {url}; retrying')
                    continue
                _logger.exception(
                    f'No response received within timeout for URL: {url}',
                    stack_info=True,
                )
                raise
            except httpx.HTTPError:
                _logger.exception(f'HTTP error for URL {url}', stack_info=True)
                raise
        raise last_exc  # type: ignore[misc]  # unreachable; keeps mypy happy

    def _to_sandbox_info(
        self, stored: StoredSandbox, runtime: dict[str, Any] | None = None
    ):
        status = self._get_sandbox_status_from_runtime(runtime)

        # Get session_api_key and exposed urls
        if runtime:
            session_api_key = runtime['session_api_key']
            self._sync_session_api_key_hash(stored, runtime, status)
            if status == SandboxStatus.RUNNING:
                exposed_urls = []
                url = runtime.get('url', None)
                if url:
                    runtime_id = runtime['runtime_id']
                    exposed_urls.append(
                        ExposedUrl(name=AGENT_SERVER, url=url, port=AGENT_SERVER_PORT)
                    )
                    folder = quote(runtime['working_dir'], safe='')
                    vscode_url = (
                        _build_service_url(url, 'vscode', runtime_id)
                        + f'?tkn={session_api_key}&folder={folder}'
                    )
                    exposed_urls.append(
                        ExposedUrl(name=VSCODE, url=vscode_url, port=VSCODE_PORT)
                    )
                    exposed_urls.append(
                        ExposedUrl(
                            name=WORKER_1,
                            url=_build_service_url(url, 'work-1', runtime_id),
                            port=WORKER_1_PORT,
                        )
                    )
                    exposed_urls.append(
                        ExposedUrl(
                            name=WORKER_2,
                            url=_build_service_url(url, 'work-2', runtime_id),
                            port=WORKER_2_PORT,
                        )
                    )
            else:
                exposed_urls = None
        else:
            session_api_key = None
            exposed_urls = None

        sandbox_spec_id = stored.sandbox_spec_id
        return SandboxInfo(
            id=stored.id,
            created_by_user_id=stored.created_by_user_id,
            credential_org_id=stored.credential_org_id,
            started_by=sandbox_started_by(stored),
            agent_profile_id=stored.agent_profile_id,
            sandbox_permission_level=stored.sandbox_permission_level,
            sandbox_spec_id=sandbox_spec_id,
            sandbox_image=stored.sandbox_image,
            status=status,
            session_api_key=session_api_key,
            exposed_urls=exposed_urls,
            created_at=stored.created_at,
            status_detail=runtime.get('status_detail') if runtime else None,
            last_termination=runtime.get('last_termination') if runtime else None,
            from_warm_pool=runtime.get('from_warm_pool') if runtime else None,
            egress_group=(runtime.get('egress_group') or None) if runtime else None,
        )

    def _sync_session_api_key_hash(
        self, stored: StoredSandbox, runtime: dict[str, Any], status: SandboxStatus
    ) -> None:
        """Keep the stored key hash in step with the key the running runtime uses.

        The runtime API rotates the session key on resume and returns it only
        in the /resume response. When that response is lost (transport error,
        timeout) or fails late (5xx) after the runtime API has already resumed,
        the hash would stay on the old key and every webhook post from the new
        pod would get 401 until a later resume succeeds (enterprise#1030). The
        runtime record carries the current key, so a read of a RUNNING runtime
        refreshes the hash. RUNNING only: a paused runtime's record still
        carries the key ``pause_sandbox`` deliberately invalidated, and while
        STARTING the record may not carry the rotated key yet.
        """
        if status != SandboxStatus.RUNNING:
            return
        session_api_key = runtime.get('session_api_key')
        if not session_api_key:
            return
        session_api_key_hash = _hash_session_api_key(session_api_key)
        if stored.session_api_key_hash != session_api_key_hash:
            stored.session_api_key_hash = session_api_key_hash
            _logger.info(
                f'Refreshed session_api_key_hash for sandbox {stored.id} from its '
                'running runtime'
            )

    def _get_sandbox_status_from_runtime(
        self, runtime: dict[str, Any] | None
    ) -> SandboxStatus:
        """Derive a SandboxStatus from the runtime info.

        The status field is now the source of truth for sandbox status. It accounts
        for both pod readiness and ingress availability, making it more reliable than
        pod_status which only reflected pod state.
        """
        if not runtime:
            return SandboxStatus.MISSING

        runtime_status = runtime.get('status')
        if runtime_status:
            status = STATUS_MAPPING.get(runtime_status.lower(), None)
            if status is not None:
                return status

        return SandboxStatus.MISSING

    async def _get_stored_sandbox(self, sandbox_id: str) -> StoredSandbox | None:
        return await get_stored_sandbox(
            self.db_session, self.user_context, REMOTE_BACKEND, sandbox_id
        )

    async def _get_runtime(self, sandbox_id: str) -> dict[str, Any]:
        response = await self._send_runtime_api_request(
            'GET',
            f'/sessions/{sandbox_id}',
        )
        response.raise_for_status()
        runtime_data = response.json()
        return runtime_data

    async def get_runtime_capabilities(self) -> dict[str, Any] | None:
        """The Runtime API's declared capabilities (OHE-4328), or None when it
        declares none (404, as every release predating the endpoint answers).
        """
        response = await self._send_runtime_api_request('GET', '/capabilities')
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def get_pod_identity(self, sandbox_id: str) -> dict[str, Any] | None:
        """The Runtime API's live pod-identity answer for a sandbox (OHE-4328).

        None when the session has no pod (404). The caller validates the
        answer (``server.gitlab_relay.runtime_identity.parse_pod_identity``).
        """
        response = await self._send_runtime_api_request(
            'GET', f'/sessions/{quote(sandbox_id, safe="")}/pod-identity'
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def _get_runtimes_batch(
        self, sandbox_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Get multiple runtimes in a single batch request.

        Args:
            sandbox_ids: List of sandbox IDs to fetch

        Returns:
            Dictionary mapping sandbox_id to runtime data
        """
        if not sandbox_ids:
            return {}

        # Build query parameters for the batch endpoint
        params = [('ids', sandbox_id) for sandbox_id in sandbox_ids]

        response = await self._send_runtime_api_request(
            'GET',
            '/sessions/batch',
            params=params,
        )
        response.raise_for_status()
        batch_data = response.json()

        # The batch endpoint should return a list of runtimes
        # Convert to a dictionary keyed by session_id for easy lookup
        runtimes_by_id = {}
        for runtime in batch_data:
            if runtime and 'session_id' in runtime:
                runtimes_by_id[runtime['session_id']] = runtime

        return runtimes_by_id

    async def _init_environment(
        self, sandbox_spec: SandboxSpecInfo, sandbox_id: str
    ) -> dict[str, str]:
        """Initialize the environment variables for the sandbox."""
        environment = sandbox_spec.initial_env.copy()

        # If a public facing url is defined, add a callback to the agent server environment.
        if self.web_url:
            environment[WEBHOOK_CALLBACK_VARIABLE] = f'{self.web_url}/api/v1/webhooks'
            environment.update(
                trajectory_upload_env(environment[WEBHOOK_CALLBACK_VARIABLE])
            )
            # We specify CORS settings only if there is a public facing url - otherwise
            # we are probably in local development and the only url in use is localhost
            environment[ALLOW_CORS_ORIGINS_VARIABLE] = self.web_url
            # Let a managed-proxy agent re-resolve its LiteLLM key on a 401 and
            # retry in place (#5189). The agent-server GETs the refresh URL and
            # authenticates with this sandbox's session key, referenced as
            # ${SESSION_API_KEY} in the header value -- remote runtimes assign that
            # key inside the sandbox (OH_SESSION_API_KEYS_0 is unset here), so the
            # value is not known when we build this environment (enterprise#632).
            environment[LLM_API_KEY_REFRESH_URL_VARIABLE] = (
                f'{self.web_url}/api/keys/llm/managed/current'
            )
            environment[LLM_API_KEY_REFRESH_HEADERS_VARIABLE] = (
                LLM_API_KEY_REFRESH_HEADERS_VALUE_REMOTE
            )
            from server.constants import LITE_LLM_API_URL

            if LITE_LLM_API_URL:
                environment[LLM_API_KEY_REFRESH_BASE_URLS_VARIABLE] = LITE_LLM_API_URL

        # Add worker port environment variables so the agent knows which ports to use
        # for web applications. These match the ports exposed via the WORKER_1 and
        # WORKER_2 URLs.
        environment[WORKER_1] = str(WORKER_1_PORT)
        environment[WORKER_2] = str(WORKER_2_PORT)

        return environment

    async def search_sandboxes(
        self,
        page_id: str | None = None,
        limit: int = 100,
    ) -> SandboxPage:
        page = await search_stored_sandboxes(
            self.db_session, self.user_context, REMOTE_BACKEND, page_id, limit
        )
        stored_sandboxes = page.items

        # Batch fetch runtime data for all sandboxes
        sandbox_ids = [stored_sandbox.id for stored_sandbox in stored_sandboxes]
        runtimes_by_id = await self._get_runtimes_batch(sandbox_ids)

        # Convert stored sandboxes to domain models with runtime data
        items = [
            self._to_sandbox_info(stored_sandbox, runtimes_by_id.get(stored_sandbox.id))
            for stored_sandbox in stored_sandboxes
        ]

        return SandboxPage(items=items, next_page_id=page.next_page_id)

    async def get_sandbox(self, sandbox_id: str) -> SandboxInfo | None:
        """Get a single sandbox by checking its corresponding runtime."""
        stored_sandbox = await self._get_stored_sandbox(sandbox_id)
        if stored_sandbox is None:
            return None

        runtime = None
        try:
            runtime = await self._get_runtime(stored_sandbox.id)
        except Exception:
            _logger.exception(
                f'Error getting runtime: {stored_sandbox.id}', stack_info=True
            )

        return self._to_sandbox_info(stored_sandbox, runtime)

    async def get_verified_egress_group(self, sandbox_id: str) -> str | None:
        """The egress group runtime-api records for the sandbox's runtime.

        runtime-api sets the group from the runtime's config when it creates
        the runtime, and reports it (``null`` when ungrouped) on every
        ``/sessions`` answer. An answer without the field comes from a
        runtime-api that does not know groups, and a failed lookup proves
        nothing: both are refused instead of read as "no group".
        """
        stored_sandbox = await self._get_stored_sandbox(sandbox_id)
        if stored_sandbox is None:
            raise SandboxError(f'Sandbox not found: {sandbox_id}')
        try:
            runtime = await self._get_runtime(stored_sandbox.id)
        except Exception as exc:
            _logger.warning(
                f'Could not verify the egress group of sandbox {sandbox_id}: '
                f'{exc.__class__.__name__}'
            )
            raise SandboxError(
                f'Could not verify the egress group of sandbox {sandbox_id!r} '
                'with the runtime API',
                status_code=409,
            ) from exc
        group = runtime.get('egress_group') if isinstance(runtime, dict) else None
        if (
            not isinstance(runtime, dict)
            or 'egress_group' not in runtime
            or not (group is None or isinstance(group, str))
        ):
            raise SandboxError(
                f'The runtime API does not report the egress group of sandbox '
                f'{sandbox_id!r}, so it cannot be verified',
                status_code=409,
            )
        return group or None

    async def get_sandbox_or_raise(self, sandbox_id: str) -> SandboxInfo | None:
        """Like ``get_sandbox``, but raises ``SandboxRuntimeLookupError`` instead of
        folding a failed runtime-API call into a ``MISSING`` status.

        ``get_sandbox`` intentionally treats "the runtime lookup itself failed" the
        same as "the runtime confirmed the sandbox is gone", which is the right
        default for UI/API consumers that just need a best-effort status. Callers
        that use the status to make a fail-closed authorization decision (e.g. the
        customer gateway relay) need to tell those two cases apart: a transient
        runtime-API error must not be reported as a definitive, non-retryable
        "inactive" sandbox. A missing stored record or a runtime HTTP 404
        confirms that the sandbox is missing. Other runtime errors are raised.
        """
        stored_sandbox = await self._get_stored_sandbox(sandbox_id)
        if stored_sandbox is None:
            return None

        try:
            try:
                runtime = await self._get_runtime(stored_sandbox.id)
            except httpx.HTTPError as exc:
                transient = isinstance(
                    exc, (httpx.NetworkError, httpx.RemoteProtocolError)
                ) or (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code in (502, 503, 504)
                )
                if not transient:
                    raise
                # The runtime client already retries HTTP timeouts. Bound the
                # extra retry for other transient errors to this status lookup.
                async with asyncio.timeout(2):
                    runtime = await self._get_runtime(stored_sandbox.id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise SandboxRuntimeLookupError(stored_sandbox.id) from exc
        except Exception as exc:
            raise SandboxRuntimeLookupError(stored_sandbox.id) from exc

        return self._to_sandbox_info(stored_sandbox, runtime)

    async def get_sandbox_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxInfo | None:
        """Get a single sandbox by session API key using the stored hash."""
        stored_sandbox = await get_stored_sandbox_by_session_api_key(
            self.db_session, self.user_context, REMOTE_BACKEND, session_api_key
        )

        if stored_sandbox is None:
            return None

        try:
            runtime = await self._get_runtime(stored_sandbox.id)
            return self._to_sandbox_info(stored_sandbox, runtime)
        except Exception:
            _logger.exception(
                f'Error getting runtime for sandbox {stored_sandbox.id}',
                stack_info=True,
            )
            return self._to_sandbox_info(stored_sandbox, None)

    async def _get_user_running_sandboxes(
        self, owner_user_id: str | None = None
    ) -> list[StoredSandbox]:
        """Return the DB records for sandboxes that are actually running right now.

        Calls the runtime /list endpoint (which returns all running sessions across
        all users) and cross-references with the quota owner's DB records. This
        is the authoritative source of truth: a sandbox only counts as running if
        the runtime says it is — stale or expired DB rows are automatically excluded.
        """
        if owner_user_id is None:
            owner_user_id = await self.user_context.get_user_id()
        if not owner_user_id:
            raise SandboxError(
                status_code=409,
                detail='Sandbox owner is required to enforce sandbox limits',
            )

        response = await self._send_runtime_api_request('GET', '/list')
        response.raise_for_status()
        running_session_ids = {
            runtime['session_id']
            for runtime in response.json().get('runtimes', [])
            if 'session_id' in runtime
        }

        query = await secure_select(self.user_context, REMOTE_BACKEND)
        # ADMIN may read every sandbox, but quota cleanup still has one owner.
        query = query.filter(
            StoredSandbox.created_by_user_id == owner_user_id,
            StoredSandbox.id.in_(running_session_ids),
        ).order_by(StoredSandbox.created_at.asc(), StoredSandbox.id.asc())
        result = await self.db_session.execute(query)
        return list(result.scalars().all())

    async def get_sandbox_record_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxRecord | None:
        """Get persisted sandbox identity by session API key — DB lookup only, no runtime call."""
        stored_sandbox = await get_stored_sandbox_by_session_api_key(
            self.db_session, self.user_context, REMOTE_BACKEND, session_api_key
        )

        if stored_sandbox is None:
            return None

        return _to_sandbox_record(stored_sandbox)

    async def get_sandbox_record(self, sandbox_id: str) -> SandboxRecord | None:
        """Get persisted sandbox identity by id — DB lookup only."""
        stored_sandbox = await self._get_stored_sandbox(sandbox_id)
        return _to_sandbox_record(stored_sandbox) if stored_sandbox else None

    async def get_sandbox_record_by_callback_key(
        self, callback_key: str
    ) -> SandboxRecord | None:
        """Get persisted sandbox identity by its webhook key — DB lookup only."""
        stored_sandbox = await get_stored_sandbox_by_callback_key(
            self.db_session, self.user_context, REMOTE_BACKEND, callback_key
        )
        return _to_sandbox_record(stored_sandbox) if stored_sandbox else None

    async def _reserve_daily_sandbox_quota(self, user_id: str | None) -> bool:
        """Reserve one slot of the user's daily sandbox quota.

        Returns True when a reservation was consumed (and must be released if
        the start fails). Raises HTTP 429 when the user is at their limit.
        No-ops outside SaaS mode, for unattributed (system/warm) sandboxes,
        and in OSS builds where the enterprise quota service is not importable.

        Scope, deliberately: only this backend meters starts. Prod SaaS runs
        the remote backend exclusively; a SaaS deployment on the Docker, E2B
        or process backends would not be metered. Resuming a paused sandbox
        is not metered either — it reuses an existing sandbox rather than
        creating one — so a caller that resumes a single sandbox repeatedly
        allocates pods outside this quota.

        Refund scope: when ``start_sandbox`` fails (HTTP error) or the
        runtime already reports ERROR, the reservation is released here.
        When the sandbox starts but never reaches RUNNING it is refunded
        only if a caller waits on it through this same service instance (the
        GUI start flow does, via ``wait_for_sandbox_running``). API and
        automation callers poll from separate requests and therefore
        separate service instances, so nobody settles their entry and the
        slot is kept; a pod stuck unscheduled still loads the scheduler.
        Persisting pending state on the sandbox row so a later status read
        could settle it is a natural follow-up.
        """
        if not user_id:
            return False
        try:
            from openhands.app_server.shared import server_config
            from server.services.daily_sandbox_quota_service import (
                DailySandboxQuotaService,
            )
            from storage.database import a_session_maker
        except ImportError:
            return False
        if server_config.app_mode.value != 'saas':
            return False
        org_id = await get_credential_org_id(self.user_context)
        async with a_session_maker() as session:
            return await DailySandboxQuotaService(session).reserve(user_id, org_id)

    async def _release_daily_sandbox_quota(self, user_id: str | None) -> None:
        """Best-effort release of a quota reservation after a failed start."""
        if not user_id:
            return
        try:
            from server.services.daily_sandbox_quota_service import (
                DailySandboxQuotaService,
            )
            from storage.database import a_session_maker

            # Shielded: callers may run in a cancelled scope (e.g. a client
            # disconnect cancels the streaming start task), and a cancelled
            # release would silently burn the user's slot.
            with anyio.CancelScope(shield=True):
                async with a_session_maker() as session:
                    await DailySandboxQuotaService(session).release(user_id)
        except Exception:
            _logger.exception('Failed to release daily sandbox quota reservation')

    async def wait_for_sandbox_running(
        self,
        sandbox_id: str,
        timeout: int = 120,
        poll_interval: int = 2,
        httpx_client: httpx.AsyncClient | None = None,
    ) -> SandboxInfo:
        """Wait for RUNNING, settling this instance's quota reservation.

        A sandbox this instance started that never reaches RUNNING (startup
        timeout, ERROR state, or a cancelled wait) refunds its reservation:
        the user must not burn quota because the cluster couldn't schedule
        them. Sandboxes started elsewhere have no pending entry and are
        never refunded here.
        """
        try:
            info = await super().wait_for_sandbox_running(
                sandbox_id,
                timeout=timeout,
                poll_interval=poll_interval,
                httpx_client=httpx_client,
            )
        except BaseException:
            pending_user_id = self._pending_quota.pop(sandbox_id, None)
            if pending_user_id is not None:
                await self._release_daily_sandbox_quota(pending_user_id)
            raise
        self._pending_quota.pop(sandbox_id, None)
        return info

    async def start_sandbox(
        self,
        sandbox_spec_id: str | None = None,
        sandbox_id: str | None = None,
        extra_env: dict[str, str] | None = None,
        started_by: SandboxStartedBy = SandboxStartedBy.SANDBOX_API,
        profile_sandbox: AgentProfileSandboxSpec | None = None,
        gitlab_access: SandboxGitLabAccess = SandboxGitLabAccess.DIRECT,
    ) -> SandboxInfo:
        """Start a new sandbox by creating a remote runtime.

        ``gitlab_access`` is written once, with the row, and never changes.
        """
        # get user id (also the quota attribution identity)
        user_id = await self.user_context.get_user_id()
        credential_org_id = await get_credential_org_id(self.user_context)
        sandbox_spec = await resolve_sandbox_spec(
            sandbox_spec_id,
            self.sandbox_spec_service,
            _logger,
            agent_profile_spec_lookup(self.user_context, profile_sandbox),
            supports_egress_groups=True,
        )
        quota_reserved = await self._reserve_daily_sandbox_quota(user_id)
        try:
            # Enforce sandbox limits by cleaning up old sandboxes
            await self.pause_old_sandboxes(
                await instance_sandbox_limit(self.max_num_sandboxes, self.db_session)
                - 1
            )
            # PRD-224: runtime-api applies the group from the named spec. Check
            # it can, before anything is stored or allocated.
            egress_group = spec_egress_group(sandbox_spec)
            if egress_group:
                await self._require_egress_group_support(sandbox_spec, egress_group)

            if sandbox_id is None:
                sandbox_id = base62.encodebytes(os.urandom(16))

            # Store the sandbox
            stored_sandbox = StoredSandbox(
                id=sandbox_id,
                backend=REMOTE_BACKEND,
                created_by_user_id=user_id,
                credential_org_id=credential_org_id,
                started_by=started_by.value,
                agent_profile_id=(
                    profile_sandbox.profile_id if profile_sandbox else None
                ),
                sandbox_permission_level=(
                    profile_sandbox.permission_level if profile_sandbox else None
                ),
                sandbox_spec_id=sandbox_spec.id,
                sandbox_image=(
                    sandbox_spec.image
                    if isinstance(sandbox_spec, RemoteSandboxSpecInfo)
                    else None
                ),
                gitlab_access=gitlab_access.value,
                created_at=utc_now(),
            )
            self.db_session.add(stored_sandbox)

            # Prepare environment variables
            environment = await self._init_environment(sandbox_spec, sandbox_id)
            environment = await customer_gateway_hooks.sandbox_environment(
                credential_org_id, environment
            )
            if extra_env:
                environment.update(extra_env)
            await apply_public_skill_policy(environment, self.db_session)

            # Prepare start request. The webhook key is held only here and in the
            # request; the database gets its hash.
            callback_key = await self._store_callback_key(stored_sandbox)
            try:
                start_request = await self.build_sandbox_start_request(
                    sandbox_spec, sandbox_id, environment, callback_key=callback_key
                )

                # Start the runtime
                response = await self._send_runtime_api_request(
                    'POST',
                    '/start',
                    json=start_request,
                )
                if egress_group and response.status_code == 400:
                    # runtime-api refuses an unusable group before allocating.
                    raise SandboxError(
                        'Runtime API refused to start a sandbox in egress group '
                        f'{egress_group!r}: {_runtime_api_error_message(response)}',
                        status_code=409,
                    )
                response.raise_for_status()
                runtime_data = response.json()
                if egress_group:
                    await self._verify_fresh_grouped_runtime(runtime_data, egress_group)
            except BaseException:
                await self._discard_unstarted_row(stored_sandbox, callback_key)
                raise

            # Store the session_api_key hash for efficient lookups
            session_api_key = runtime_data.get('session_api_key')
            if session_api_key:
                stored_sandbox.session_api_key_hash = _hash_session_api_key(
                    session_api_key
                )
            await self._settle_callback_key(
                stored_sandbox,
                callback_key,
                bool(runtime_data.get('webhooks_configured')),
            )

            # Log runtime assignment for observability
            runtime_id = runtime_data.get('runtime_id', 'unknown')
            _logger.info(f'Started sandbox {sandbox_id} with runtime_id={runtime_id}')

            info = self._to_sandbox_info(stored_sandbox, runtime_data)
            if quota_reserved and user_id:
                if info.status == SandboxStatus.ERROR:
                    # The runtime already failed: refund immediately rather
                    # than waiting for a waiter that may never come.
                    await self._release_daily_sandbox_quota(user_id)
                else:
                    # Settled by wait_for_sandbox_running: kept if the
                    # sandbox reaches RUNNING, refunded if it never does.
                    self._pending_quota[sandbox_id] = user_id
            return info

        except httpx.HTTPError as e:
            if quota_reserved:
                await self._release_daily_sandbox_quota(user_id)
            _logger.exception('Failed to start sandbox', stack_info=True)
            raise SandboxError('Failed to start sandbox') from e
        except BaseException:
            if quota_reserved:
                await self._release_daily_sandbox_quota(user_id)
            raise

    async def _require_egress_group_support(
        self, sandbox_spec: SandboxSpecInfo, egress_group: str
    ) -> None:
        """Refuse a grouped start this runtime-api cannot honor (PRD-224).

        runtime-api resolves the group from the named warm runtime config, so a
        spec without one cannot be grouped. A runtime-api that does not list
        the group, or has no egress group endpoint at all (an older version
        that would silently ignore the group), is refused here, before
        anything is stored or allocated.
        """
        if not getattr(sandbox_spec, 'warm_runtime_config_name', None):
            raise SandboxError(
                f'Sandbox spec {sandbox_spec.id!r} names egress group '
                f'{egress_group!r} but no runtime-api config to resolve it from',
                status_code=409,
            )
        try:
            response = await self._send_runtime_api_request('GET', '/api/egress-groups')
        except httpx.HTTPError as e:
            raise SandboxError(
                'Could not check egress groups with the runtime API', status_code=502
            ) from e
        if response.status_code == 404:
            raise SandboxError(
                f'Sandbox spec {sandbox_spec.id!r} names egress group '
                f'{egress_group!r}, but this runtime API does not support egress '
                'groups',
                status_code=409,
            )
        if response.status_code >= 400:
            raise SandboxError(
                'Runtime API could not list egress groups '
                f'({response.status_code}): {_runtime_api_error_message(response)}',
                status_code=502,
            )
        groups = response.json().get('groups') or []
        if egress_group not in groups:
            raise SandboxError(
                f'Egress group {egress_group!r} of sandbox spec {sandbox_spec.id!r} '
                'is not configured on the runtime API',
                status_code=409,
            )

    async def _verify_fresh_grouped_runtime(
        self,
        runtime_data: dict[str, Any],
        egress_group: str,
    ) -> None:
        """Never hand out a sandbox outside the group that was selected.

        runtime-api always starts a grouped sandbox on a fresh pod labelled
        with the group, and reports both. If it reports anything else (another
        or no group, a warm pod, an existing runtime), the runtime is stopped
        and the start fails; ``start_sandbox`` then drops the sandbox's row.
        """
        reported = runtime_data.get('egress_group') or None
        if reported == egress_group and runtime_data.get('from_warm_pool') is False:
            return
        runtime_id = runtime_data.get('runtime_id')
        _logger.error(
            f'Runtime API answered a start in egress group {egress_group!r} with '
            f'runtime {runtime_id} (egress_group={reported!r}, '
            f'from_warm_pool={runtime_data.get("from_warm_pool")!r}); stopping it'
        )
        if runtime_id:
            try:
                await self._send_runtime_api_request(
                    'POST', '/stop', json={'runtime_id': runtime_id}
                )
            except httpx.HTTPError:
                _logger.exception(f'Failed to stop runtime {runtime_id}')
        raise SandboxError(
            f'Runtime API did not start a fresh sandbox in egress group '
            f'{egress_group!r}',
            status_code=502,
        )

    async def _store_callback_key(self, stored_sandbox: StoredSandbox) -> str | None:
        """Give the sandbox a new webhook key and commit its hash; return the key.

        Returns None, storing nothing, for a sandbox that already has a key or
        when there is no public URL for the sandbox to post to.

        Call this BEFORE the runtime API call that hands the key to the sandbox.
        A fuse runtime initialises its pod inside that call, so the sandbox can
        post a webhook before the call returns; the hash must already be visible
        to the webhook request's own session. This is deliberate ordering, not a
        race. ``_settle_callback_key`` takes the hash back if the key is not used.
        """
        if not self.web_url or stored_sandbox.callback_key_hash is not None:
            return None
        callback_key = generate_callback_key()
        stored_sandbox.callback_key_hash = hash_callback_key(callback_key)
        await self.db_session.commit()
        return callback_key

    async def _settle_callback_key(
        self,
        stored_sandbox: StoredSandbox,
        callback_key: str | None,
        webhooks_configured: bool,
    ) -> None:
        """Keep the hash stored by ``_store_callback_key`` only if the key took effect.

        Otherwise clear it, so the sandbox stays on the legacy session-key path.
        Until then that sandbox may see 401 on its webhooks; the agent server
        retries them.
        """
        if callback_key is None or webhooks_configured:
            return
        stored_sandbox.callback_key_hash = None
        # Shielded: a cancelled clear would leave a hash the sandbox never uses.
        with anyio.CancelScope(shield=True):
            await self.db_session.commit()

    async def _discard_unstarted_row(
        self, stored_sandbox: StoredSandbox, callback_key: str | None
    ) -> None:
        """Drop the row of a sandbox whose start failed.

        The row was committed when the webhook key was stored, so a caller's
        rollback no longer removes it.
        """
        if callback_key is None:
            self.db_session.expunge(stored_sandbox)
            return
        with anyio.CancelScope(shield=True):
            await self.db_session.delete(stored_sandbox)
            await self.db_session.commit()

    def _webhook_specs(self, callback_key: str) -> list[dict[str, Any]]:
        return [
            {
                'base_url': f'{self.web_url}/api/v1/webhooks',
                'headers': {CALLBACK_KEY_HEADER: callback_key},
            }
        ]

    async def build_sandbox_start_request(
        self,
        sandbox_spec: SandboxSpecInfo,
        sandbox_id: str,
        environment: dict[str, str],
        callback_key: str | None = None,
    ) -> dict[str, Any]:
        """Build the JSON payload sent to runtime-api's /start endpoint.

        Honours the pod security context fields on the spec when present
        (RemoteSandboxSpecInfo from runtime-api may include them); otherwise
        falls back to the legacy hardcoded default that the image was built for.

        With a ``callback_key`` the request also carries a webhook spec whose
        ``X-Callback-Key`` header holds it. runtime-api keeps the spec only for
        a sandbox whose pod is initialised after it boots, and says so in its
        response (``webhooks_configured``).
        """
        run_as_user = getattr(sandbox_spec, 'run_as_user', DEFAULT_RUN_AS_USER)
        run_as_group = getattr(sandbox_spec, 'run_as_group', DEFAULT_RUN_AS_GROUP)
        fs_group = getattr(sandbox_spec, 'fs_group', DEFAULT_FS_GROUP)

        start_request: dict[str, Any] = {
            'image': getattr(sandbox_spec, 'image', None) or sandbox_spec.id,
            'command': sandbox_spec.command,
            'working_dir': sandbox_spec.working_dir,
            'environment': environment,
            'session_id': sandbox_id,  # Use sandbox_id as session_id
            'resource_factor': self.resource_factor,
            'run_as_user': run_as_user,
            'run_as_group': run_as_group,
            'fs_group': fs_group,
        }

        template_name = getattr(sandbox_spec, 'warm_runtime_config_name', None)
        if template_name:
            start_request['warm_runtime_config_name'] = template_name

        if callback_key and self.web_url:
            start_request['webhooks'] = self._webhook_specs(callback_key)

        # Add runtime class if specified
        if self.runtime_class == 'sysbox':
            start_request['runtime_class'] = 'sysbox-runc'

        return start_request

    async def _get_runtime_for_resume(self, sandbox_id: str) -> dict[str, Any] | None:
        """Fetch the runtime for a resume; None when the runtime API has no record.

        Any other runtime API failure is an upstream error (502), never a 404.
        """
        try:
            return await self._get_runtime(sandbox_id)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise SandboxError(
                status_code=502,
                detail=f'Runtime API lookup failed for sandbox {sandbox_id}',
            ) from e
        except httpx.HTTPError as e:
            raise SandboxError(
                status_code=502,
                detail=f'Runtime API lookup failed for sandbox {sandbox_id}',
            ) from e

    async def _resolve_resume_conflict(
        self, sandbox_id: str, response: httpx.Response
    ) -> bool:
        """Turn a runtime API 409 on /resume into the application outcome.

        The runtime API refuses /resume unless the runtime is paused or in
        error, and its 409 message reports the status it read BEFORE its
        conditional update, so the loser of two concurrent resumes is told the
        runtime "was paused". Re-check the live status once: an active runtime
        means someone else already resumed it (idempotent success), a missing
        one is a 404, and anything else is a genuine structured conflict.
        """
        upstream_detail = _runtime_api_error_detail(response)
        if isinstance(upstream_detail, dict):
            message = upstream_detail.get('message')
            raise WorkspaceCopyPending(message if isinstance(message, str) else None)
        runtime_data = await self._get_runtime_for_resume(sandbox_id)
        if runtime_data is None:
            return False
        status = self._get_sandbox_status_from_runtime(runtime_data)
        if status in _ACTIVE_SANDBOX_STATUSES:
            _logger.info(
                f'Sandbox {sandbox_id} was resumed concurrently ({status.value}); '
                'treating resume as a no-op'
            )
            return True
        if status == SandboxStatus.MISSING:
            return False
        runtime_status = str(runtime_data.get('status') or 'unknown').lower()
        _logger.warning(
            f'Sandbox {sandbox_id} cannot be resumed: runtime status is '
            f'{runtime_status} ({upstream_detail})'
        )
        raise SandboxError(
            status_code=409,
            detail={
                'code': 'runtime_not_resumable',
                'current_status': runtime_status,
                'message': upstream_detail
                or (
                    f'Sandbox {sandbox_id} cannot be resumed: runtime status is '
                    f"'{runtime_status}'"
                ),
            },
        )

    async def _resume_completed_upstream(
        self, sandbox_id: str, stored_sandbox: StoredSandbox
    ) -> bool:
        """Whether the runtime API resumed the runtime despite a failed /resume.

        The runtime API moves the runtime to STARTING before it does any
        Kubernetes work, so a /resume whose response was lost (transport error,
        timeout) or that failed late (5xx) can still have resumed the runtime.
        Re-check once: an active runtime means the resume went through and the
        caller should see success, not a 502. The stored key hash is refreshed
        once the runtime reports RUNNING (``_sync_session_api_key_hash``): here
        if it already does, otherwise by the next read of the sandbox.
        """
        try:
            runtime_data = await self._get_runtime_for_resume(sandbox_id)
        except SandboxError:
            return False
        if runtime_data is None:
            return False
        status = self._get_sandbox_status_from_runtime(runtime_data)
        if status not in _ACTIVE_SANDBOX_STATUSES:
            return False
        self._sync_session_api_key_hash(stored_sandbox, runtime_data, status)
        _logger.warning(
            f'Runtime API resume response for sandbox {sandbox_id} was lost or '
            f'failed, but the runtime is {status.value}; treating resume as '
            'successful'
        )
        return True

    async def resume_sandbox(self, sandbox_id: str) -> bool:
        """Resume a paused sandbox, or no-op when its runtime is already active.

        True unless the sandbox is missing; see ``resume_sandbox_with_outcome``.
        """
        outcome = await self.resume_sandbox_with_outcome(sandbox_id)
        return outcome != SandboxResumeOutcome.NOT_FOUND

    async def resume_sandbox_for_start(
        self, sandbox_id: str, *, deadline: float
    ) -> None:
        """Retry a workspace copy conflict within the conversation startup budget."""
        loop = asyncio.get_running_loop()
        while True:
            try:
                await self.resume_sandbox(sandbox_id)
                return
            except WorkspaceCopyPending as exc:
                # Release the database connection while the copy starts.
                await self.db_session.commit()
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise
                await asyncio.sleep(min(exc.RETRY_SECONDS, remaining))
                if loop.time() >= deadline:
                    raise

    async def resume_sandbox_with_outcome(
        self, sandbox_id: str
    ) -> SandboxResumeOutcome:
        """Resume a paused sandbox, or no-op when its runtime is already active,
        and say which happened.

        The runtime state is resolved BEFORE any side effect, so repeated
        requests for an active runtime never trigger sandbox-limit cleanup or a
        runtime API /resume call:

        - no stored record, runtime 404, or runtime ``stopped``/unknown:
          ``NOT_FOUND`` (the router answers 404: the sandbox is missing);
        - runtime ``starting``/``running``: ``ALREADY_ACTIVE`` with no side
          effects; the existing session key is neither returned nor rotated;
        - runtime ``paused``/``error``: sandbox-limit cleanup, then /resume:
          ``RESUMED``;
        - runtime API 409: re-check once (``_resolve_resume_conflict``), then
          ``ALREADY_ACTIVE`` (a concurrent resume won the transition: this
          call changed nothing), ``NOT_FOUND``, or a structured 409
          ``SandboxError``;
        - runtime API lookup/resume failure: 502 ``SandboxError``, unless a
          re-check finds the runtime already ``starting``/``running`` (this
          call's /resume response was lost): ``RESUMED``.

        The outcome is decided from the same runtime read that decides
        whether to call /resume, so a caller never needs a separate, racy
        pre-read to tell a no-op from a pod change.

        Security: When a sandbox is resumed, the runtime-api generates a new
        session_api_key and returns it. This invalidates any previously leaked
        keys and ensures that only the new key can be used to access secrets.
        """
        stored_sandbox = await self._get_stored_sandbox(sandbox_id)
        if not stored_sandbox:
            return SandboxResumeOutcome.NOT_FOUND
        await customer_gateway_hooks.assert_resume_allowed(
            stored_sandbox.credential_org_id, stored_sandbox.created_at
        )

        runtime_data = await self._get_runtime_for_resume(sandbox_id)
        if runtime_data is None:
            return SandboxResumeOutcome.NOT_FOUND

        status = self._get_sandbox_status_from_runtime(runtime_data)
        if status in _ACTIVE_SANDBOX_STATUSES:
            _logger.info(
                f'Sandbox {sandbox_id} is already {status.value}; resume is a no-op'
            )
            return SandboxResumeOutcome.ALREADY_ACTIVE
        if status not in _RESUMABLE_SANDBOX_STATUSES:
            # stopped / unknown: the runtime is gone, which is distinct from a
            # state conflict.
            return SandboxResumeOutcome.NOT_FOUND
        if (
            status == SandboxStatus.PAUSED
            and runtime_data.get('workspace_copy_pending') is True
        ):
            raise WorkspaceCopyPending()

        # Enforce sandbox limits only when a real paused-to-starting transition
        # is about to happen (this fetches the runtime API's global /list).
        if not stored_sandbox.created_by_user_id:
            raise SandboxError(
                status_code=409,
                detail='Sandbox owner is required to enforce sandbox limits',
            )
        await self.pause_old_sandboxes(
            await instance_sandbox_limit(self.max_num_sandboxes, self.db_session) - 1,
            exclude_id=sandbox_id,
            owner_user_id=stored_sandbox.created_by_user_id,
        )

        # Resume never sends a webhook spec: a sandbox started before webhook keys
        # stays on the session-key path until its runtime times out.
        try:
            response = await self._send_runtime_api_request(
                'POST',
                '/resume',
                json={'runtime_id': runtime_data['runtime_id']},
            )
        except httpx.HTTPError as e:
            if await self._resume_completed_upstream(sandbox_id, stored_sandbox):
                return SandboxResumeOutcome.RESUMED
            raise SandboxError(
                status_code=502,
                detail=f'Runtime API resume failed for sandbox {sandbox_id}',
            ) from e

        if response.status_code == 404:
            return SandboxResumeOutcome.NOT_FOUND
        if response.status_code == 409:
            if await self._resolve_resume_conflict(sandbox_id, response):
                return SandboxResumeOutcome.ALREADY_ACTIVE
            return SandboxResumeOutcome.NOT_FOUND
        if response.status_code >= 400:
            _logger.warning(
                f'Runtime API resume failed for sandbox {sandbox_id}: '
                f'HTTP {response.status_code}'
            )
            if await self._resume_completed_upstream(sandbox_id, stored_sandbox):
                return SandboxResumeOutcome.RESUMED
            raise SandboxError(
                status_code=502,
                detail=(
                    f'Runtime API resume failed for sandbox {sandbox_id} '
                    f'({response.status_code})'
                ),
            )

        # Security: Update stored session_api_key with the new key returned
        # by the runtime-api. The old key was invalidated on resume.
        response_data = response.json()
        new_session_api_key = response_data.get('session_api_key')
        if new_session_api_key:
            stored_sandbox.session_api_key_hash = _hash_session_api_key(
                new_session_api_key
            )
            _logger.info(
                f'Updated session_api_key_hash for sandbox {sandbox_id} after resume'
            )
        return SandboxResumeOutcome.RESUMED

    async def pause_sandbox(self, sandbox_id: str) -> bool:
        """Pause a running sandbox.

        Security: Clears the session_api_key_hash to invalidate any existing
        session keys, preventing leaked keys from being used while paused.
        """
        try:
            stored_sandbox = await self._get_stored_sandbox(sandbox_id)
            if not stored_sandbox:
                return False

            try:
                runtime_data = await self._get_runtime(sandbox_id)
                if (
                    self._get_sandbox_status_from_runtime(runtime_data)
                    == SandboxStatus.RUNNING
                ):
                    await unload_sandbox_conversations(
                        sandbox_id, runtime_data, self.httpx_client
                    )
            finally:
                # Security: Invalidate the session API key hash to prevent
                # leaked keys from being used while the sandbox is paused.
                stored_sandbox.session_api_key_hash = None

            response = await self._send_runtime_api_request(
                'POST',
                '/pause',
                json={'runtime_id': runtime_data['runtime_id']},
            )
            if response.status_code == 404:
                return False
            response.raise_for_status()
            return True

        except httpx.HTTPError:
            _logger.exception(f'Error pausing sandbox {sandbox_id}', stack_info=True)
            return False

    async def _has_sandbox_references(
        self,
        sandbox_id: str,
        owner_id: str | None,
        *,
        excluding: tuple[UUID, ...] = (),
    ) -> bool:
        conversations = exists().where(
            StoredConversationMetadata.sandbox_id == sandbox_id,
            StoredConversationMetadata.deleted_at.is_(None),
        )
        if excluding:
            conversations = conversations.where(
                StoredConversationMetadata.conversation_id.not_in(
                    [str(conversation_id) for conversation_id in excluding]
                )
            )

        starts = _pending_sandbox_starts(sandbox_id, owner_id)
        return bool(await self.db_session.scalar(select(or_(conversations, starts))))

    async def _has_ambiguous_workspace(
        self,
        conversation: AppConversationInfo,
        workspace_path: str,
        owner_id: str | None,
    ) -> bool:
        path = StoredConversationMetadata.tags[
            ARCHIVE_WORKSPACE_PATH_TAG_KEY
        ].as_string()
        overlapping = exists().where(
            StoredConversationMetadata.sandbox_id == conversation.sandbox_id,
            StoredConversationMetadata.conversation_id != str(conversation.id),
            or_(
                path.is_(None),
                path == workspace_path,
                ~path.regexp_match(r'^/workspace/project/[0-9a-f]{32}$'),
            ),
        )
        task = StoredAppConversationStartTask
        joining = _pending_sandbox_starts(conversation.sandbox_id, owner_id).where(
            task.request['sandbox_workspace'].as_string()
            == SandboxWorkspace.SAME.value,
            task.request['source_conversation_id']
            .as_string()
            .in_((str(conversation.id), conversation.id.hex)),
        )
        return bool(await self.db_session.scalar(select(or_(overlapping, joining))))

    def _direct_capture_enabled(self) -> bool:
        return (
            os.getenv('RUNTIME_DIRECT_CAPTURE_ENABLED', 'false').lower()
            in ('true', '1')
            and self.user_context != ADMIN
        )

    async def reserve_conversation_start(
        self,
        sandbox_id: str,
        task_session: AsyncSession | None,
        *,
        same_workspace_source_id: UUID | None = None,
    ) -> bool:
        """Hold the assignment lock until the start task commits."""
        if not self._direct_capture_enabled():
            return True
        if task_session is not self.db_session:
            raise SandboxError(
                'Sandbox assignment requires a shared database session', status_code=503
            )
        locked = await task_session.scalar(
            select(
                func.pg_try_advisory_xact_lock_shared(
                    _SANDBOX_ASSIGNMENT_LOCK_NAMESPACE, func.hashtext(sandbox_id)
                )
            )
        )
        if not locked or await self._get_stored_sandbox(sandbox_id) is None:
            return False
        if same_workspace_source_id is not None and not await task_session.scalar(
            select(
                exists().where(
                    StoredConversationMetadata.conversation_id
                    == str(same_workspace_source_id),
                    StoredConversationMetadata.sandbox_id == sandbox_id,
                    StoredConversationMetadata.deleted_at.is_(None),
                )
            )
        ):
            raise SandboxError(
                'The source conversation no longer uses this sandbox.', status_code=409
            )
        return True

    async def prepare_direct_workspace_capture(
        self, conversation: AppConversationInfo
    ) -> str | None:
        """Select the runtime that will capture the workspace."""
        if not self._direct_capture_enabled():
            return None

        sandbox_id = conversation.sandbox_id
        try:
            stored_sandbox = await self._get_stored_sandbox(sandbox_id)
            if not stored_sandbox:
                return None
            try:
                async with asyncio.timeout(10.0):
                    runtime = await self._get_runtime(sandbox_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    return None
                raise
            runtime_id = _direct_capture_runtime_id(runtime, sandbox_id)
            if runtime_id is None:
                return None
            async with asyncio.timeout(10.0):
                await self.db_session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            _SANDBOX_ASSIGNMENT_LOCK_NAMESPACE,
                            func.hashtext(sandbox_id),
                        )
                    )
                )

            workspace_path = f'/workspace/project/{conversation.id.hex}'
            if (
                runtime.get('status') != 'stopped'
                and conversation.tags.get(ARCHIVE_WORKSPACE_PATH_TAG_KEY)
                == workspace_path
                and await self._has_sandbox_references(
                    sandbox_id,
                    stored_sandbox.created_by_user_id,
                    excluding=(conversation.id, *conversation.sub_conversation_ids),
                )
                and not await self._has_ambiguous_workspace(
                    conversation, workspace_path, stored_sandbox.created_by_user_id
                )
            ):
                if (
                    self._get_sandbox_status_from_runtime(runtime)
                    == SandboxStatus.RUNNING
                ):
                    await self._interrupt_conversation_for_capture(
                        runtime, conversation.id
                    )
                response = await self._send_runtime_api_request(
                    'POST',
                    '/capture',
                    json={
                        'runtime_id': runtime_id,
                        'sandbox_id': sandbox_id,
                        'conversation_id': conversation.id.hex,
                        'workspace_path': workspace_path,
                    },
                    timeout=10.0,
                )
                if response.status_code != 202:
                    raise ValueError(
                        f'Runtime capture returned HTTP {response.status_code}'
                    )
            return runtime_id
        except Exception as exc:
            _logger.warning(
                'Could not prepare direct workspace capture for sandbox %s',
                sandbox_id,
                exc_info=True,
            )
            raise SandboxDeleteRetryError(
                'Workspace capture could not be confirmed'
            ) from exc

    async def _interrupt_conversation_for_capture(
        self, runtime: dict[str, Any], conversation_id: UUID
    ) -> None:
        url = replace_localhost_hostname_for_docker(runtime['url']).rstrip('/')
        response = await self.httpx_client.post(
            f'{url}/api/conversations/{conversation_id}/interrupt',
            headers={'X-Session-API-Key': runtime['session_api_key']},
            timeout=10.0,
        )
        if response.status_code != 404:
            response.raise_for_status()

    async def delete_sandbox(
        self,
        sandbox_id: str,
        *,
        expected_capture_runtime_id: str | None = None,
        deleting_conversation_ids: tuple[UUID, ...] = (),
    ) -> bool:
        """Stop the runtime and delete its sandbox record."""
        stored_sandbox = await self._get_stored_sandbox(sandbox_id)
        if not stored_sandbox:
            return False
        if (
            expected_capture_runtime_id is not None
            and await self._has_sandbox_references(
                sandbox_id,
                stored_sandbox.created_by_user_id,
                excluding=deleting_conversation_ids,
            )
        ):
            return False
        try:
            try:
                async with asyncio.timeout(
                    10.0 if expected_capture_runtime_id is not None else None
                ):
                    runtime_data = await self._get_runtime(sandbox_id)
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
                # Runtime already gone: nothing to stop. Delete the orphaned row.
                _logger.info(
                    f'Runtime for sandbox {sandbox_id} already gone (404); '
                    'deleting record'
                )
                await self.db_session.delete(stored_sandbox)
                return True

            if (
                expected_capture_runtime_id is not None
                and _direct_capture_runtime_id(runtime_data, sandbox_id)
                != expected_capture_runtime_id
            ):
                raise SandboxDeleteRetryError(
                    'Direct workspace capture runtime changed'
                )

            # Paused/stopped runtimes cannot serve live statistics. Preserve
            # their saved totals and keep their existing deletion behavior.
            # A failed snapshot is logged, never a reason to block runtime stop.
            running = (
                self._get_sandbox_status_from_runtime(runtime_data)
                == SandboxStatus.RUNNING
            )
            if running:
                await persist_sandbox_final_metrics(
                    sandbox_id, runtime_data, self.user_context, self.httpx_client
                )
            if (
                expected_capture_runtime_id is not None
                and await self._has_sandbox_references(
                    sandbox_id,
                    stored_sandbox.created_by_user_id,
                    excluding=deleting_conversation_ids,
                )
            ):
                return False
            if running:
                await unload_sandbox_conversations(
                    sandbox_id, runtime_data, self.httpx_client
                )
            if stored_sandbox.session_api_key_hash is not None:
                if expected_capture_runtime_id is not None:
                    # Preserve the assignment lock across committed key revocation.
                    async with AsyncSession(bind=self.db_session.bind) as revocation:
                        await revocation.execute(
                            update(StoredSandbox)
                            .where(StoredSandbox.id == sandbox_id)
                            .values(session_api_key_hash=None)
                        )
                        await revocation.commit()
                else:
                    stored_sandbox.session_api_key_hash = None
                    await self.db_session.commit()
            response = await self._send_runtime_api_request(
                'POST',
                '/stop',
                json={'runtime_id': runtime_data['runtime_id']},
                **(
                    {'timeout': 10.0} if expected_capture_runtime_id is not None else {}
                ),
            )
            if response.status_code != 404 or expected_capture_runtime_id is not None:
                response.raise_for_status()
            await self.db_session.delete(stored_sandbox)
            return True
        except httpx.HTTPError as e:
            # Transient runtime lookup/stop failure: keep the row + runtime and
            # signal retryable (503) — never a 404. Persist the key invalidation
            # now: the caller rolls back on this raise, which would otherwise
            # restore the hash and leave a just-revoked key valid.
            _logger.exception(f'Error deleting sandbox {sandbox_id}', stack_info=True)
            if (
                expected_capture_runtime_id is None
                and stored_sandbox.session_api_key_hash is not None
            ):
                stored_sandbox.session_api_key_hash = None
                await self.db_session.commit()
            raise SandboxDeleteRetryError(
                f'Could not complete delete for sandbox {sandbox_id}: {e}'
            ) from e

    async def _resolve_archive_path(
        self,
        stored_sandbox: StoredSandbox,
        conversation_id: str | None,
        workspace_path: str | None,
    ) -> str:
        """Path to archive: the value pinned at conversation creation if present,
        else rebuilt from the SAME base the clone used (the sandbox spec's
        ``working_dir``) plus the grouping nesting.

        Pre-pinning conversations have no pinned path; the legacy fallback re-reads
        the live grouping strategy, which can disagree with creation if the user
        toggled it — but a resulting 404 no longer silently tears the sandbox down
        under REQUIRED (it blocks for the idle reap). A sandbox on an image that
        runtime-api no longer advertises uses the default spec's ``working_dir``;
        raises only if no spec resolves at all, so the caller never archives to
        the wrong path.
        """
        if workspace_path:
            return workspace_path
        # For cloud conversations the sandbox id is the conversation_id.hex.
        conversation_key = conversation_id or stored_sandbox.id
        sandbox_spec = await self.sandbox_spec_service.resolve_existing_sandbox_spec(
            stored_sandbox.sandbox_spec_id, stored_sandbox.id
        )
        user_info = await self.user_context.get_user_info()
        grouping = (
            user_info.sandbox_grouping_strategy or SandboxGroupingStrategy.NO_GROUPING
        )
        return grouped_workspace_dir(
            sandbox_spec.working_dir, grouping, conversation_key
        )

    async def _archive_workspace(
        self,
        stored_sandbox: StoredSandbox,
        conversation_id: str | None,
        runtime_data: dict,
        workspace_path: str | None,
    ) -> bool:
        """Archive one workspace via the in-pod agent-server; return may-proceed.

        Returns True when the workspace was captured, when there was nothing to
        capture, or when archiving failed but is not REQUIRED. Returns False only
        when archiving is REQUIRED and could not confirm a capture (the caller
        decides whether to block + retry). Never raises.
        """
        try:
            archive_path = await self._resolve_archive_path(
                stored_sandbox, conversation_id, workspace_path
            )
            # The runtime url is raw (localhost in Docker/local); transform it the
            # same way every other agent-server URL resolution does.
            runtime = dict(runtime_data)
            url = runtime.get('url')
            if url:
                runtime['url'] = replace_localhost_hostname_for_docker(url)
            return await workspace_archive.archive_workspace(
                self.httpx_client,
                runtime,
                stored_sandbox.id,
                archive_path=archive_path,
                conversation_id=conversation_id,
            )
        except Exception:
            # Could not resolve the workspace layout: never archive to the wrong
            # path. Honor REQUIRED (block + retry) vs best-effort (proceed).
            _logger.exception(
                'Could not resolve archive path for %s',
                stored_sandbox.id,
                stack_info=True,
            )
            return not workspace_archive.archive_required()

    async def archive_conversation_workspace(
        self,
        sandbox_id: str,
        conversation_id: str | None = None,
        workspace_path: str | None = None,
    ) -> bool:
        """Archive ONE conversation's workspace; return whether delete may proceed.

        The sole app-server capture path: the conversation-delete finalizer calls
        this for every conversation delete (while the runtime is still up), then
        tears the sandbox down only when this was its last conversation. Keying to
        the conversation lets a grouped sandbox capture the right per-conversation
        repo, and means no grouped conversation's work is lost when a sibling later
        triggers the sandbox delete.

        ``workspace_path`` is the path pinned at conversation creation; when given
        the capture uses it verbatim instead of re-deriving the layout.

        Returns True when the workspace was captured, when there was nothing to
        capture (runtime already gone, or no repo at the path), or when archiving
        failed but is not REQUIRED. Returns False only when archiving is REQUIRED
        and could not confirm a capture, so the finalizer keeps the sandbox +
        running runtime for the runtime-api idle reap (the durability backstop).
        Never raises. No-op (returns True) unless archiving is enabled.
        """
        if not workspace_archive.archive_enabled():
            return True
        try:
            stored_sandbox = await self._get_stored_sandbox(sandbox_id)
            if not stored_sandbox:
                return True
            runtime_data = await self._get_runtime(sandbox_id)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                # Runtime already gone: nothing to capture for this conversation.
                return True
            # Couldn't reach the runtime: honor REQUIRED (block + keep) vs
            # best-effort (let the delete proceed; delete_sandbox re-checks).
            _logger.exception(
                'Workspace archive lookup failed for %s (%s)',
                sandbox_id,
                conversation_id,
                stack_info=True,
            )
            return not workspace_archive.archive_required()
        except Exception:
            _logger.exception(
                'Workspace archive lookup failed for %s (%s)',
                sandbox_id,
                conversation_id,
                stack_info=True,
            )
            return not workspace_archive.archive_required()
        archived = await self._archive_workspace(
            stored_sandbox, conversation_id, runtime_data, workspace_path
        )
        if not archived:
            _logger.warning(
                'Workspace archive required but failed for %s (%s); keeping the '
                'sandbox for the idle reap to capture',
                sandbox_id,
                conversation_id,
            )
        return archived

    async def pause_old_sandboxes(
        self,
        max_num_sandboxes: int,
        exclude_id: str | None = None,
        *,
        owner_user_id: str | None = None,
    ) -> list[str]:
        """Pause the oldest running sandboxes until at most max_num_sandboxes remain.

        Uses _get_user_running_sandboxes (runtime /list + DB cross-reference) so
        only the quota owner's running sandboxes are considered. Without an
        explicit owner, the caller must have a user id.
        """
        if max_num_sandboxes < 0:
            raise ValueError('max_num_sandboxes must not be negative')

        running = await self._get_user_running_sandboxes(owner_user_id)
        if exclude_id is not None:
            running = [sandbox for sandbox in running if sandbox.id != exclude_id]

        if len(running) <= max_num_sandboxes:
            return []

        # running is sorted oldest-first; pause the oldest to make room
        num_to_pause = len(running) - max_num_sandboxes
        paused_ids: list[str] = []
        for sandbox in running[:num_to_pause]:
            log_context = {
                'event': 'sandbox_quota_pause',
                'reason': 'quota_limit',
                'selection_policy': 'oldest_created',
                'sandbox_id': sandbox.id,
                'owner_user_id': sandbox.created_by_user_id,
                'sandbox_created_at': sandbox.created_at.isoformat(),
                'configured_limit': self.max_num_sandboxes,
                'target_remaining_count': max_num_sandboxes,
                'eligible_running_count': len(running),
                'excluded_sandbox_id': exclude_id,
            }
            _logger.info(
                'Selected sandbox for quota pause',
                extra={**log_context, 'outcome': 'selected'},
            )
            try:
                if await self.pause_sandbox(sandbox.id):
                    paused_ids.append(sandbox.id)
                    _logger.info(
                        'Runtime API accepted quota pause',
                        extra={**log_context, 'outcome': 'pause_requested'},
                    )
                else:
                    _logger.warning(
                        'Quota pause did not succeed',
                        extra={**log_context, 'outcome': 'not_paused'},
                    )
            except Exception as exc:
                _logger.warning(
                    'Quota pause raised an exception',
                    extra={
                        **log_context,
                        'outcome': 'error',
                        'error_type': type(exc).__name__,
                    },
                )
        return paused_ids

    async def batch_get_sandboxes(
        self, sandbox_ids: list[str]
    ) -> list[SandboxInfo | None]:
        """Get a batch of sandboxes, returning None for any which were not found.

        Falls back to returning sandboxes with missing/unknown runtime status if the
        runtime API is unavailable, rather than failing the entire batch request.
        """
        if not sandbox_ids:
            return []
        query = await secure_select(self.user_context, REMOTE_BACKEND)
        query = query.filter(StoredSandbox.id.in_(sandbox_ids))
        stored_remote_sandboxes = await self.db_session.execute(query)
        stored_remote_sandboxes_by_id = {
            stored_remote_sandbox[0].id: stored_remote_sandbox[0]
            for stored_remote_sandbox in stored_remote_sandboxes
        }

        # Gracefully handle runtime API failures by falling back to empty runtimes.
        # This mirrors the behavior of get_sandbox which falls back to runtime=None.
        try:
            runtimes_by_id = await self._get_runtimes_batch(
                list(stored_remote_sandboxes_by_id)
            )
        except Exception:
            _logger.exception(
                'Error getting runtimes batch, falling back to empty runtimes',
                stack_info=True,
            )
            runtimes_by_id = {}

        results = []
        for sandbox_id in sandbox_ids:
            stored_remote_sandbox = stored_remote_sandboxes_by_id.get(sandbox_id)
            result = None
            if stored_remote_sandbox:
                runtime = runtimes_by_id.get(sandbox_id)
                result = self._to_sandbox_info(stored_remote_sandbox, runtime)
            results.append(result)
        return results


def _build_service_url(url: str, service_name: str, runtime_id: str) -> str:
    """Build a service URL for the given service name.

    Handles both path-based and subdomain-based routing:
    - Path mode (url path starts with /{runtime_id}): returns {scheme}://{netloc}/{runtime_id}/{service_name}
    - Subdomain mode: returns {scheme}://{service_name}-{netloc}{path}
    """
    parsed = urlparse(url)
    scheme, netloc, path = parsed.scheme, parsed.netloc, parsed.path or '/'
    # Path mode if runtime_url path starts with /{id}
    path_mode = path.startswith(f'/{runtime_id}')
    if path_mode:
        return f'{scheme}://{netloc}/{runtime_id}/{service_name}'
    else:
        return f'{scheme}://{service_name}-{netloc}{path}'


async def poll_agent_servers(api_url: str, api_key: str, sleep_interval: int):
    """When the app server does not have a public facing url, we poll the agent
    servers for the most recent data.

    This is because webhook callbacks cannot be invoked.

    IMPORTANT: DB sessions are scoped tightly to avoid holding connections across
    network I/O. Services are imported locally inside the function bodies to
    ensure they are resolved in the correct context. We use a
    "fetch -> release -> network -> re-acquire -> write" pattern.
    """
    from openhands.app_server.config import (
        get_app_conversation_info_service,
        get_db_session,
        get_httpx_client,
    )

    while True:
        try:
            state = InjectorState()
            # We allow access to all items here
            setattr(state, USER_CONTEXT_ATTR, ADMIN)

            try:
                # Get the list of running sandboxes using the runtime api /list endpoint.
                # (This will not return runtimes that have been stopped for a while)
                async with get_httpx_client(state) as httpx_client:
                    response = await httpx_client.get(
                        f'{api_url}/list', headers={'X-API-Key': api_key}
                    )
                    response.raise_for_status()
                    runtimes = response.json()['runtimes']
                    runtimes_by_sandbox_id = {
                        runtime['session_id']: runtime
                        for runtime in runtimes
                        # The runtime API currently reports a running status when
                        # pods are still starting. Resync can tolerate this.
                        if runtime['status'] == 'running'
                    }

                # Phase 1: Read - fetch all conversations into a list with a short DB session
                # This releases the DB session before any network I/O
                conversations_to_refresh: list[AppConversationInfo] = []
                async with (
                    get_app_conversation_info_service(
                        state
                    ) as app_conversation_info_service,
                    get_db_session(state) as _db_session,
                ):
                    async for app_conversation_info in page_iterator(
                        app_conversation_info_service.search_app_conversation_info
                    ):
                        conversations_to_refresh.append(app_conversation_info)

                _logger.debug(
                    f'Found {len(conversations_to_refresh)} conversations to check'
                )

                # Phase 2: Network I/O - fetch httpx client and do all network operations
                # WITHOUT any DB session held
                async with get_httpx_client(state) as httpx_client:
                    matches = 0
                    for app_conversation_info in conversations_to_refresh:
                        runtime = runtimes_by_sandbox_id.get(
                            app_conversation_info.sandbox_id
                        )
                        if runtime:
                            matches += 1
                            await refresh_conversation(
                                app_conversation_info=app_conversation_info,
                                runtime=runtime,
                                httpx_client=httpx_client,
                            )
                    _logger.debug(
                        f'Matched {len(runtimes_by_sandbox_id)} Runtimes with {matches} Conversations.'
                    )

            except Exception as exc:
                _logger.exception(
                    f'Error when polling agent servers: {exc}', stack_info=True
                )

            # Sleep between retries
            await asyncio.sleep(sleep_interval)

        except asyncio.CancelledError:
            return


async def refresh_conversation(
    app_conversation_info: AppConversationInfo,
    runtime: dict[str, Any],
    httpx_client: httpx.AsyncClient,
):
    """Refresh a conversation.

    Grab ConversationInfo and all events from the agent server and make sure they
    exist in the app server.

    IMPORTANT: This function acquires its own short-lived DB sessions for writes,
    never holding a session across network I/O. Uses a "fetch -> release -> write"
    pattern per conversation.
    """
    from openhands.app_server.config import (
        get_app_conversation_info_service,
        get_db_session,
        get_event_callback_service,
        get_event_service,
    )

    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)

    _logger.debug(f'Started Refreshing Conversation {app_conversation_info.id}')
    try:
        url = runtime['url']

        # TODO: Maybe we can use RemoteConversation here?

        # Phase 1: Network I/O - First get conversation...
        conversation_url = f'{url}/api/conversations/{app_conversation_info.id.hex}'
        response = await httpx_client.get(
            conversation_url, headers={'X-Session-API-Key': runtime['session_api_key']}
        )
        response.raise_for_status()

        updated_conversation_info = ConversationInfo.model_validate(response.json())

        app_conversation_info.updated_at = updated_conversation_info.updated_at

        # TODO: This is a temp fix - the agent server is storing metrics in a new format
        # We should probably update the data structures and to store / display the more
        # explicit metrics
        try:
            app_conversation_info.metrics = (
                updated_conversation_info.stats.get_combined_metrics()
            )
        except Exception:
            _logger.exception('error_updating_conversation_metrics', stack_info=True)

        # Phase 2: Write - acquire DB session and save conversation info
        # (short-lived session, no network I/O held)
        async with (
            get_db_session(state) as _db_session,
            get_app_conversation_info_service(state) as app_conversation_info_service,
        ):
            await app_conversation_info_service.save_app_conversation_info(
                app_conversation_info
            )

        # Phase 3: Network I/O - fetch events (no DB session held)
        # TODO: It would be nice to have an updated_at__gte filter parameter in the
        # agent server so that we don't pull the full event list each time
        event_url = (
            f'{url}/api/conversations/{app_conversation_info.id.hex}/events/search'
        )

        async def fetch_events_page(page_id: str | None = None) -> EventPage:
            """Helper function to fetch a page of events from the agent server."""
            params: dict[str, str] = {}
            if page_id:
                params['page_id'] = page_id
            response = await httpx_client.get(
                event_url,
                params=params,
                headers={'X-Session-API-Key': runtime['session_api_key']},
            )
            response.raise_for_status()
            return EventPage.model_validate(response.json())

        async for event in page_iterator(fetch_events_page):
            # Phase 4: Write - acquire DB session for each event save
            # (short-lived session per event, no network I/O held)
            async with (
                get_db_session(state) as _db_session,
                get_event_service(state) as event_service,
                get_event_callback_service(state) as event_callback_service,
            ):
                existing = await event_service.get_event(
                    app_conversation_info.id, UUID(event.id)
                )
                if existing is None:
                    await event_service.save_event(app_conversation_info.id, event)
                    await event_callback_service.execute_callbacks(
                        app_conversation_info.id, event
                    )

        _logger.debug(f'Finished Refreshing Conversation {app_conversation_info.id}')

    except Exception as exc:
        _logger.exception(f'Error Refreshing Conversation: {exc}', stack_info=True)


def _get_max_num_sandboxes_default() -> int:
    """Get the default max_num_sandboxes from the environment.

    Reads OH_SANDBOX_MAX_NUM_SANDBOXES so the cap can be applied even when the
    injector is constructed outside the normal env-parsed config path (e.g. the
    SANDBOX-based fallback in get_app_server_config). Falls back to 10 (the
    prior hard-coded default) when unset or set to a non-positive / invalid value.
    """
    value = os.getenv('OH_SANDBOX_MAX_NUM_SANDBOXES')
    if not value:
        return 10
    try:
        parsed = int(value)
    except ValueError:
        return 10
    return parsed if parsed > 0 else 10


class RemoteSandboxServiceInjector(SandboxServiceInjector):
    """Dependency injector for remote sandbox services."""

    api_url: str = Field(description='The API URL for remote runtimes')
    api_key: str = Field(description='The API Key for remote runtimes')
    polling_interval: int = Field(
        default=15,
        description=(
            'The sleep time between poll operations against agent servers when there is '
            'no public facing web_url'
        ),
    )
    resource_factor: int = Field(
        default=1,
        description='Factor by which to scale resources in sandbox: 1, 2, 4, or 8',
    )
    runtime_class: str = Field(
        default='gvisor',
        description='can be "gvisor" or "sysbox" (support docker inside runtime + more stable)',
    )
    start_sandbox_timeout: int = Field(
        default=120,
        description=(
            'The max time to wait for a sandbox to start before considering it to '
            'be in an error state.'
        ),
    )
    max_num_sandboxes: int = Field(
        default_factory=_get_max_num_sandboxes_default,
        description=(
            'Maximum number of sandboxes allowed to run simultaneously. '
            'Defaults to the OH_SANDBOX_MAX_NUM_SANDBOXES environment variable '
            'when set to a positive integer, otherwise 10.'
        ),
    )

    async def inject(
        self, state: InjectorState, request: Request | None = None
    ) -> AsyncGenerator[SandboxService, None]:
        # Define inline to prevent circular lookup
        from openhands.app_server.config import (
            get_db_session,
            get_global_config,
            get_httpx_client,
            get_sandbox_spec_service,
            get_user_context,
        )

        # If no public facing web url is defined, poll for changes as callbacks will be unavailable.
        # This is primarily used for local development rather than production
        config = get_global_config()
        web_url = config.sandbox_web_url or config.web_url
        if web_url is None or 'localhost' in web_url:
            global polling_task
            if polling_task is None:
                polling_task = asyncio.create_task(
                    poll_agent_servers(
                        api_url=self.api_url,
                        api_key=self.api_key,
                        sleep_interval=self.polling_interval,
                    )
                )
        async with (
            get_user_context(state, request) as user_context,
            get_sandbox_spec_service(state, request) as sandbox_spec_service,
            get_httpx_client(state, request) as httpx_client,
            get_db_session(state, request) as db_session,
        ):
            yield RemoteSandboxService(
                sandbox_spec_service=sandbox_spec_service,
                api_url=self.api_url,
                api_key=self.api_key,
                web_url=web_url,
                resource_factor=self.resource_factor,
                runtime_class=self.runtime_class,
                start_sandbox_timeout=self.start_sandbox_timeout,
                max_num_sandboxes=self.max_num_sandboxes,
                user_context=user_context,
                httpx_client=httpx_client,
                db_session=db_session,
            )
