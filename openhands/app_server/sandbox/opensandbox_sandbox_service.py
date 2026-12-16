import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import timedelta
from posixpath import dirname
from typing import Any, AsyncGenerator, ClassVar
from urllib.parse import urlsplit

import base62
from fastapi import Request
from opensandbox import Sandbox
from opensandbox.exceptions import SandboxException
from opensandbox.models.sandboxes import SandboxFilter, SandboxState
from opensandbox.models.sandboxes import SandboxInfo as OpenSandboxInfo
from pydantic import Field, SecretStr, model_validator

from openhands.app_server.errors import SandboxDeleteRetryError, SandboxError
from openhands.app_server.sandbox.agent_server_init import (
    init_signing_keys,
    initialize_agent_server,
    wait_until_dormant,
)
from openhands.app_server.sandbox.daily_sandbox_quota import DailySandboxQuotaMixin
from openhands.app_server.sandbox.instance_limits import instance_sandbox_limit
from openhands.app_server.sandbox.managed_sandbox_service import (
    ManagedSandboxService,
    ManagedSandboxServiceInjector,
    ProviderOutcome,
)
from openhands.app_server.sandbox.opensandbox_api import (
    MANAGED_METADATA_KEY,
    OpenSandboxApi,
    is_busy,
    is_not_found,
)
from openhands.app_server.sandbox.opensandbox_sandbox_spec_service import (
    AGENT_SERVER_START_COMMAND,
    OpenSandboxRuntime,
    OpenSandboxSandboxSpecInfo,
    get_opensandbox_runtime,
)
from openhands.app_server.sandbox.opensandbox_templates import REBUILD_HINT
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
    VSCODE_BASE_PATH_VARIABLE,
    SandboxService,
)
from openhands.app_server.sandbox.sandbox_spec_models import (
    AgentProfileSandboxSpec,
    SandboxSpecInfo,
)
from openhands.app_server.sandbox.sandbox_spec_service import (
    SandboxSpecService,
    agent_profile_spec_lookup,
    get_agent_server_env,
    resolve_sandbox_spec,
)
from openhands.app_server.sandbox.sandbox_store import (
    CALLBACK_KEY_HEADER,
    OPENSANDBOX_BACKEND,
    LifecycleState,
    StoredSandbox,
    generate_callback_key,
    get_credential_org_id,
    get_stored_sandbox_by_callback_key,
    get_stored_sandbox_by_session_api_key,
    hash_callback_key,
    hash_session_api_key,
    require_user_id,
    sandbox_started_by,
    search_stored_sandboxes,
)
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.user.specifiy_user_context import ADMIN
from openhands.app_server.utils.docker_utils import (
    replace_url_origin,
    sandbox_url_for_app_server,
)
from openhands.app_server.utils.public_extension_policy import apply_public_skill_policy

_logger = logging.getLogger(__name__)

# The agent server keeps conversations and bash events here, outside the
# workspace the agent may serve on the app ports (OHE-3812).
STATE_DIR = '/var/openhands'
# A container runs as the image's user, who cannot create STATE_DIR.
DOCKER_STATE_DIR = '/home/openhands/.agent-server'

# Ownership itself lives in the sandbox table.
CREATED_BY_USER_ID_METADATA_KEY = 'oh-user-id'

# What a sandbox gets when OpenSandbox starts it from an image. A template has
# its own size.
DOCKER_RESOURCES = {'cpu': '2', 'memory': '4Gi'}

WORKER_1_PORT = 8011
WORKER_2_PORT = 8012

WEBHOOK_FLUSH_DELAY_SECONDS = 1.0

STATUS_MAPPING = {
    SandboxState.PENDING: SandboxStatus.STARTING,
    SandboxState.RUNNING: SandboxStatus.RUNNING,
    SandboxState.PAUSING: SandboxStatus.PAUSED,
    SandboxState.PAUSED: SandboxStatus.PAUSED,
    SandboxState.STOPPING: SandboxStatus.MISSING,
    SandboxState.TERMINATED: SandboxStatus.MISSING,
    SandboxState.FAILED: SandboxStatus.ERROR,
    # The server also reports this state, but the SDK has no constant for it.
    'Resuming': SandboxStatus.STARTING,
}


def _as_opensandbox_spec(sandbox_spec: SandboxSpecInfo) -> OpenSandboxSandboxSpecInfo:
    """Narrow a spec to the OpenSandbox shape, filling defaults for a plain spec."""
    if isinstance(sandbox_spec, OpenSandboxSandboxSpecInfo):
        return sandbox_spec
    return OpenSandboxSandboxSpecInfo(**sandbox_spec.model_dump())


def _to_sandbox_record(stored_sandbox: StoredSandbox) -> SandboxRecord:
    # A resumed sandbox has the same session key, so the hash stays in the row.
    # The agent token has to stop working while the sandbox is paused.
    running = stored_sandbox.lifecycle_state == LifecycleState.RUNNING
    return SandboxRecord(
        id=stored_sandbox.id,
        created_by_user_id=stored_sandbox.created_by_user_id,
        credential_org_id=stored_sandbox.credential_org_id,
        has_callback_key=stored_sandbox.callback_key_hash is not None,
        sandbox_permission_level=stored_sandbox.sandbox_permission_level,
        session_api_key_hash=stored_sandbox.session_api_key_hash if running else None,
    )


@dataclass
class OpenSandboxSandboxService(DailySandboxQuotaMixin, ManagedSandboxService):
    """Sandbox service backed by OpenSandbox's Fast Sandbox runtime.

    Each sandbox is a Firecracker microVM restored from a template's golden
    snapshot. The template boots the agent server in deferred-init mode, and
    ``start_sandbox`` completes the ``/api/init`` handshake before returning.
    Pause captures memory and disk to the artifact store, and resume may land
    on another node.

    Browsers and the app reach a sandbox port at ``sandbox_url_pattern``. The
    OpenSandbox ingress gateway routes that host, so it must run with
    ``--fast-sandbox-namespace``. The agent server authenticates every request
    with the session API key.

    With ``runtime`` set to ``docker`` each sandbox is a plain container started
    from an image, for trying OpenSandbox on a machine without KVM.
    """

    backend: ClassVar[str] = OPENSANDBOX_BACKEND
    egress_group_support: ClassVar[bool | None] = False
    supports_agent_token: ClassVar[bool] = True

    sandbox_spec_service: SandboxSpecService
    api: OpenSandboxApi
    sandbox_url_pattern: str
    runtime: OpenSandboxRuntime
    timeout_seconds: int
    ready_timeout_seconds: int
    init_timeout_seconds: int
    init_poll_interval: float
    resume_timeout_seconds: int
    jwt_service: JwtService
    web_url: str | None = None
    sandbox_web_url: str | None = None
    permitted_cors_origins: list[str] = field(default_factory=list)

    async def _get_info(self, sandbox_id: str) -> OpenSandboxInfo | None:
        """OpenSandbox's info for a sandbox, or None when it has no such one."""
        async with self.api.manager() as manager:
            try:
                return await manager.get_sandbox_info(sandbox_id)
            except SandboxException as exc:
                if is_not_found(exc):
                    return None
                raise SandboxError(
                    f'Could not read sandbox {sandbox_id}: {exc}'
                ) from exc

    async def _live_infos(self, wanted_ids: set[str]) -> dict[str, OpenSandboxInfo]:
        """Live state for the sandboxes on a page, indexed by id."""
        if not wanted_ids:
            return {}
        metadata = {MANAGED_METADATA_KEY: 'true'}
        if self.user_context != ADMIN:
            metadata[CREATED_BY_USER_ID_METADATA_KEY] = await require_user_id(
                self.user_context
            )
        found: dict[str, OpenSandboxInfo] = {}
        page = 1
        async with self.api.manager() as manager:
            while wanted_ids - found.keys():
                try:
                    result = await manager.list_sandbox_infos(
                        SandboxFilter(metadata=metadata, page=page, page_size=100)
                    )
                except SandboxException as exc:
                    raise SandboxError(f'Could not list sandboxes: {exc}') from exc
                for item in result.sandbox_infos:
                    if item.id in wanted_ids:
                        found[item.id] = item
                if not result.pagination.has_next_page:
                    break
                page += 1
        return found

    async def _get_spec(self, sandbox_spec_id: str) -> OpenSandboxSandboxSpecInfo:
        """The spec a sandbox was created from, or the default shape."""
        sandbox_spec = await self.sandbox_spec_service.get_sandbox_spec(sandbox_spec_id)
        if sandbox_spec is None:
            return OpenSandboxSandboxSpecInfo(id=sandbox_spec_id, command=None)
        return _as_opensandbox_spec(sandbox_spec)

    def _host_url(self, sandbox_id: str, port: int) -> str:
        return self.sandbox_url_pattern.format(sandbox_id=sandbox_id, port=port)

    def _exposed_urls(
        self,
        sandbox_id: str,
        sandbox_spec: OpenSandboxSandboxSpecInfo,
        session_api_key: str,
    ) -> list[ExposedUrl]:
        # The frontend replaces `tkn` with the token the agent server reports.
        vscode_url = (
            f'{self._host_url(sandbox_id, sandbox_spec.vscode_port)}'
            f'/?tkn={session_api_key}&folder={sandbox_spec.working_dir}'
        )
        return [
            ExposedUrl(
                name=AGENT_SERVER,
                url=self._host_url(sandbox_id, sandbox_spec.agent_server_port),
                port=sandbox_spec.agent_server_port,
            ),
            ExposedUrl(
                name=WORKER_1,
                url=self._host_url(sandbox_id, WORKER_1_PORT),
                port=WORKER_1_PORT,
            ),
            ExposedUrl(
                name=WORKER_2,
                url=self._host_url(sandbox_id, WORKER_2_PORT),
                port=WORKER_2_PORT,
            ),
            ExposedUrl(name=VSCODE, url=vscode_url, port=sandbox_spec.vscode_port),
        ]

    async def _to_sandbox_info(
        self,
        stored_sandbox: StoredSandbox,
        info: OpenSandboxInfo | None,
        session_api_key: str | None = None,
    ) -> SandboxInfo:
        """A SandboxInfo from the stored row plus its live OpenSandbox state."""
        status = (
            SandboxStatus.MISSING
            if info is None
            else STATUS_MAPPING.get(info.status.state, SandboxStatus.ERROR)
        )

        exposed_urls = None
        if status == SandboxStatus.RUNNING and session_api_key:
            sandbox_spec = await self._get_spec(stored_sandbox.sandbox_spec_id)
            exposed_urls = self._exposed_urls(
                stored_sandbox.id, sandbox_spec, session_api_key
            )
        else:
            session_api_key = None

        return SandboxInfo(
            id=stored_sandbox.id,
            created_by_user_id=stored_sandbox.created_by_user_id,
            credential_org_id=stored_sandbox.credential_org_id,
            started_by=sandbox_started_by(stored_sandbox),
            agent_profile_id=stored_sandbox.agent_profile_id,
            sandbox_permission_level=stored_sandbox.sandbox_permission_level,
            sandbox_spec_id=stored_sandbox.sandbox_spec_id,
            sandbox_image=stored_sandbox.sandbox_image,
            status=status,
            session_api_key=session_api_key,
            exposed_urls=exposed_urls,
            created_at=stored_sandbox.created_at,
        )

    @staticmethod
    def _raw_key(stored_sandbox: StoredSandbox) -> str | None:
        key = stored_sandbox.session_api_key
        return key.get_secret_value() if key else None

    async def search_sandboxes(
        self,
        page_id: str | None = None,
        limit: int = 100,
    ) -> SandboxPage:
        page = await search_stored_sandboxes(
            self.db_session, self.user_context, OPENSANDBOX_BACKEND, page_id, limit
        )
        infos = await self._live_infos({row.id for row in page.items})
        sandboxes = await asyncio.gather(
            *[
                self._to_sandbox_info(
                    stored_sandbox,
                    infos.get(stored_sandbox.id),
                    self._raw_key(stored_sandbox),
                )
                for stored_sandbox in page.items
            ]
        )
        return SandboxPage(items=list(sandboxes), next_page_id=page.next_page_id)

    async def get_sandbox(self, sandbox_id: str) -> SandboxInfo | None:
        stored_sandbox = await self._get_stored_sandbox(sandbox_id)
        if stored_sandbox is None:
            return None
        return await self._to_sandbox_info(
            stored_sandbox,
            await self._get_info(sandbox_id),
            self._raw_key(stored_sandbox),
        )

    async def get_sandbox_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxInfo | None:
        stored_sandbox = await get_stored_sandbox_by_session_api_key(
            self.db_session, self.user_context, OPENSANDBOX_BACKEND, session_api_key
        )
        if stored_sandbox is None:
            return None
        return await self._to_sandbox_info(
            stored_sandbox,
            await self._get_info(stored_sandbox.id),
            self._raw_key(stored_sandbox),
        )

    async def get_sandbox_record_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxRecord | None:
        """Sandbox identity by session API key, with no OpenSandbox call."""
        stored_sandbox = await get_stored_sandbox_by_session_api_key(
            self.db_session, self.user_context, OPENSANDBOX_BACKEND, session_api_key
        )
        return _to_sandbox_record(stored_sandbox) if stored_sandbox else None

    async def get_sandbox_record_by_callback_key(
        self, callback_key: str
    ) -> SandboxRecord | None:
        """Sandbox identity by webhook key, with no OpenSandbox call."""
        stored_sandbox = await get_stored_sandbox_by_callback_key(
            self.db_session, self.user_context, OPENSANDBOX_BACKEND, callback_key
        )
        return _to_sandbox_record(stored_sandbox) if stored_sandbox else None

    async def get_sandbox_record(self, sandbox_id: str) -> SandboxRecord | None:
        """Sandbox identity by id, with no OpenSandbox call."""
        stored_sandbox = await self._get_stored_sandbox(sandbox_id)
        return _to_sandbox_record(stored_sandbox) if stored_sandbox else None

    async def start_sandbox(
        self,
        sandbox_spec_id: str | None = None,
        sandbox_id: str | None = None,
        extra_env: dict[str, str] | None = None,
        started_by: SandboxStartedBy = SandboxStartedBy.SANDBOX_API,
        profile_sandbox: AgentProfileSandboxSpec | None = None,
    ) -> SandboxInfo:
        """Restore a sandbox from its template and initialize its agent server.

        ``sandbox_id`` is ignored: OpenSandbox assigns the id.
        """
        user_id = await require_user_id(self.user_context)
        sandbox_spec = _as_opensandbox_spec(
            await resolve_sandbox_spec(
                sandbox_spec_id,
                self.sandbox_spec_service,
                _logger,
                agent_profile_spec_lookup(self.user_context, profile_sandbox),
                profile_spec_fallback=self.egress_group_support is False,
            )
        )
        if (
            self.runtime == OpenSandboxRuntime.FAST_SANDBOX
            and not sandbox_spec.template_id
        ):
            raise SandboxError(
                f'Sandbox spec {sandbox_spec.id!r} has no template yet. Its build is '
                'still running, or it failed. A super admin can see which on the '
                'Sandbox Specs page.',
                status_code=503,
            )
        quota_reserved = await self._reserve_daily_sandbox_quota(user_id)
        try:
            return await self._start_from_template(
                sandbox_spec, user_id, extra_env, started_by, profile_sandbox
            )
        except BaseException:
            if quota_reserved:
                await self._release_daily_sandbox_quota(user_id)
            raise

    async def _start_from_template(
        self,
        sandbox_spec: OpenSandboxSandboxSpecInfo,
        user_id: str,
        extra_env: dict[str, str] | None,
        started_by: SandboxStartedBy,
        profile_sandbox: AgentProfileSandboxSpec | None,
    ) -> SandboxInfo:
        credential_org_id = await get_credential_org_id(self.user_context)
        await self.pause_old_sandboxes(
            await instance_sandbox_limit(self.max_num_sandboxes, self.db_session) - 1
        )

        metadata = {
            MANAGED_METADATA_KEY: 'true',
            CREATED_BY_USER_ID_METADATA_KEY: user_id,
        }
        deadline = time.monotonic() + self.resume_timeout_seconds
        while True:
            try:
                sandbox = await self._create_at_provider(sandbox_spec, metadata)
                break
            except SandboxException as exc:
                if is_busy(exc) and time.monotonic() < deadline:
                    await asyncio.sleep(1)
                    continue
                _logger.exception('Failed to create sandbox', stack_info=True)
                raise SandboxError(f'Failed to start sandbox: {exc}') from exc
        new_sandbox_id = sandbox.id
        await sandbox.close()

        session_api_key = base62.encodebytes(os.urandom(32))
        # Held only here and in the VM. The database gets its hash.
        callback_key = generate_callback_key() if self._webhook_url() else None
        permission_level = profile_sandbox.permission_level if profile_sandbox else None
        stored_sandbox = self._new_stored_sandbox(
            id=new_sandbox_id,
            created_by_user_id=user_id,
            credential_org_id=credential_org_id,
            started_by=started_by.value,
            agent_profile_id=profile_sandbox.profile_id if profile_sandbox else None,
            sandbox_permission_level=permission_level,
            sandbox_spec_id=sandbox_spec.id,
            sandbox_image=sandbox_spec.image,
            callback_key_hash=hash_callback_key(callback_key) if callback_key else None,
            session_api_key_hash=hash_session_api_key(session_api_key),
            session_api_key=SecretStr(session_api_key),
        )
        try:
            self.db_session.add(stored_sandbox)
            await self.db_session.flush()
            await self._initialize_agent_server(
                new_sandbox_id,
                sandbox_spec,
                session_api_key,
                callback_key,
                extra_env=extra_env,
            )
        except BaseException:
            # Init is never retried. A restore is fast, so a failed sandbox is
            # thrown away.
            await self._kill_quietly(new_sandbox_id)
            raise

        return SandboxInfo(
            id=new_sandbox_id,
            created_by_user_id=user_id,
            credential_org_id=credential_org_id,
            started_by=started_by,
            agent_profile_id=profile_sandbox.profile_id if profile_sandbox else None,
            sandbox_permission_level=permission_level,
            sandbox_spec_id=sandbox_spec.id,
            sandbox_image=sandbox_spec.image,
            status=SandboxStatus.RUNNING,
            session_api_key=session_api_key,
            exposed_urls=self._exposed_urls(
                new_sandbox_id, sandbox_spec, session_api_key
            ),
            created_at=stored_sandbox.created_at,
        )

    async def _create_at_provider(
        self, sandbox_spec: OpenSandboxSandboxSpecInfo, metadata: dict[str, str]
    ) -> Sandbox:
        options: dict[str, Any] = {
            'timeout': timedelta(seconds=self.timeout_seconds),
            'ready_timeout': timedelta(seconds=self.ready_timeout_seconds),
            'metadata': metadata,
            'connection_config': self.api.connection_config(),
            # The agent server's init state is the readiness signal.
            'skip_health_check': True,
        }
        if self.runtime == OpenSandboxRuntime.FAST_SANDBOX:
            assert sandbox_spec.template_id
            return await Sandbox.create_from_template(
                sandbox_spec.template_id, **options
            )
        return await Sandbox.create(
            sandbox_spec.image or sandbox_spec.id,
            entrypoint=['/bin/sh', '-c', self._start_command(sandbox_spec)],
            env={
                'OH_DEFERRED_INIT': '1',
                **init_signing_keys(self.jwt_service)[0].template_env(),
            },
            resource=DOCKER_RESOURCES,
            **options,
        )

    def _start_command(self, sandbox_spec: OpenSandboxSandboxSpecInfo) -> str:
        # Behind a proxy that routes by path, VS Code has to know its path when
        # it starts. OpenSandbox sets OPENSANDBOX_ID in the container.
        vscode_url = self._host_url('$OPENSANDBOX_ID', sandbox_spec.vscode_port)
        vscode_path = urlsplit(vscode_url).path.rstrip('/')
        return (
            f'export {VSCODE_BASE_PATH_VARIABLE}="{vscode_path}"; '
            f'{AGENT_SERVER_START_COMMAND}'
        )

    async def _kill_quietly(self, sandbox_id: str) -> None:
        try:
            async with self.api.manager() as manager:
                await manager.kill_sandbox(sandbox_id)
        except Exception:
            _logger.warning(f'Could not kill sandbox {sandbox_id} after a failed init')

    async def _initialize_agent_server(
        self,
        sandbox_id: str,
        sandbox_spec: OpenSandboxSandboxSpecInfo,
        session_api_key: str,
        callback_key: str | None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        """Wait for the dormant agent server and hand it its runtime config."""
        agent_server_url = sandbox_url_for_app_server(
            self._host_url(sandbox_id, sandbox_spec.agent_server_port)
        )
        await wait_until_dormant(
            self.httpx_client,
            agent_server_url,
            self.init_timeout_seconds,
            self.init_poll_interval,
        )
        body = self._build_init_request(
            sandbox_spec, session_api_key, callback_key, extra_env
        )
        await apply_public_skill_policy(body['env'], self.db_session)
        await initialize_agent_server(
            self.httpx_client,
            agent_server_url,
            body,
            self.jwt_service,
            template=f'The template of sandbox spec {sandbox_spec.id!r}',
            rebuild_hint=REBUILD_HINT,
        )

    def _build_init_request(
        self,
        sandbox_spec: OpenSandboxSandboxSpecInfo,
        session_api_key: str,
        callback_key: str | None,
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """The ``POST /api/init`` body."""
        working_dir = sandbox_spec.working_dir.rstrip('/')
        workspace_dir = dirname(working_dir)
        if workspace_dir in ('', '/'):
            workspace_dir = working_dir
        state_dir = (
            DOCKER_STATE_DIR if self.runtime == OpenSandboxRuntime.DOCKER else STATE_DIR
        )
        body: dict[str, Any] = {
            'session_api_keys': [session_api_key],
            'secret_key': base62.encodebytes(os.urandom(32)),
            'conversations_path': f'{state_dir}/conversations',
            'bash_events_dir': f'{state_dir}/bash_events',
            'conversation_worktree_root': f'{workspace_dir}/worktrees',
            'env': {
                WORKER_1: str(WORKER_1_PORT),
                WORKER_2: str(WORKER_2_PORT),
                **sandbox_spec.initial_env,
                **get_agent_server_env(),
            },
        }
        body['env'].update(self._lifecycle_env())
        if extra_env:
            body['env'].update(extra_env)

        cors_origins = []
        if self.web_url:
            cors_origins.append(self.web_url)
        cors_origins.extend(self.permitted_cors_origins)
        if cors_origins:
            body['allow_cors_origins'] = list(dict.fromkeys(cors_origins))

        if callback_key:
            # A short flush delay tells the app quickly that a turn ended, which
            # the pause-when-idle mode relies on.
            body['webhooks'] = [
                {
                    'base_url': self._webhook_url(),
                    'headers': {CALLBACK_KEY_HEADER: callback_key},
                    'flush_delay': WEBHOOK_FLUSH_DELAY_SECONDS,
                }
            ]
        return body

    def _webhook_url(self) -> str | None:
        base_url = (self.sandbox_web_url or self.web_url or '').rstrip('/')
        return f'{base_url}/api/v1/webhooks' if base_url else None

    async def _wait_for_state(self, sandbox_id: str, state: str) -> bool:
        deadline = time.monotonic() + self.resume_timeout_seconds
        while time.monotonic() < deadline:
            info = await self._get_info(sandbox_id)
            if info is None or info.status.state == SandboxState.FAILED:
                return False
            if info.status.state == state:
                return True
            await asyncio.sleep(0.2)
        return False

    async def _resume_at_provider(
        self, stored_sandbox: StoredSandbox
    ) -> ProviderOutcome:
        """Resume the microVM from its checkpoint, possibly on another node.

        The agent server comes back from the memory snapshot holding the same
        session API key, so nothing is re-issued.
        """
        sandbox_id = stored_sandbox.id
        info = await self._get_info(sandbox_id)
        if info is None:
            return ProviderOutcome.FAILED
        state = info.status.state
        if state == SandboxState.RUNNING:
            return ProviderOutcome.ALREADY_DONE
        if state == SandboxState.PAUSING:
            if not await self._wait_for_state(sandbox_id, SandboxState.PAUSED):
                return ProviderOutcome.FAILED
        elif state != SandboxState.PAUSED:
            return ProviderOutcome.SKIPPED
        # While its checkpoint uploads, a sandbox can only resume on the node
        # that took the checkpoint. If that node is full, OpenSandbox answers
        # 429 until the upload finishes and another node can take it.
        deadline = time.monotonic() + self.resume_timeout_seconds
        while True:
            try:
                async with self.api.manager() as manager:
                    await manager.resume_sandbox(sandbox_id)
                break
            except SandboxException as exc:
                if is_busy(exc) and time.monotonic() < deadline:
                    await asyncio.sleep(1)
                    continue
                _logger.exception(
                    f'Error resuming sandbox {sandbox_id}', stack_info=True
                )
                return ProviderOutcome.FAILED
        if not await self._wait_for_state(sandbox_id, SandboxState.RUNNING):
            _logger.error(f'Sandbox {sandbox_id} did not resume')
            return ProviderOutcome.FAILED
        return ProviderOutcome.CHANGED

    async def _pause_at_provider(
        self, stored_sandbox: StoredSandbox
    ) -> ProviderOutcome:
        """Pause the microVM. OpenSandbox checkpoints memory and disk."""
        sandbox_id = stored_sandbox.id
        info = await self._get_info(sandbox_id)
        if info is None:
            return ProviderOutcome.FAILED
        state = info.status.state
        if state in (SandboxState.PAUSED, SandboxState.PAUSING):
            return ProviderOutcome.ALREADY_DONE
        if state != SandboxState.RUNNING:
            return ProviderOutcome.SKIPPED
        try:
            async with self.api.manager() as manager:
                await manager.pause_sandbox(sandbox_id)
        except SandboxException:
            _logger.exception(f'Error pausing sandbox {sandbox_id}', stack_info=True)
            return ProviderOutcome.FAILED
        return ProviderOutcome.CHANGED

    async def _delete_at_provider(self, stored_sandbox: StoredSandbox) -> None:
        sandbox_id = stored_sandbox.id
        try:
            async with self.api.manager() as manager:
                await manager.kill_sandbox(sandbox_id)
        except SandboxException as exc:
            if is_not_found(exc):
                _logger.info(f'Sandbox {sandbox_id} already gone; removing row')
                return
            _logger.exception(f'Error deleting sandbox {sandbox_id}', stack_info=True)
            raise SandboxDeleteRetryError(
                f'Could not complete delete for sandbox {sandbox_id}: {exc}'
            ) from exc


class OpenSandboxSandboxServiceInjector(ManagedSandboxServiceInjector):
    """Dependency injector for OpenSandbox sandbox services."""

    backend: ClassVar[str] = OPENSANDBOX_BACKEND

    api_domain: str = Field(
        default_factory=lambda: os.getenv('OPENSANDBOX_DOMAIN', ''),
        description=(
            'Host and port of the OpenSandbox lifecycle server, for example '
            'opensandbox-server.opensandbox-system.svc:80. Defaults to the '
            'OPENSANDBOX_DOMAIN env var.'
        ),
    )
    api_protocol: str = Field(
        default_factory=lambda: os.getenv('OPENSANDBOX_PROTOCOL', 'http'),
        description='http or https, for the lifecycle server.',
    )
    api_key: str = Field(
        default_factory=lambda: os.getenv('OPENSANDBOX_API_KEY', ''),
        description='The lifecycle server API key. Defaults to OPENSANDBOX_API_KEY.',
    )
    sandbox_url_pattern: str = Field(
        default_factory=lambda: os.getenv('OPENSANDBOX_SANDBOX_URL_PATTERN', ''),
        description=(
            'The URL of a sandbox port, with {sandbox_id} and {port}. The ingress '
            'gateway routes https://{sandbox_id}-{port}.<wildcard domain>. Defaults '
            'to OPENSANDBOX_SANDBOX_URL_PATTERN.'
        ),
    )
    sandbox_internal_url: str | None = Field(
        default_factory=lambda: os.getenv('OPENSANDBOX_SANDBOX_INTERNAL_URL') or None,
        description=(
            'URL the app server uses to reach sandboxes. It replaces the origin of '
            'sandbox_url_pattern, which is the address browsers use. Defaults to '
            'OPENSANDBOX_SANDBOX_INTERNAL_URL.'
        ),
    )
    runtime: OpenSandboxRuntime = Field(
        default_factory=get_opensandbox_runtime,
        description=(
            "'fast-sandbox' starts microVMs from templates. 'docker' starts plain "
            'containers from an image, for a local trial. Defaults to '
            'OPENSANDBOX_RUNTIME.'
        ),
    )
    template_publish: str = Field(
        default_factory=lambda: os.getenv('OPENSANDBOX_TEMPLATE_PUBLISH', ''),
        description=(
            'Where OpenSandbox stores the templates the app builds: '
            'oci://registry/repository, or s3://bucket/prefix. Defaults to '
            'OPENSANDBOX_TEMPLATE_PUBLISH.'
        ),
    )
    timeout_seconds: int = Field(
        default=30 * 24 * 3600,
        description=(
            'Sandbox lifetime. OpenSandbox requires one in template mode; the '
            "app's lifecycle rules delete sandboxes well before it."
        ),
    )
    max_num_sandboxes: int = Field(
        default_factory=lambda: int(os.getenv('OPENSANDBOX_MAX_NUM_SANDBOXES', '10')),
        description='Maximum number of sandboxes allowed to run simultaneously',
    )
    ready_timeout_seconds: int = Field(
        default=60,
        description='How long to wait for OpenSandbox to publish a new sandbox.',
    )
    init_timeout_seconds: int = Field(
        default=120,
        description='How long to wait for a new agent server to reach dormant.',
    )
    init_poll_interval: float = Field(
        default=0.5,
        description='Seconds between polls while waiting for a dormant agent server',
    )
    resume_timeout_seconds: int = Field(
        default_factory=lambda: int(
            os.getenv('OPENSANDBOX_RESUME_TIMEOUT_SECONDS', '600')
        ),
        description=(
            'How long to wait for a paused sandbox to run again, or for a free '
            'slot when starting one.'
        ),
    )

    @model_validator(mode='after')
    def _templates_have_a_place(self) -> 'OpenSandboxSandboxServiceInjector':
        if (
            self.runtime == OpenSandboxRuntime.FAST_SANDBOX
            and not self.template_publish.startswith(('oci://', 's3://'))
        ):
            raise ValueError(
                'OPENSANDBOX_TEMPLATE_PUBLISH must be oci://registry/repository or '
                's3://bucket/prefix'
            )
        return self

    @property
    def api(self) -> OpenSandboxApi:
        return OpenSandboxApi(
            domain=self.api_domain, protocol=self.api_protocol, key=self.api_key
        )

    def internal_sandbox_url(self, url: str) -> str | None:
        return replace_url_origin(
            url, self.sandbox_url_pattern, self.sandbox_internal_url
        )

    @property
    def local_backend(self) -> str | None:
        on_docker = self.runtime == OpenSandboxRuntime.DOCKER
        return OPENSANDBOX_BACKEND if on_docker else None

    async def inject(
        self, state: InjectorState, request: Request | None = None
    ) -> AsyncGenerator[SandboxService, None]:
        # Define inline to prevent circular lookup
        from openhands.app_server.config import (
            get_db_session,
            get_global_config,
            get_httpx_client,
            get_jwt_service,
            get_user_context,
        )

        config = get_global_config()
        async with (
            get_user_context(state, request) as user_context,
            get_httpx_client(state, request) as httpx_client,
            self.sandbox_spec_service(state, request) as sandbox_spec_service,
            get_db_session(state, request) as db_session,
            get_jwt_service(state, request) as jwt_service,
        ):
            yield OpenSandboxSandboxService(
                sandbox_spec_service=sandbox_spec_service,
                user_context=user_context,
                httpx_client=httpx_client,
                db_session=db_session,
                api=self.api,
                sandbox_url_pattern=self.sandbox_url_pattern,
                runtime=self.runtime,
                timeout_seconds=self.timeout_seconds,
                max_num_sandboxes=self.max_num_sandboxes,
                ready_timeout_seconds=self.ready_timeout_seconds,
                init_timeout_seconds=self.init_timeout_seconds,
                init_poll_interval=self.init_poll_interval,
                resume_timeout_seconds=self.resume_timeout_seconds,
                jwt_service=jwt_service,
                web_url=config.web_url,
                sandbox_web_url=config.sandbox_web_url,
                permitted_cors_origins=config.permitted_cors_origins,
                lifecycle=self.lifecycle,
            )
