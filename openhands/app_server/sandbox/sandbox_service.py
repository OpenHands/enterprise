import asyncio
import json
import logging
import time
from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from enum import StrEnum
from typing import ClassVar

import httpx
from fastapi import Request
from pydantic import PrivateAttr

from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    SandboxInfo,
    SandboxPage,
    SandboxRecord,
    SandboxStartedBy,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_spec_models import AgentProfileSandboxSpec
from openhands.app_server.sandbox.sandbox_spec_service import (
    SandboxSpecService,
    SandboxSpecServiceInjector,
)
from openhands.app_server.services.injector import Injector, InjectorState
from openhands.app_server.utils.docker_utils import (
    sandbox_url_for_app_server,
)
from openhands.sdk.utils.models import DiscriminatedUnionMixin
from openhands.sdk.utils.paging import page_iterator

_logger = logging.getLogger(__name__)

SESSION_API_KEY_VARIABLE = 'OH_SESSION_API_KEYS_0'
# Remote runtimes assign the session credential inside the sandbox as
# SESSION_API_KEY and leave OH_SESSION_API_KEYS_0 unset, so the remote refresh
# header must reference this name instead (enterprise#632).
REMOTE_SESSION_API_KEY_VARIABLE = 'SESSION_API_KEY'
WEBHOOK_CALLBACK_VARIABLE = 'OH_WEBHOOKS_0_BASE_URL'
# The agent server passes this to openvscode-server as --server-base-path.
VSCODE_BASE_PATH_VARIABLE = 'OH_VSCODE_BASE_PATH'
ALLOW_CORS_ORIGINS_VARIABLE = 'OH_ALLOW_CORS_ORIGINS_0'

# Conversation-secret key under which the per-conversation Azure DevOps
# credential-helper exchange JWT is registered, so SecretRegistry masks its value
# in output. The helper reads the JWT from a per-conversation file (not this env
# var); this name is only the registry key for masking.
AZURE_DEVOPS_SECRETS_ACCESS_TOKEN_VARIABLE = 'OH_AZURE_DEVOPS_SECRETS_ACCESS_TOKEN'
# Same role for the other git providers' credential-helper JWTs; the provider
# type value is appended in upper case (``OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITLAB``).
GIT_CREDENTIAL_ACCESS_TOKEN_VARIABLE_PREFIX = 'OH_GIT_CREDENTIAL_ACCESS_TOKEN_'

# Tell the in-sandbox agent-server how to re-resolve a managed LiteLLM proxy key
# on a 401 (#5189). These names are the contract consumed by the agent-server's
# register_managed_llm_key_refresh() (software-agent-sdk#5222): the OH_ prefix
# matches the env vars it reads via os.environ. The URL is per-sandbox (it embeds
# this sandbox's host/port), so these are injected directly per sandbox rather
# than auto-forwarded from the app-server host env.
LLM_API_KEY_REFRESH_URL_VARIABLE = 'OH_LLM_API_KEY_REFRESH_URL'
LLM_API_KEY_REFRESH_HEADERS_VARIABLE = 'OH_LLM_API_KEY_REFRESH_HEADERS'
LLM_API_KEY_REFRESH_BASE_URLS_VARIABLE = 'OH_LLM_API_KEY_REFRESH_BASE_URLS'
# The refresh endpoint authenticates with this sandbox's session key. Rather than
# embedding the key, the header references it by name; the agent-server expands the
# reference from the sandbox environment at request time (software-agent-sdk#5222),
# because the runtime assigns the key inside the sandbox and the app server cannot
# know it when it builds the environment.
#
# The variable name differs by runtime type: docker runtimes set
# OH_SESSION_API_KEYS_0, while remote runtimes set SESSION_API_KEY (and leave
# OH_SESSION_API_KEYS_0 unset). Referencing the wrong name expands to an empty
# X-Session-API-Key -> the refresh call is unauthenticated -> 401 -> the original
# token_not_found_in_db surfaces to the user (enterprise#632).
#
# NOTE: whichever value is injected MUST stay byte-identical to the warm-pool
# header runtime-api claims against (OH_LLM_API_KEY_REFRESH_HEADERS is not in
# runtime-api's KEYS_TO_CLEAN), or the exact-env claim match fails and every
# conversation cold-starts.
LLM_API_KEY_REFRESH_HEADERS_VALUE = json.dumps(
    {'X-Session-API-Key': '${' + SESSION_API_KEY_VARIABLE + '}'}
)
LLM_API_KEY_REFRESH_HEADERS_VALUE_REMOTE = json.dumps(
    {'X-Session-API-Key': '${' + REMOTE_SESSION_API_KEY_VARIABLE + '}'}
)

# Known start-failure classes we translate into short, user-safe messages. Raw
# runtime status_detail (k8s pod/scheduling text) can leak internal registry
# hosts, secret/configmap names, node taints/labels, cluster size, etc., so it
# is logged for debugging but never surfaced to end users. Only the standard
# resource names below are echoed back; extended/device resources are not (the
# name can reveal the device plugin in use).
_CAPACITY_MARKERS = (
    'Insufficient cpu',
    'Insufficient memory',
    'Insufficient ephemeral-storage',
    'Insufficient pods',
)
_IMAGE_PULL_MARKERS = ('ImagePullBackOff', 'ErrImagePull')
# Deterministic placement failures -- retrying won't help. Substrings match the
# scheduler's predicate messages without echoing specific taint/label values.
_SCHEDULING_MARKERS = (
    'untolerated taint',
    'node affinity',
    'node selector',
    'volume node affinity conflict',
    'topology spread',
    'unbound',  # e.g. "unbound immediate PersistentVolumeClaims"
)

_INGRESS_FAILURE_PREFIX = 'runtime_ingress:'
_INGRESS_FAILURE_MESSAGES = {
    'dns_error': (
        'The sandbox started, but its runtime hostname could not be resolved. '
        'Ask your administrator to check the wildcard runtime DNS configuration.'
    ),
    'tls_error': (
        'The sandbox started, but its TLS certificate could not be verified for '
        'the runtime hostname. Ask your administrator to check the runtime TLS '
        'certificate and hostname configuration.'
    ),
    'timeout': (
        'The sandbox started, but its runtime ingress did not respond before the '
        'health-check timeout. Ask your administrator to check ingress and network '
        'connectivity.'
    ),
    'connection_error': (
        'The sandbox started, but the service could not connect through its runtime '
        'ingress. Ask your administrator to check ingress routing and network '
        'connectivity.'
    ),
    'request_error': (
        'The sandbox started, but its runtime ingress readiness check failed before '
        'receiving a response. Ask your administrator to check runtime ingress.'
    ),
    'invalid_response': (
        'The sandbox started, but its readiness endpoint returned an invalid '
        'response. Ask your administrator to check runtime routing and sandbox '
        'image compatibility.'
    ),
    'unexpected_status': (
        'The sandbox started, but its readiness endpoint did not report ready. Ask '
        'your administrator to check runtime routing and sandbox image compatibility.'
    ),
}

_GENERIC_START_FAILURE = (
    'The sandbox failed to start for an unexpected reason. Please try again.'
)


def _classify_start_failure(detail: str | None) -> str | None:
    """Translate a raw runtime status_detail into a user-safe message.

    Describes the failure class and likely cause so an owner knows where to
    look, but never echoes the raw detail (it can leak registry hosts, secret
    names, taints, cluster size). Returns None when nothing safe can be said,
    so the caller falls back to a generic message; the raw detail is logged.
    """
    if not detail:
        return None
    if detail.startswith(_INGRESS_FAILURE_PREFIX):
        failure_code = detail.removeprefix(_INGRESS_FAILURE_PREFIX)
        if failure_code.startswith('http_status:'):
            status_code = failure_code.removeprefix('http_status:')
            if len(status_code) == 3 and status_code.isdigit():
                return (
                    'The sandbox started, but its runtime ingress returned HTTP '
                    f'{status_code} instead of a ready response. Ask your '
                    'administrator to check ingress routing and agent-server health.'
                )
            return None
        return _INGRESS_FAILURE_MESSAGES.get(failure_code)
    if any(m in detail for m in _IMAGE_PULL_MARKERS):
        return (
            'The sandbox image could not be pulled. The image tag may be missing, '
            'the registry credentials may be invalid, or the registry may be '
            'unreachable.'
        )
    if 'CreateContainerConfigError' in detail:
        return (
            'The sandbox failed to start due to a configuration issue (e.g. a '
            'missing secret or config value).'
        )
    if 'CreateContainerError' in detail:
        return (
            'The sandbox container could not be created, possibly due to an '
            'invalid mount, device, or startup command.'
        )
    resource = next((m for m in _CAPACITY_MARKERS if m in detail), None)
    if resource:
        return (
            f'The system is at capacity right now ({resource.lower()}). '
            'Please try again in a few minutes.'
        )
    if any(m in detail for m in _SCHEDULING_MARKERS):
        return (
            'The sandbox could not be scheduled onto any available node. No node '
            'met its placement requirements (node affinity/selector, taints, or '
            'volume constraints).'
        )
    if 'Insufficient ' in detail:
        return (
            'The sandbox could not be scheduled because a required device or '
            'resource is currently unavailable.'
        )
    return None


def _start_failure_error(sandbox_id: str, detail: str | None) -> SandboxError:
    """Build the user-facing start-failure error: a safe, descriptive message
    tagged with the sandbox id so an owner can find the raw reason in the logs.
    """
    message = _classify_start_failure(detail) or _GENERIC_START_FAILURE
    return SandboxError(f'{message} (reference: {sandbox_id})')


class SandboxResumeOutcome(StrEnum):
    """What a resume request actually did, decided where the runtime state is
    read (OHE-4328).

    ``ALREADY_ACTIVE``: the runtime was already starting or running (or a
    concurrent resume won the transition), so this request changed nothing:
    same pod, same session key. ``RESUMED``: this request moved a paused or
    errored runtime to starting, so it runs on a new pod. ``NOT_FOUND``: the
    sandbox or its runtime is gone.
    """

    NOT_FOUND = 'not_found'
    ALREADY_ACTIVE = 'already_active'
    RESUMED = 'resumed'


class SandboxService(ABC):
    """Service for accessing sandboxes in which conversations may be run."""

    #: Whether this backend can start a sandbox in an egress group (PRD-224):
    #: True for runtime-api, False for a backend known not to, None when not
    #: declared. Only False lets a launch whose Agent Profile names a sandbox
    #: spec that no longer resolves fall back to the default, as before egress
    #: groups; True and None refuse it, since the lost spec may have been
    #: grouped. Explicit sandbox spec ids are never relaxed.
    egress_group_support: ClassVar[bool | None] = None

    #: Whether this backend can check the agent token (``sandbox_jwt.py``). It
    #: needs ``get_sandbox_record`` and the sandbox's access level in its row.
    supports_agent_token: ClassVar[bool] = False

    @abstractmethod
    async def search_sandboxes(
        self,
        page_id: str | None = None,
        limit: int = 100,
    ) -> SandboxPage:
        """Search for sandboxes."""

    @abstractmethod
    async def get_sandbox(self, sandbox_id: str) -> SandboxInfo | None:
        """Get a single sandbox. Return None if the sandbox was not found."""

    async def get_verified_egress_group(self, sandbox_id: str) -> str | None:
        """The egress group the sandbox was created in (PRD-224).

        Read from the backend's own records, never from a caller. Only the
        runtime-api backend can create a sandbox in a group; every other
        backend's sandboxes have none. A backend that cannot verify the group
        raises ``SandboxError`` (409) rather than guess.
        """
        return None

    @abstractmethod
    async def get_sandbox_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxInfo | None:
        """Get a single sandbox by session API key. Return None if the sandbox was not found."""

    @abstractmethod
    async def get_sandbox_record_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxRecord | None:
        """Get persisted sandbox identity by session API key without querying the runtime.

        Returns only the fields stored in the app server's own database (id and
        owner). Use this for authentication paths that do not need live status,
        exposed URLs, or the plain-text session key — callers avoid a runtime
        API round-trip.

        Return None if no sandbox matches the key.
        """

    async def get_sandbox_record(self, sandbox_id: str) -> SandboxRecord | None:
        """Get persisted sandbox identity by id, without querying the runtime.

        Only a backend that keeps the session key hash in its rows can answer
        for the agent token. Every other backend has none, so no token is
        accepted.
        """
        return None

    async def get_sandbox_record_by_callback_key(
        self, callback_key: str
    ) -> SandboxRecord | None:
        """Get persisted sandbox identity by its webhook key, without querying the runtime.

        Only a backend that hands a sandbox a webhook spec of its own has such
        keys. Every other backend has none, so no key matches.
        """
        return None

    async def batch_get_sandboxes(
        self, sandbox_ids: list[str]
    ) -> list[SandboxInfo | None]:
        """Get a batch of sandboxes, returning None for any which were not found."""
        results = await asyncio.gather(
            *[self.get_sandbox(sandbox_id) for sandbox_id in sandbox_ids]
        )
        return results

    @abstractmethod
    async def start_sandbox(
        self,
        sandbox_spec_id: str | None = None,
        sandbox_id: str | None = None,
        extra_env: dict[str, str] | None = None,
        started_by: SandboxStartedBy = SandboxStartedBy.SANDBOX_API,
        profile_sandbox: AgentProfileSandboxSpec | None = None,
    ) -> SandboxInfo:
        """Begin the process of starting a sandbox.

        Return the info on the new sandbox. If no spec is selected, use the default.
        If sandbox_id is provided, it will be used as the sandbox identifier instead
        of generating a random one.

        ``extra_env`` adds caller-supplied environment variables to the sandbox on
        top of the spec's ``initial_env``. It is for internal callers only (the
        public start endpoint never passes it); values take precedence over the
        spec's defaults for the same key.

        ``profile_sandbox`` is the image of the Agent Profile a conversation
        launch already resolved; ``None`` means no launch did, so the user's
        effective profile is looked up. It ranks below an explicit
        ``sandbox_spec_id``. Its ``profile_id`` is recorded on the sandbox.

        ``started_by`` is recorded on the sandbox. The public start endpoint
        leaves the default, ``SANDBOX_API``; the app conversation service passes
        ``APP_CONVERSATION`` for the sandboxes it starts for conversations, the
        only ones later conversations are grouped into.
        """

    @abstractmethod
    async def resume_sandbox(self, sandbox_id: str) -> bool:
        """Begin the process of resuming a sandbox.

        Return True if the sandbox exists and is being resumed or is already running.
        Return False if the sandbox did not exist.
        Implementations may raise SandboxError with status 409 when the sandbox
        exists but cannot be resumed from its current state, or 502 when the
        backing runtime API fails.
        """

    async def resume_sandbox_with_outcome(
        self, sandbox_id: str
    ) -> SandboxResumeOutcome:
        """``resume_sandbox``, reporting whether this call changed the runtime.

        Backends that cannot tell a no-op from a real resume report every
        success as ``RESUMED``, so callers treat it as a pod change (the safe
        reading). Raises like ``resume_sandbox``.
        """
        if await self.resume_sandbox(sandbox_id):
            return SandboxResumeOutcome.RESUMED
        return SandboxResumeOutcome.NOT_FOUND

    async def wait_for_sandbox_running(
        self,
        sandbox_id: str,
        timeout: int = 120,
        poll_interval: int = 2,
        httpx_client: httpx.AsyncClient | None = None,
    ) -> SandboxInfo:
        """Wait for a sandbox to reach RUNNING status with an alive agent server.

        This method polls the sandbox status until it reaches RUNNING state and
        optionally verifies the agent server is responding to health checks.

        Args:
            sandbox_id: The sandbox ID to wait for
            timeout: Maximum time to wait in seconds (default: 120)
            poll_interval: Time between status checks in seconds (default: 2)
            httpx_client: Optional httpx client for agent server health checks.
                If provided, will verify the agent server /alive endpoint responds
                before returning.

        Returns:
            SandboxInfo with RUNNING status and verified agent server

        Raises:
            SandboxError: If sandbox not found, enters ERROR state, or times out
        """
        start = time.time()
        sandbox: SandboxInfo | None = None
        while time.time() - start <= timeout:
            sandbox = await self.get_sandbox(sandbox_id)
            if sandbox is None:
                raise SandboxError(f'Sandbox not found: {sandbox_id}')

            if sandbox.status == SandboxStatus.ERROR:
                _logger.warning(
                    'Sandbox %s entered error state; status_detail=%r',
                    sandbox_id,
                    sandbox.status_detail,
                )
                raise _start_failure_error(sandbox_id, sandbox.status_detail)

            if sandbox.status == SandboxStatus.RUNNING:
                # Optionally verify agent server is alive to avoid race conditions
                # where sandbox reports RUNNING but agent server isn't ready yet
                if httpx_client and sandbox.exposed_urls:
                    if await self._check_agent_server_alive(sandbox, httpx_client):
                        return sandbox
                    # Agent server not ready yet, continue polling
                else:
                    return sandbox

            await asyncio.sleep(poll_interval)

        status_detail = sandbox.status_detail if sandbox is not None else None
        _logger.warning(
            'Sandbox %s did not start within %ss; status_detail=%r',
            sandbox_id,
            timeout,
            status_detail,
        )
        raise _start_failure_error(sandbox_id, status_detail)

    async def _check_agent_server_alive(
        self, sandbox: SandboxInfo, httpx_client: httpx.AsyncClient
    ) -> bool:
        """Check if the agent server is responding to health checks.

        Args:
            sandbox: The sandbox info containing exposed URLs
            httpx_client: HTTP client to make the health check request

        Returns:
            True if agent server is alive, False otherwise
        """
        url = None
        try:
            agent_server_url = self._get_agent_server_url(sandbox)
            url = f'{agent_server_url.rstrip("/")}/alive'
            response = await httpx_client.get(url, timeout=5.0)
            return response.is_success
        except Exception as exc:
            _logger.debug(
                f'Agent server health check failed for sandbox {sandbox.id}'
                f'{f" at {url}" if url else ""}: {exc}'
            )
            return False

    def _get_agent_server_url(self, sandbox: SandboxInfo) -> str:
        """Get agent server URL from sandbox exposed URLs.

        Args:
            sandbox: The sandbox info containing exposed URLs

        Returns:
            The agent server URL

        Raises:
            SandboxError: If no agent server URL is found
        """
        if not sandbox.exposed_urls:
            raise SandboxError(f'No exposed URLs for sandbox: {sandbox.id}')

        for exposed_url in sandbox.exposed_urls:
            if exposed_url.name == AGENT_SERVER:
                return sandbox_url_for_app_server(exposed_url.url)

        raise SandboxError(f'No agent server URL found for sandbox: {sandbox.id}')

    @abstractmethod
    async def pause_sandbox(self, sandbox_id: str) -> bool:
        """Begin the process of pausing a sandbox.

        Return True if the sandbox exists and is being paused or is already paused.
        Return False if the sandbox did not exist.
        """

    @abstractmethod
    async def delete_sandbox(self, sandbox_id: str) -> bool:
        """Begin the process of deleting a sandbox (which may involve stopping it).

        Return False if the sandbox did not exist. Purely sandbox-scoped (stop the
        runtime, delete the record); workspace capture is a separate
        conversation-scoped step (``archive_conversation_workspace``) the
        conversation-delete finalizer runs before the sandbox is torn down.
        """

    async def archive_conversation_workspace(
        self,
        sandbox_id: str,
        conversation_id: str | None = None,
        workspace_path: str | None = None,
    ) -> bool:
        """Archive one conversation's workspace; return whether delete may proceed.

        Default no-op (returns True) for backends that do not archive; overridden
        by RemoteSandboxService. The conversation-delete finalizer calls this
        before ``delete_sandbox`` so the workspace is captured while the runtime is
        still up. ``workspace_path`` is the path pinned at creation. Returns False
        only when archiving is REQUIRED and failed, so the caller leaves the
        sandbox up for a later (idle-reap) capture.
        """
        return True

    async def pause_old_sandboxes(
        self, max_num_sandboxes: int, exclude_id: str | None = None
    ) -> list[str]:
        """Pause the oldest sandboxes if there are more than max_num_sandboxes running.
        In a multi user environment, this will pause sandboxes only for the current user.

        Args:
            max_num_sandboxes: Maximum number of sandboxes to keep running
            exclude_id: A sandbox that is never counted or paused, such as one
                being resumed

        Returns:
            List of sandbox IDs that were paused
        """
        if max_num_sandboxes < 0:
            raise ValueError('max_num_sandboxes must not be negative')

        # Get all running sandboxes (iterate through all pages)
        running_sandboxes = []
        async for sandbox in page_iterator(self.search_sandboxes, limit=100):
            if sandbox.id == exclude_id:
                continue
            if sandbox.status == SandboxStatus.RUNNING:
                running_sandboxes.append(sandbox)

        # If we're within the limit, no cleanup needed
        if len(running_sandboxes) <= max_num_sandboxes:
            return []

        # Sort by creation time (oldest first)
        running_sandboxes.sort(key=lambda x: x.created_at)

        # Determine how many to pause
        num_to_pause = len(running_sandboxes) - max_num_sandboxes
        sandboxes_to_pause = running_sandboxes[:num_to_pause]

        # Stop the oldest sandboxes
        paused_sandbox_ids = []
        for sandbox in sandboxes_to_pause:
            try:
                success = await self.pause_sandbox(sandbox.id)
                if success:
                    paused_sandbox_ids.append(sandbox.id)
            except Exception:
                # Continue trying to pause other sandboxes even if one fails
                pass

        return paused_sandbox_ids


class SandboxServiceInjector(DiscriminatedUnionMixin, Injector[SandboxService], ABC):
    # Its ``StoredSandbox.backend``. None when its sandboxes have no rows.
    backend: ClassVar[str | None] = None

    # The specs of a provider that is not the active one. The active provider
    # uses the specs the deployment configures.
    _sandbox_spec: SandboxSpecServiceInjector | None = PrivateAttr(default=None)

    def sandbox_spec_service(
        self, state: InjectorState, request: Request | None = None
    ) -> AbstractAsyncContextManager[SandboxSpecService]:
        """The specs this provider's sandboxes start from."""
        if self._sandbox_spec is not None:
            return self._sandbox_spec.context(state, request)
        # Define inline to prevent circular lookup
        from openhands.app_server.config import get_sandbox_spec_service

        return get_sandbox_spec_service(state, request)

    def internal_sandbox_url(self, url: str) -> str | None:
        """The app server's own address for a public sandbox URL, if there is one."""
        return None

    @property
    def local_backend(self) -> str | None:
        """Its ``StoredSandbox.backend``, if it runs sandboxes on this Docker host."""
        return None
