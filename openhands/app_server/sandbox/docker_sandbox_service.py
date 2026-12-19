import asyncio
import logging
import os
import socket
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import AsyncGenerator, ClassVar
from urllib.parse import urlparse

import base62
import docker
from docker.errors import APIError, NotFound
from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from openhands.agent_server.utils import utc_now
from openhands.app_server.errors import SandboxDeleteRetryError, SandboxError
from openhands.app_server.sandbox import workspace_archive
from openhands.app_server.sandbox.docker_sandbox_spec_service import get_docker_client
from openhands.app_server.sandbox.instance_limits import instance_sandbox_limit
from openhands.app_server.sandbox.managed_sandbox_service import (
    ManagedSandboxService,
    ManagedSandboxServiceInjector,
    ProviderOutcome,
)
from openhands.app_server.sandbox.org_observability_env import apply_org_observability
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
    LLM_API_KEY_REFRESH_BASE_URLS_VARIABLE,
    LLM_API_KEY_REFRESH_HEADERS_VALUE,
    LLM_API_KEY_REFRESH_HEADERS_VARIABLE,
    LLM_API_KEY_REFRESH_URL_VARIABLE,
    SESSION_API_KEY_VARIABLE,
    WEBHOOK_CALLBACK_VARIABLE,
    SandboxService,
)
from openhands.app_server.sandbox.sandbox_spec_models import AgentProfileSandboxSpec
from openhands.app_server.sandbox.sandbox_spec_service import (
    SandboxSpecService,
    agent_profile_spec_lookup,
    resolve_sandbox_spec,
)
from openhands.app_server.sandbox.sandbox_store import (
    DOCKER_BACKEND,
    StoredSandbox,
    get_credential_org_id,
    get_stored_sandbox_by_session_api_key,
    hash_session_api_key,
    mark_running,
    require_user_id,
    sandbox_started_by,
    search_stored_sandboxes,
)
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.settings.settings_models import (
    SandboxGroupingStrategy,
    grouped_workspace_dir,
)
from openhands.app_server.utils import customer_gateway_hooks
from openhands.app_server.utils.docker_utils import sandbox_url_for_app_server
from openhands.app_server.utils.public_extension_policy import apply_public_skill_policy

_logger = logging.getLogger(__name__)
STARTUP_GRACE_SECONDS = 15
STOP_TIMEOUT_SECONDS = 10
MAX_PORT_ATTEMPTS = 100
# How long archive_conversation_workspace waits for a resumed container's
# agent-server to answer its health check before treating the capture as failed.
ARCHIVE_RESUME_HEALTH_TIMEOUT_SECONDS = 60
# The agent server passes this to openvscode-server as --server-base-path.
VSCODE_BASE_PATH_VARIABLE = 'OH_VSCODE_BASE_PATH'

# Ownership lives in the sandbox table (see `sandbox_store`). These labels tag
# managed containers so that one with no row can be found.
MANAGED_LABEL = 'openhands.managed'
SANDBOX_SPEC_ID_LABEL = 'openhands.sandbox_spec_id'
CREATED_BY_USER_ID_LABEL = 'openhands.created_by_user_id'


def _get_use_host_network_default() -> bool:
    """Get the default value for use_host_network from environment variables.

    This function is called at runtime (not at class definition time) to ensure
    that environment variable changes are picked up correctly.
    """
    value = os.getenv('AGENT_SERVER_USE_HOST_NETWORK', '')
    return value.lower() in ('true', '1', 'yes')


def _get_network_default() -> str | None:
    """Get the default Docker network for sandbox containers from the environment."""
    return os.getenv('SANDBOX_DOCKER_NETWORK') or None


def _get_internal_url_default() -> str | None:
    """Get SANDBOX_INTERNAL_URL, the URL the app server uses to reach sandboxes."""
    return os.getenv('SANDBOX_INTERNAL_URL') or None


def _get_kvm_enabled_default() -> bool:
    """Get the default value for kvm_enabled from environment variables."""
    value = os.getenv('SANDBOX_KVM_ENABLED', '')
    return value.lower() in ('true', '1', 'yes')


class VolumeMount(BaseModel):
    """Mounted volume within the container."""

    host_path: str
    container_path: str
    mode: str = 'rw'

    model_config = ConfigDict(frozen=True)


class ExposedPort(BaseModel):
    """Exposed port within container to be matched to a free port on the host."""

    name: str
    description: str
    container_port: int = 8000

    model_config = ConfigDict(frozen=True)


@dataclass
class DockerSandboxService(ManagedSandboxService):
    """Sandbox service built on docker.

    The Docker API does not currently support async operations, so some of these operations will block.
    Given that the docker API is intended for local use on a single machine, this is probably acceptable.
    """

    backend: ClassVar[str] = DOCKER_BACKEND
    egress_group_support: ClassVar[bool | None] = False

    sandbox_spec_service: SandboxSpecService
    container_name_prefix: str
    host_port: int
    container_url_pattern: str
    mounts: list[VolumeMount]
    exposed_ports: list[ExposedPort]
    health_check_path: str | None
    web_url: str | None = None
    sandbox_web_url: str | None = None
    permitted_cors_origins: list[str] = field(default_factory=list)
    extra_hosts: dict[str, str] = field(default_factory=dict)
    docker_client: docker.DockerClient = field(default_factory=get_docker_client)
    startup_grace_seconds: int = STARTUP_GRACE_SECONDS
    use_host_network: bool = False
    network: str | None = None
    kvm_enabled: bool = False

    def _managed_containers_by_name(self) -> dict[str, object]:
        """Every managed container on the host, indexed by name.

        Ownership has already been decided by the query against the sandbox
        table, so this only supplies live status.
        """
        containers = self.docker_client.containers.list(
            all=True,
            filters={'label': f'{MANAGED_LABEL}=true'},
            # docker-py inspects each container after listing. One removed in
            # between is skipped rather than failing the whole page.
            ignore_removed=True,
        )
        # The name is the sandbox id. An unnamed container has no row to match.
        return {container.name: container for container in containers if container.name}

    def _get_container(self, sandbox_id: str):
        """Get a container by name, or None when the daemon has no such one.

        None makes the row report MISSING. Any other daemon error raises,
        because reporting MISSING during an outage would archive every live
        conversation.
        """
        try:
            return self.docker_client.containers.get(sandbox_id)
        except NotFound:
            return None
        except APIError as exc:
            raise SandboxError(f'Could not read container {sandbox_id}: {exc}') from exc

    def _reserved_host_ports(self) -> set[int]:
        """The host ports that managed containers bind, in any state.

        A stopped container binds its ports again when it starts, but the host
        sees them as free while it is stopped.
        """
        ports: set[int] = set()
        for container in self._managed_containers_by_name().values():
            host_config = container.attrs.get('HostConfig') or {}  # type: ignore[attr-defined]
            for bindings in (host_config.get('PortBindings') or {}).values():
                for binding in bindings or []:
                    # Empty when Docker picked the port itself.
                    if binding.get('HostPort'):
                        ports.add(int(binding['HostPort']))
        return ports

    def _find_unused_port(self, reserved: Collection[int] = ()) -> int:
        """Find a port that is free on the host and not in ``reserved``."""
        for _ in range(MAX_PORT_ATTEMPTS):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(('', 0))
                s.listen(1)
                port = s.getsockname()[1]
            if port not in reserved:
                return port
        raise SandboxError('Could not find a free host port')

    def _sandbox_url(self, sandbox_id: str, port: int) -> str:
        return self.container_url_pattern.format(port=port, sandbox_id=sandbox_id)

    def _docker_status_to_sandbox_status(self, docker_status: str) -> SandboxStatus:
        """Convert Docker container status to SandboxStatus."""
        status_mapping = {
            'running': SandboxStatus.RUNNING,
            'paused': SandboxStatus.PAUSED,
            # The stop button was pressed in the docker console
            'exited': SandboxStatus.PAUSED,
            'created': SandboxStatus.STARTING,
            'restarting': SandboxStatus.STARTING,
            'removing': SandboxStatus.MISSING,
            'dead': SandboxStatus.ERROR,
        }
        return status_mapping.get(docker_status.lower(), SandboxStatus.ERROR)

    def _get_container_env_vars(self, container) -> dict[str, str | None]:
        env_vars_list = container.attrs['Config']['Env']
        result = {}
        for env_var in env_vars_list:
            if '=' in env_var:
                key, value = env_var.split('=', 1)
                result[key] = value
            else:
                # Handle cases where an environment variable might not have a value
                result[env_var] = None
        return result

    async def _to_sandbox_info(
        self, stored_sandbox: StoredSandbox, container
    ) -> SandboxInfo:
        """Build a SandboxInfo from the stored row plus its live container.

        Identity comes from the row. The container supplies status, the
        session API key (only its hash is stored) and the port mappings. A row
        with no container is MISSING — the container was removed outside the
        app, and the conversation is archived.
        """
        if container is None:
            return SandboxInfo(
                id=stored_sandbox.id,
                created_by_user_id=stored_sandbox.created_by_user_id,
                credential_org_id=stored_sandbox.credential_org_id,
                started_by=sandbox_started_by(stored_sandbox),
                agent_profile_id=stored_sandbox.agent_profile_id,
                sandbox_spec_id=stored_sandbox.sandbox_spec_id,
                status=SandboxStatus.MISSING,
                session_api_key=None,
                exposed_urls=None,
                created_at=stored_sandbox.created_at,
            )

        status = self._docker_status_to_sandbox_status(container.status)

        # Get URL and session key for running containers
        exposed_urls = None
        session_api_key = None

        if status == SandboxStatus.RUNNING:
            # Get session API key first
            env = self._get_container_env_vars(container)
            session_api_key = env.get(SESSION_API_KEY_VARIABLE)

            # Host networking and a user-defined network reach the container
            # ports directly. The default bridge reaches them through the ports
            # published on the host. Podman reports NetworkMode 'bridge' for a
            # user-defined network, so the network is looked up by name in
            # NetworkSettings.Networks, which Docker and Podman both fill in.
            network_mode = container.attrs.get('HostConfig', {}).get('NetworkMode', '')
            network_settings = container.attrs.get('NetworkSettings', {})
            networks = network_settings.get('Networks') or {}
            public_ports: list[tuple[ExposedPort, int]] = []
            if network_mode == 'host' or (self.network and self.network in networks):
                public_ports = [(ep, ep.container_port) for ep in self.exposed_ports]
            else:
                port_bindings = network_settings.get('Ports') or {}
                for ep in self.exposed_ports:
                    host_bindings = port_bindings.get(f'{ep.container_port}/tcp')
                    if host_bindings:
                        public_ports.append((ep, int(host_bindings[0]['HostPort'])))

            exposed_urls = []
            for exposed_port, public_port in public_ports:
                url = self._sandbox_url(container.name, public_port)

                # VSCode URLs require the api_key and working dir
                if exposed_port.name == VSCODE:
                    url += f'/?tkn={session_api_key}&folder={container.attrs["Config"]["WorkingDir"]}'

                exposed_urls.append(
                    ExposedUrl(
                        name=exposed_port.name,
                        url=url,
                        port=exposed_port.container_port,
                    )
                )

        return SandboxInfo(
            id=stored_sandbox.id,
            created_by_user_id=stored_sandbox.created_by_user_id,
            credential_org_id=stored_sandbox.credential_org_id,
            started_by=sandbox_started_by(stored_sandbox),
            agent_profile_id=stored_sandbox.agent_profile_id,
            sandbox_spec_id=stored_sandbox.sandbox_spec_id,
            status=status,
            session_api_key=session_api_key,
            exposed_urls=exposed_urls,
            created_at=stored_sandbox.created_at,
        )

    async def _to_checked_sandbox_info(
        self, stored_sandbox: StoredSandbox, container
    ) -> SandboxInfo:
        sandbox_info = await self._to_sandbox_info(stored_sandbox, container)
        if self.health_check_path is not None and sandbox_info.exposed_urls:
            app_server_url = next(
                exposed_url.url
                for exposed_url in sandbox_info.exposed_urls
                if exposed_url.name == AGENT_SERVER
            )
            try:
                app_server_url = sandbox_url_for_app_server(app_server_url)

                response = await self.httpx_client.get(
                    f'{app_server_url}{self.health_check_path}'
                )
                response.raise_for_status()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Get the started_at from the docker container info and fallback to sandbox created_at
                try:
                    state = container.attrs['State']
                    started_at = datetime.fromisoformat(state['StartedAt'])
                except Exception:
                    _logger.debug('Error getting container start time')
                    started_at = sandbox_info.created_at

                # If the server has exceeded the startup grace period, it's an error
                if started_at < utc_now() - timedelta(
                    seconds=self.startup_grace_seconds
                ):
                    _logger.info(
                        f'Sandbox server not running: {app_server_url} : {exc}'
                    )
                    sandbox_info.status = SandboxStatus.ERROR
                else:
                    _logger.debug(
                        f'Sandbox server not yet available (still starting): '
                        f'{app_server_url} : {exc}'
                    )
                    sandbox_info.status = SandboxStatus.STARTING
                sandbox_info.exposed_urls = None
                sandbox_info.session_api_key = None
        return sandbox_info

    async def search_sandboxes(
        self,
        page_id: str | None = None,
        limit: int = 100,
    ) -> SandboxPage:
        """Search for sandboxes.

        One query against the sandbox table for the page, then one list of the
        managed containers for their live status.
        """
        page = await search_stored_sandboxes(
            self.db_session, self.user_context, DOCKER_BACKEND, page_id, limit
        )
        try:
            containers_by_name = self._managed_containers_by_name()
        except APIError as exc:
            # Not an empty page and not a page of MISSING: the first hides the
            # sandbox limit from `pause_old_sandboxes`, the second archives
            # every live conversation for the length of the outage.
            raise SandboxError(f'Could not list containers: {exc}') from exc

        items = [
            await self._to_checked_sandbox_info(
                stored_sandbox, containers_by_name.get(stored_sandbox.id)
            )
            for stored_sandbox in page.items
        ]
        return SandboxPage(items=items, next_page_id=page.next_page_id)

    async def get_sandbox(self, sandbox_id: str) -> SandboxInfo | None:
        """Get a single sandbox info."""
        stored_sandbox = await self._get_stored_sandbox(sandbox_id)
        if stored_sandbox is None:
            return None
        return await self._to_checked_sandbox_info(
            stored_sandbox, self._get_container(sandbox_id)
        )

    async def _get_stored_sandbox_by_session_api_key(
        self, session_api_key: str
    ) -> StoredSandbox | None:
        """Find the caller's sandbox holding the given session API key."""
        return await get_stored_sandbox_by_session_api_key(
            self.db_session, self.user_context, DOCKER_BACKEND, session_api_key
        )

    async def get_sandbox_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxInfo | None:
        """Get a single sandbox by session API key."""
        stored_sandbox = await self._get_stored_sandbox_by_session_api_key(
            session_api_key
        )
        if stored_sandbox is None:
            return None
        return await self._to_checked_sandbox_info(
            stored_sandbox, self._get_container(stored_sandbox.id)
        )

    async def get_sandbox_record_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxRecord | None:
        """Get persisted sandbox identity by session API key.

        An indexed lookup on the key hash, with no daemon call. This runs on
        the webhook path.
        """
        stored_sandbox = await self._get_stored_sandbox_by_session_api_key(
            session_api_key
        )
        if stored_sandbox is None:
            return None
        return SandboxRecord(
            id=stored_sandbox.id,
            created_by_user_id=stored_sandbox.created_by_user_id,
            credential_org_id=stored_sandbox.credential_org_id,
        )

    async def start_sandbox(
        self,
        sandbox_spec_id: str | None = None,
        sandbox_id: str | None = None,
        extra_env: dict[str, str] | None = None,
        started_by: SandboxStartedBy = SandboxStartedBy.SANDBOX_API,
        profile_sandbox: AgentProfileSandboxSpec | None = None,
    ) -> SandboxInfo:
        """Start a new sandbox."""
        # Every sandbox has an owner. Check before pause_old_sandboxes, which
        # would reach every user's sandboxes as ADMIN.
        user_id = await require_user_id(self.user_context)
        credential_org_id = await get_credential_org_id(self.user_context)

        limit = await instance_sandbox_limit(self.max_num_sandboxes, self.db_session)
        # Warn about port collision risk when using host network mode with multiple sandboxes
        if self.use_host_network and limit > 1:
            _logger.warning(
                'Host network mode is enabled with max_num_sandboxes > 1. '
                'Multiple sandboxes will attempt to bind to the same ports, '
                'which may cause port collision errors. Consider setting '
                'max_num_sandboxes=1 when using host network mode.'
            )

        sandbox_spec = await resolve_sandbox_spec(
            sandbox_spec_id,
            self.sandbox_spec_service,
            _logger,
            agent_profile_spec_lookup(self.user_context, profile_sandbox),
            profile_spec_fallback=self.egress_group_support is False,
        )

        # Enforce sandbox limits only after resolving the requested spec.
        await self.pause_old_sandboxes(limit - 1)

        # Generate a sandbox id if none was provided
        if sandbox_id is None:
            sandbox_id = base62.encodebytes(os.urandom(16))

        # Generate container name and session api key
        container_name = f'{self.container_name_prefix}{sandbox_id}'
        session_api_key = base62.encodebytes(os.urandom(32))

        # Prepare environment variables
        env_vars = sandbox_spec.initial_env.copy()
        if extra_env:
            env_vars.update(extra_env)
        await apply_public_skill_policy(env_vars, self.db_session)
        env_vars[SESSION_API_KEY_VARIABLE] = session_api_key
        app_url = (self.sandbox_web_url or '').rstrip('/') or (
            f'http://host.docker.internal:{self.host_port}'
        )
        env_vars[WEBHOOK_CALLBACK_VARIABLE] = f'{app_url}/api/v1/webhooks'
        env_vars.update(self._lifecycle_env())
        # Let a managed-proxy agent re-resolve its LiteLLM key on a 401 and retry
        # in place (#5189). The agent-server GETs the refresh URL and authenticates
        # with this sandbox's session key, passed as an X-Session-API-Key header.
        env_vars[LLM_API_KEY_REFRESH_URL_VARIABLE] = (
            f'{app_url}/api/keys/llm/managed/current'
        )
        env_vars[LLM_API_KEY_REFRESH_HEADERS_VARIABLE] = (
            LLM_API_KEY_REFRESH_HEADERS_VALUE
        )
        from server.constants import LITE_LLM_API_URL

        if LITE_LLM_API_URL:
            env_vars[LLM_API_KEY_REFRESH_BASE_URLS_VARIABLE] = LITE_LLM_API_URL
        env_vars = await customer_gateway_hooks.sandbox_environment(
            credential_org_id, env_vars
        )
        await apply_org_observability(env_vars, credential_org_id, self.db_session)

        # Set CORS origins for remote browser access when web_url is configured.
        # This allows the agent-server container to accept requests from the
        # frontend when running OpenHands on a remote machine.
        # Each origin gets its own indexed env var (OH_ALLOW_CORS_ORIGINS_0, _1, etc.)
        cors_origins: list[str] = []
        if self.web_url:
            cors_origins.append(self.web_url)
        cors_origins.extend(self.permitted_cors_origins)
        # Deduplicate while preserving order
        seen: set[str] = set()
        for origin in cors_origins:
            if origin not in seen:
                seen.add(origin)
                idx = len(seen) - 1
                env_vars[f'OH_ALLOW_CORS_ORIGINS_{idx}'] = origin

        # Prepare port mappings and add port environment variables
        # Host networking and a user-defined network reach the container ports
        # directly, so nothing is published on the host
        port_mappings: dict[int, int] | None = None
        if self.use_host_network or self.network:
            for exposed_port in self.exposed_ports:
                env_vars[exposed_port.name] = str(exposed_port.container_port)
        else:
            # Bridge network mode: map container ports to random host ports
            port_mappings = {}
            reserved_ports = self._reserved_host_ports()
            for exposed_port in self.exposed_ports:
                host_port = self._find_unused_port(reserved_ports)
                port_mappings[exposed_port.container_port] = host_port
                env_vars[exposed_port.name] = str(exposed_port.container_port)

        # When the URL pattern routes by path (a reverse proxy at
        # /runtime/{sandbox_id}/{port}), VS Code must know its path to build
        # asset URLs.
        vscode_port = next((p for p in self.exposed_ports if p.name == VSCODE), None)
        if vscode_port is not None:
            public_port = (
                port_mappings[vscode_port.container_port]
                if port_mappings is not None
                else vscode_port.container_port
            )
            base_path = urlparse(
                self._sandbox_url(container_name, public_port)
            ).path.rstrip('/')
            if base_path:
                env_vars[VSCODE_BASE_PATH_VARIABLE] = base_path

        # Labels tag the container so it can be found without a row. The row
        # below is the ownership record.
        labels = {
            MANAGED_LABEL: 'true',
            SANDBOX_SPEC_ID_LABEL: sandbox_spec.id,
            CREATED_BY_USER_ID_LABEL: user_id,
        }

        # The id is ours, so the row is written before the container exists.
        stored_sandbox = self._new_stored_sandbox(
            id=container_name,
            created_by_user_id=user_id,
            credential_org_id=credential_org_id,
            started_by=started_by.value,
            agent_profile_id=profile_sandbox.profile_id if profile_sandbox else None,
            sandbox_spec_id=sandbox_spec.id,
            session_api_key_hash=hash_session_api_key(session_api_key),
        )
        self.db_session.add(stored_sandbox)
        await self.db_session.flush()

        # Prepare volumes
        volumes = {
            mount.host_path: {
                'bind': mount.container_path,
                'mode': mount.mode,
            }
            for mount in self.mounts
        }

        # Determine network mode
        network_mode = 'host' if self.use_host_network else None

        if self.use_host_network:
            _logger.info(f'Starting sandbox {container_name} with host network mode')

        # Determine devices to pass through (e.g., /dev/kvm for hardware virtualization)
        devices = ['/dev/kvm:/dev/kvm:rwm'] if self.kvm_enabled else None

        if self.kvm_enabled:
            _logger.info(
                f'Starting sandbox {container_name} with KVM device passthrough'
            )

        try:
            # Create and start the container
            container = self.docker_client.containers.run(  # type: ignore[call-overload,misc]
                image=sandbox_spec.id,
                command=sandbox_spec.command,  # Use default command from image
                remove=False,
                name=container_name,
                environment=env_vars,
                ports=port_mappings,
                volumes=volumes,
                working_dir=sandbox_spec.working_dir,
                labels=labels,
                detach=True,
                # Use Docker's tini init process to ensure proper signal handling and reaping of
                # zombie child processes.
                init=True,
                # Allow agent-server containers to resolve host.docker.internal
                # and other custom hostnames for LAN deployments
                # Note: extra_hosts is not needed with host network mode
                extra_hosts=self.extra_hosts
                if self.extra_hosts and not self.use_host_network
                else None,
                # Network mode: 'host' for host networking, None for default bridge
                network_mode=network_mode,
                # A user-defined network lets the sandbox resolve the other
                # containers on it by name
                network=self.network if not self.use_host_network else None,
                # Device passthrough for KVM hardware virtualization
                devices=devices,
            )

            return await self._to_sandbox_info(stored_sandbox, container)

        except APIError as e:
            raise SandboxError('Failed to start container') from e

    async def _resume_at_provider(
        self, stored_sandbox: StoredSandbox
    ) -> ProviderOutcome:
        """Start or unfreeze the sandbox's container.

        The session API key is unchanged. Docker bakes it into the container
        environment at create, so rotating it means replacing the container
        and losing the workspace with it.
        """
        container = self._get_container(stored_sandbox.id)
        if container is None:
            return ProviderOutcome.FAILED
        try:
            if container.status == 'paused':
                container.unpause()
            elif container.status == 'exited':
                self._reattach_network(container)
                container.start()
            else:
                return ProviderOutcome.ALREADY_DONE
        except (NotFound, APIError):
            return ProviderOutcome.FAILED
        return ProviderOutcome.CHANGED

    def _reattach_network(self, container) -> None:
        """Move a stopped container onto the current network of the same name.

        ``docker compose down`` removes the network, and ``up`` creates a new
        one. A container still attached to the old one cannot start.
        """
        if not self.network or self.use_host_network:
            return
        network = self.docker_client.networks.get(self.network)
        networks = container.attrs.get('NetworkSettings', {}).get('Networks') or {}
        attached = networks.get(self.network)
        if attached and attached.get('NetworkID') == network.id:
            return
        if attached:
            network.disconnect(container, force=True)
        network.connect(container)

    async def _pause_at_provider(
        self, stored_sandbox: StoredSandbox
    ) -> ProviderOutcome:
        """Stop the sandbox's container.

        Stopping frees the sandbox's memory, where freezing it would not. The
        container keeps its filesystem, its port bindings and its environment,
        and ``_resume_at_provider`` starts it again. Processes the agent left
        running do not survive, just as on the k8s backend, where a pause
        deletes the pod.

        The key hash is kept. The container has the same key after resume, so
        clearing the hash would not revoke anything.
        """
        container = self._get_container(stored_sandbox.id)
        if container is None:
            return ProviderOutcome.FAILED
        try:
            if container.status == 'exited':
                return ProviderOutcome.ALREADY_DONE
            # A frozen container is one an earlier release paused.
            if container.status not in ('running', 'paused'):
                # Starting or dead: there is nothing to pause.
                return ProviderOutcome.SKIPPED
            # The agent server gets SIGTERM, then SIGKILL after the timeout.
            # The wait runs off the event loop.
            await asyncio.to_thread(container.stop, timeout=STOP_TIMEOUT_SECONDS)
        except (NotFound, APIError):
            return ProviderOutcome.FAILED
        return ProviderOutcome.CHANGED

    async def _delete_at_provider(self, stored_sandbox: StoredSandbox) -> None:
        """Stop and remove the sandbox's container.

        A container the daemon has already lost counts as deleted, so the row
        cannot outlive what it describes.
        """
        container = self._get_container(stored_sandbox.id)
        if container is None:
            return
        try:
            if container.status in ['running', 'paused']:
                container.stop(timeout=STOP_TIMEOUT_SECONDS)
            container.remove()
        except NotFound:
            # Removed under us.
            pass
        except APIError as exc:
            _logger.exception(
                f'Error deleting container {stored_sandbox.id}', stack_info=True
            )
            raise SandboxDeleteRetryError(
                f'Could not complete delete for sandbox {stored_sandbox.id}: {exc}'
            ) from exc

    async def _resolve_archive_path(
        self,
        stored_sandbox: StoredSandbox,
        conversation_id: str | None,
        workspace_path: str | None,
    ) -> str:
        """Path to archive: the value pinned at conversation creation if present,
        else rebuilt from the SAME base the clone used (the sandbox spec's
        ``working_dir``) plus the grouping nesting.

        Mirrors ``RemoteSandboxService._resolve_archive_path``: without a pinned
        path the layout is re-derived from live settings, which can disagree
        with creation if the user toggled the grouping strategy — a mismatch
        surfaces as an agent-server 404, never a misdirected capture. Raises
        only if no spec resolves at all.
        """
        if workspace_path:
            return workspace_path
        sandbox_spec = await self.sandbox_spec_service.resolve_existing_sandbox_spec(
            stored_sandbox.sandbox_spec_id, stored_sandbox.id
        )
        user_info = await self.user_context.get_user_info()
        grouping = (
            user_info.sandbox_grouping_strategy or SandboxGroupingStrategy.NO_GROUPING
        )
        return grouped_workspace_dir(
            sandbox_spec.working_dir, grouping, conversation_id or stored_sandbox.id
        )

    async def _resume_for_archive(
        self, stored_sandbox: StoredSandbox, container
    ) -> SandboxInfo | None:
        """Restart a paused/exited container so its agent-server can serve the
        archive endpoint, and wait for it to become healthy.

        ``_pause_at_provider`` stops the container (freeing its memory) and the
        lifecycle worker stops every idle sandbox, so a stopped container with
        an intact filesystem is the common delete-time state, not an edge case.
        The workspace survives the stop; restarting the container makes it
        reachable again. Returns the RUNNING ``SandboxInfo`` on success, or
        None if it could not be resumed (teardown gating then follows the
        REQUIRED setting). Never raises.
        """
        try:
            outcome = await self._resume_at_provider(stored_sandbox)
            if outcome == ProviderOutcome.FAILED:
                return None
            # The row must say RUNNING while the container runs, or the
            # lifecycle worker's idle/max-session rules never see a container
            # that teardown leaves behind (REQUIRED capture failure, or grouped
            # sandboxes with surviving sibling conversations).
            mark_running(stored_sandbox)
            deadline = time.monotonic() + ARCHIVE_RESUME_HEALTH_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                container.reload()
                sandbox_info = await self._to_sandbox_info(stored_sandbox, container)
                if sandbox_info.status == SandboxStatus.RUNNING:
                    if not sandbox_info.exposed_urls:
                        return sandbox_info
                    # A freshly started container reports running before the
                    # agent-server accepts connections; probe it so the archive
                    # fetch does not hit a dead socket.
                    agent_server_url = self._get_agent_server_url(sandbox_info)
                    health_path = self.health_check_path or '/health'
                    try:
                        response = await self.httpx_client.get(
                            f'{agent_server_url}{health_path}'
                        )
                        if response.status_code < 400:
                            return sandbox_info
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                await asyncio.sleep(1)
            _logger.warning(
                'Resumed %s for archiving but its agent-server did not become '
                'healthy within %ss',
                stored_sandbox.id,
                ARCHIVE_RESUME_HEALTH_TIMEOUT_SECONDS,
            )
            return None
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception('Failed to resume %s for archiving', stored_sandbox.id)
            return None

    async def archive_conversation_workspace(
        self,
        sandbox_id: str,
        conversation_id: str | None = None,
        workspace_path: str | None = None,
    ) -> bool:
        """Archive ONE conversation's workspace; return whether delete may proceed.

        The Docker counterpart of ``RemoteSandboxService.archive_conversation_workspace``:
        the conversation-delete finalizer calls this for every conversation
        delete (while the container is still up), then tears the sandbox down
        only when this was its last conversation. ``workspace_path`` is the
        path pinned at conversation creation; when given the capture uses it
        verbatim instead of re-deriving the layout.

        A container that is up but not RUNNING (paused/exited — the lifecycle
        worker stops idle sandboxes, so this is the common delete-time state)
        is resumed first: its filesystem still holds the workspace, and
        restarting it makes the archive endpoint reachable. If it cannot be
        resumed the capture fails.

        Returns True when the workspace was captured, when there was nothing
        to capture (container already gone, or no repo at the path), or when
        archiving failed but is not REQUIRED. Returns False only when archiving
        is REQUIRED and could not confirm a capture — the finalizer then skips
        teardown, leaving the row + stopped container in place (the workspace
        is safe in the container filesystem, but nothing re-runs the capture
        on this backend; the lifecycle worker later reaps the container
        without archiving — see #1457). Never raises. No-op (returns True)
        unless archiving is enabled.
        """
        if not workspace_archive.archive_enabled():
            return True
        try:
            stored_sandbox = await self._get_stored_sandbox(sandbox_id)
            if not stored_sandbox:
                return True
            container = self._get_container(sandbox_id)
            if container is None:
                # Container already gone: nothing to capture for this conversation.
                return True
            sandbox_info = await self._to_sandbox_info(stored_sandbox, container)
            if sandbox_info.status != SandboxStatus.RUNNING:
                # Paused/exited: the agent-server cannot serve the archive
                # endpoint, but the container filesystem still holds the
                # workspace. Resume it and capture before teardown.
                resumed = await self._resume_for_archive(stored_sandbox, container)
                if resumed is None:
                    _logger.warning(
                        'Workspace archive: could not resume %s (%s); the '
                        'workspace stays in the stopped container',
                        sandbox_id,
                        conversation_id,
                    )
                    return not workspace_archive.archive_required()
                sandbox_info = resumed
            agent_server_url = self._get_agent_server_url(sandbox_info)
            runtime = {
                'url': agent_server_url,
                'session_api_key': sandbox_info.session_api_key,
            }
            archive_path = await self._resolve_archive_path(
                stored_sandbox, conversation_id, workspace_path
            )
        except Exception:
            # Lookup failure (docker daemon error, no agent-server URL, spec
            # resolution): honor REQUIRED (block + skip teardown) vs best-effort.
            _logger.exception(
                'Workspace archive lookup failed for %s (%s)',
                sandbox_id,
                conversation_id,
                stack_info=True,
            )
            return not workspace_archive.archive_required()
        archived = await workspace_archive.archive_workspace(
            self.httpx_client,
            runtime,
            sandbox_id,
            archive_path=archive_path,
            conversation_id=conversation_id,
        )
        if not archived:
            _logger.warning(
                'Workspace archive required but failed for %s (%s); skipping '
                'teardown so the workspace stays in the container',
                sandbox_id,
                conversation_id,
            )
        return archived


class DockerSandboxServiceInjector(ManagedSandboxServiceInjector):
    """Dependency injector for docker sandbox services."""

    backend: ClassVar[str] = DOCKER_BACKEND

    container_url_pattern: str = Field(
        default='http://localhost:{port}',
        description=(
            'URL pattern for exposed sandbox ports. Use {port} as placeholder. '
            'For remote access, set to your server IP (e.g., http://192.168.1.100:{port}). '
            '{sandbox_id} is the container name, for a proxy that routes to '
            'sandboxes on a Docker network. '
            'Configure via OH_SANDBOX_CONTAINER_URL_PATTERN environment variable.'
        ),
    )
    host_port: int = Field(
        default=3000,
        description=(
            'The port on which the main OpenHands app server is running. '
            'Used for webhook callbacks from agent-server containers when '
            'sandbox_web_url is not set. '
            'If running OpenHands on a non-default port, set this to match. '
            'Configure via OH_SANDBOX_HOST_PORT environment variable.'
        ),
    )
    container_name_prefix: str = 'oh-agent-server-'
    max_num_sandboxes: int = Field(
        default=5,
        description='Maximum number of sandboxes allowed to run simultaneously',
    )
    mounts: list[VolumeMount] = Field(default_factory=list)
    exposed_ports: list[ExposedPort] = Field(
        default_factory=lambda: [
            ExposedPort(
                name=AGENT_SERVER,
                description=(
                    'The port on which the agent server runs within the container'
                ),
                container_port=8000,
            ),
            ExposedPort(
                name=VSCODE,
                description=(
                    'The port on which the VSCode server runs within the container'
                ),
                container_port=8001,
            ),
            ExposedPort(
                name=WORKER_1,
                description=(
                    'The first port on which the agent should start application servers.'
                ),
                container_port=8011,
            ),
            ExposedPort(
                name=WORKER_2,
                description=(
                    'The second port on which the agent should start application servers.'
                ),
                container_port=8012,
            ),
        ]
    )
    health_check_path: str | None = Field(
        default='/health',
        description=(
            'The url path in the sandbox agent server to check to '
            'determine whether the server is running'
        ),
    )
    extra_hosts: dict[str, str] = Field(
        default_factory=lambda: {'host.docker.internal': 'host-gateway'},
        description=(
            'Extra hostname mappings to add to agent-server containers. '
            'This allows containers to resolve hostnames like host.docker.internal '
            'for LAN deployments and MCP connections. '
            'Format: {"hostname": "ip_or_gateway"}'
        ),
    )
    startup_grace_seconds: int = Field(
        default=STARTUP_GRACE_SECONDS,
        description=(
            'Number of seconds were no response from the agent server is acceptable'
            'before it is considered an error'
        ),
    )
    use_host_network: bool = Field(
        default_factory=_get_use_host_network_default,
        description=(
            'Whether to use host networking mode for agent-server containers. '
            'When enabled, containers share the host network namespace, '
            'making all container ports directly accessible on the host. '
            'This is useful for reverse proxy setups where dynamic port mapping '
            'is problematic. Configure via AGENT_SERVER_USE_HOST_NETWORK environment variable.'
        ),
    )
    network: str | None = Field(
        default_factory=_get_network_default,
        description=(
            'Docker network to attach agent-server containers to instead of the '
            'default bridge. Containers on a user-defined network resolve each '
            'other by name, so sandboxes can reach Docker Compose services by '
            'their service names. No ports are published: {port} in '
            'container_url_pattern is the container port, and the pattern must '
            'include {sandbox_id} for a proxy on the network to route by. Ignored '
            'with host networking. Configure via SANDBOX_DOCKER_NETWORK '
            'environment variable.'
        ),
    )
    internal_url: str | None = Field(
        default_factory=_get_internal_url_default,
        description=(
            'URL the app server uses to reach sandboxes. It replaces the origin '
            'of container_url_pattern, which is the address browsers use. Set '
            'it when the app server must reach sandboxes at a different '
            'address, for example when the public address resolves '
            'differently inside the network or a firewall blocks it. '
            'Configure via SANDBOX_INTERNAL_URL environment variable.'
        ),
    )
    kvm_enabled: bool = Field(
        default_factory=_get_kvm_enabled_default,
        description=(
            'Whether to pass through /dev/kvm to sandbox containers for hardware '
            'virtualization support. When enabled, sandboxes can run KVM-accelerated '
            'virtual machines instead of using slower emulation. Requires the host '
            'to have KVM available (/dev/kvm must exist and be accessible). '
            'Configure via SANDBOX_KVM_ENABLED environment variable.'
        ),
    )

    @model_validator(mode='after')
    def _network_urls_name_the_sandbox(self) -> 'DockerSandboxServiceInjector':
        # On a network every sandbox uses the same container ports, so only
        # {sandbox_id} tells their URLs apart.
        if (
            self.network
            and not self.use_host_network
            and '{sandbox_id}' not in self.container_url_pattern
        ):
            raise ValueError(
                'SANDBOX_DOCKER_NETWORK needs a container_url_pattern that '
                'includes {sandbox_id}'
            )
        return self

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

        # Get web_url and permitted_cors_origins from global config
        config = get_global_config()
        web_url = config.web_url

        async with (
            get_user_context(state, request) as user_context,
            get_httpx_client(state) as httpx_client,
            get_sandbox_spec_service(state) as sandbox_spec_service,
            get_db_session(state, request) as db_session,
        ):
            yield DockerSandboxService(
                sandbox_spec_service=sandbox_spec_service,
                container_name_prefix=self.container_name_prefix,
                host_port=self.host_port,
                container_url_pattern=self.container_url_pattern,
                mounts=self.mounts,
                exposed_ports=self.exposed_ports,
                health_check_path=self.health_check_path,
                httpx_client=httpx_client,
                max_num_sandboxes=self.max_num_sandboxes,
                user_context=user_context,
                db_session=db_session,
                web_url=web_url,
                sandbox_web_url=config.sandbox_web_url,
                permitted_cors_origins=config.permitted_cors_origins,
                extra_hosts=self.extra_hosts,
                startup_grace_seconds=self.startup_grace_seconds,
                use_host_network=self.use_host_network,
                network=self.network,
                kvm_enabled=self.kvm_enabled,
                lifecycle=self.lifecycle,
            )
