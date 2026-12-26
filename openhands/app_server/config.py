"""Configuration for the OpenHands App Server."""

import os
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import AsyncContextManager, AsyncGenerator, Literal

import httpx
from fastapi import Depends, Request
from pydantic import Field, PrivateAttr, SecretStr

# Import the event_callback module to ensure all processors are registered
import openhands.app_server.event_callback  # noqa: F401
from openhands.agent_server.env_parser import from_env
from openhands.app_server.app_conversation.app_conversation_info_service import (
    AppConversationInfoService,
    AppConversationInfoServiceInjector,
)
from openhands.app_server.app_conversation.app_conversation_service import (
    AppConversationService,
    AppConversationServiceInjector,
)
from openhands.app_server.app_conversation.app_conversation_start_task_service import (
    AppConversationStartTaskService,
    AppConversationStartTaskServiceInjector,
)
from openhands.app_server.app_lifespan.app_lifespan_service import AppLifespanService
from openhands.app_server.config_api.config_models import AppMode
from openhands.app_server.config_api.llm_model_service import (
    LLMModelService,
    LLMModelServiceInjector,
)
from openhands.app_server.event.event_service import EventService, EventServiceInjector
from openhands.app_server.event_callback.event_callback_service import (
    EventCallbackService,
    EventCallbackServiceInjector,
)
from openhands.app_server.file_store.files import FileStore
from openhands.app_server.file_store.local import LocalFileStore
from openhands.app_server.pending_messages.pending_message_service import (
    PendingMessageService,
    PendingMessageServiceInjector,
)
from openhands.app_server.sandbox.sandbox_service import (
    SandboxService,
    SandboxServiceInjector,
)
from openhands.app_server.sandbox.sandbox_spec_service import (
    SandboxSpecService,
    SandboxSpecServiceInjector,
)
from openhands.app_server.sandbox.scoped_sandbox_spec_service import (
    SandboxSpecAccessInjector,
    ScopedSandboxSpecService,
)
from openhands.app_server.services.db_session import (  # noqa: F401  (re-exported)
    depends_db_session,
    get_db_session,
)
from openhands.app_server.services.db_session_injector import (
    DbSessionInjector,
)
from openhands.app_server.services.httpx_client_injector import HttpxClientInjector
from openhands.app_server.services.injector import Injector, InjectorState
from openhands.app_server.services.jwt_service import JwtService, JwtServiceInjector
from openhands.app_server.user.user_context import UserContext, UserContextInjector
from openhands.app_server.utils.environment import StorageProvider, get_storage_provider
from openhands.app_server.web_client.default_web_client_config_injector import (
    DefaultWebClientConfigInjector,
)
from openhands.app_server.web_client.web_client_config_injector import (
    WebClientConfigInjector,
)
from openhands.sdk.utils.models import OpenHandsModel


def get_default_persistence_dir() -> Path:
    # Recheck env because this function is also used to generate other defaults
    persistence_dir = os.getenv('OH_PERSISTENCE_DIR')

    # Legacy V0 fallback variable
    if persistence_dir is None:
        persistence_dir = os.getenv('FILE_STORE_PATH')

    if persistence_dir:
        result = Path(persistence_dir)
    else:
        result = Path.home() / '.openhands'

    result.mkdir(parents=True, exist_ok=True)
    return result


def get_default_web_url() -> str | None:
    """Get legacy web host parameter.

    If present, we assume we are running under https, except for ``localhost``
    (with or without a port), which is served over plain http.
    """
    web_host = os.getenv('WEB_HOST')
    if not web_host:
        return None
    scheme = 'http' if web_host.split(':', 1)[0] == 'localhost' else 'https'
    return f'{scheme}://{web_host}'


def get_default_permitted_cors_origins() -> list[str]:
    """Get permitted CORS origins, falling back to legacy PERMITTED_CORS_ORIGINS env var.

    The preferred configuration is via OH_PERMITTED_CORS_ORIGINS_0, _1, etc.
    (handled by the pydantic from_env parser). This fallback supports the legacy
    comma-separated PERMITTED_CORS_ORIGINS environment variable.
    """
    legacy = os.getenv('PERMITTED_CORS_ORIGINS', '')
    if legacy:
        return [o.strip() for o in legacy.split(',') if o.strip()]
    return []


def get_openhands_provider_base_url() -> str | None:
    """Return the base URL for the OpenHands provider, if configured.

    Falls back to LLM_BASE_URL for backward compatibility.
    """
    return os.getenv('OPENHANDS_PROVIDER_BASE_URL') or os.getenv('LLM_BASE_URL') or None


def get_default_tavily_api_key() -> str | None:
    """Return the Tavily API key from environment, if configured.

    Falls back to SEARCH_API_KEY for backward compatibility.
    """
    return os.getenv('TAVILY_API_KEY') or os.getenv('SEARCH_API_KEY') or None


# OpenHands provider models use this proxy at the SDK transport boundary.
# Deployments (e.g. staging) may use a different LLM proxy, configured via
# OPENHANDS_PROVIDER_BASE_URL.
_SDK_DEFAULT_PROXY = 'https://llm-proxy.app.all-hands.dev/'


def resolve_provider_llm_base_url(
    model: str | None,
    base_url: str | None,
    provider_base_url: str | None = None,
) -> str | None:
    """Apply deployment-specific LLM proxy override when needed.

    When the model uses the public ``openhands/`` prefix and the stored
    ``base_url`` is the SDK default, replace it with the deployment's provider
    URL.

    Priority: user-explicit URL > deployment provider URL > SDK default.

    Args:
        model: LLM model name (e.g. ``openhands/gpt-5.5``).
        base_url: The base URL from user/org settings.
        provider_base_url: Deployment provider URL.  Falls back to
            ``get_openhands_provider_base_url()`` when *None*.
    """
    if not model or not model.startswith('openhands/'):
        return base_url

    user_set_custom = base_url and base_url.rstrip('/') != _SDK_DEFAULT_PROXY.rstrip(
        '/'
    )
    if user_set_custom:
        return base_url

    if provider_base_url is None:
        provider_base_url = get_openhands_provider_base_url()
    if provider_base_url:
        return provider_base_url

    return base_url


def _get_default_lifespan() -> AppLifespanService:
    # Imported lazily to match every other openhands/ -> server/ import.
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    return SaasAppLifespanService()


# Runtimes whose sandboxes have a row that names the provider.
_ROUTABLE_RUNTIMES = ('remote', 'docker', 'e2b', 'k8s-agent-sandbox', 'opensandbox')


def get_additional_runtimes() -> list[str]:
    """The runtimes that only keep their sandboxes, from ADDITIONAL_RUNTIMES."""
    names = (n.strip() for n in os.getenv('ADDITIONAL_RUNTIMES', '').split(','))
    runtimes = list(dict.fromkeys(filter(None, names)))
    for runtime in runtimes:
        if runtime not in _ROUTABLE_RUNTIMES:
            raise ValueError(
                f'ADDITIONAL_RUNTIMES does not support {runtime!r}. '
                f'Use {", ".join(_ROUTABLE_RUNTIMES)}.'
            )
    return runtimes


def _get_default_file_store() -> FileStore:
    """Create a default LocalFileStore using the default persistence directory."""
    return LocalFileStore(root=str(get_default_persistence_dir()))


class AppServerConfig(OpenHandsModel):
    persistence_dir: Path = Field(default_factory=get_default_persistence_dir)
    file_store: FileStore = Field(default_factory=_get_default_file_store)
    web_url: str | None = Field(
        default_factory=get_default_web_url,
        description='The URL where OpenHands is running (e.g., http://localhost:3000)',
    )
    enable_child_conversation_launcher: bool = Field(
        default=False,
        description=(
            'Attach the start_child_conversation tool to OpenHands agents so a '
            'parent can launch children server-side through '
            '/api/v1/webhooks/conversations/{id}/children. Needs web_url and '
            'sandbox images that ship the tool; keep it off until Agent Canvas '
            'handles server-launched children. OH_ENABLE_CHILD_CONVERSATION_LAUNCHER.'
        ),
    )
    sandbox_web_url: str | None = Field(
        default=None,
        description=(
            'The URL sandboxes use to reach OpenHands, when it differs from '
            'web_url (e.g., http://host.docker.internal:3000 when web_url is '
            'localhost). It must serve the same routes as web_url, including '
            '/api/automation. Defaults to web_url.'
        ),
    )
    permitted_cors_origins: list[str] = Field(
        default_factory=get_default_permitted_cors_origins,
        description=(
            'Additional permitted CORS origins for both the app server and agent '
            'server containers. Configure via OH_PERMITTED_CORS_ORIGINS_0, _1, etc. '
            'Falls back to legacy PERMITTED_CORS_ORIGINS env var.'
        ),
    )
    openhands_provider_base_url: str | None = Field(
        default_factory=get_openhands_provider_base_url,
        description='Base URL for the OpenHands provider',
    )
    tavily_api_key: str | None = Field(
        default_factory=get_default_tavily_api_key,
        description='Tavily API key for search integration (proxied via MCP server)',
    )
    # Dependency Injection Injectors
    llm_model: LLMModelServiceInjector | None = None
    event: EventServiceInjector | None = None
    event_callback: EventCallbackServiceInjector | None = None
    sandbox: SandboxServiceInjector | None = None
    sandbox_spec: SandboxSpecServiceInjector | None = None
    # Private, because the env parser cannot read a dict of injectors.
    _additional_sandboxes: dict[str, SandboxServiceInjector] = PrivateAttr(
        default_factory=dict
    )
    # When set, limits the sandbox specs a request may use (see
    # ScopedSandboxSpecService). Unset means every spec is available to everyone.
    sandbox_spec_access: SandboxSpecAccessInjector | None = None
    app_conversation_info: AppConversationInfoServiceInjector | None = None
    app_conversation_start_task: AppConversationStartTaskServiceInjector | None = None
    app_conversation: AppConversationServiceInjector | None = None
    pending_message: PendingMessageServiceInjector | None = None
    user: UserContextInjector | None = None
    jwt: JwtServiceInjector | None = None
    httpx: HttpxClientInjector = Field(default_factory=HttpxClientInjector)
    db_session: DbSessionInjector = Field(
        default_factory=lambda: DbSessionInjector(
            persistence_dir=get_default_persistence_dir()
        )
    )
    # Services
    lifespan: AppLifespanService = Field(default_factory=_get_default_lifespan)
    app_mode: AppMode = AppMode.OPENHANDS
    web_client: WebClientConfigInjector = Field(
        default_factory=DefaultWebClientConfigInjector
    )

    @property
    def additional_sandboxes(self) -> dict[str, SandboxServiceInjector]:
        """Providers that only keep the sandboxes they already have.

        By ``StoredSandbox.backend``. ``sandbox`` gets every new one.
        """
        return self._additional_sandboxes

    @property
    def sandbox_providers(self) -> list[SandboxServiceInjector]:
        """Every provider that may have a sandbox, the active one first."""
        active = [self.sandbox] if self.sandbox is not None else []
        return [*active, *self.additional_sandboxes.values()]


def config_from_env() -> AppServerConfig:
    # Import defaults...
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        LiveStatusAppConversationServiceInjector,
    )
    from openhands.app_server.app_conversation.sql_app_conversation_info_service import (  # noqa: E501
        SQLAppConversationInfoServiceInjector,
    )
    from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (  # noqa: E501
        SQLAppConversationStartTaskServiceInjector,
    )
    from openhands.app_server.event.aws_event_service import (
        AwsEventServiceInjector,
    )
    from openhands.app_server.event.filesystem_event_service import (
        FilesystemEventServiceInjector,
    )
    from openhands.app_server.event.google_cloud_event_service import (
        GoogleCloudEventServiceInjector,
    )
    from openhands.app_server.event_callback.sql_event_callback_service import (
        SQLEventCallbackServiceInjector,
    )
    from openhands.app_server.sandbox.docker_sandbox_service import (
        DockerSandboxServiceInjector,
    )
    from openhands.app_server.sandbox.docker_sandbox_spec_service import (
        DockerSandboxSpecServiceInjector,
    )
    from openhands.app_server.sandbox.dynamic_remote_sandbox_spec_service import (
        DynamicRemoteSandboxSpecServiceInjector,
    )
    from openhands.app_server.sandbox.e2b_sandbox_service import (
        E2BSandboxServiceInjector,
    )
    from openhands.app_server.sandbox.e2b_sandbox_spec_service import (
        E2BSandboxSpecServiceInjector,
    )
    from openhands.app_server.sandbox.k8s_agent_sandbox_service import (
        K8sAgentSandboxServiceInjector,
    )
    from openhands.app_server.sandbox.k8s_agent_sandbox_spec_service import (
        K8sAgentSandboxSpecServiceInjector,
    )
    from openhands.app_server.sandbox.opensandbox_sandbox_service import (
        OpenSandboxSandboxServiceInjector,
    )
    from openhands.app_server.sandbox.opensandbox_sandbox_spec_service import (
        OpenSandboxSandboxSpecServiceInjector,
    )
    from openhands.app_server.sandbox.process_sandbox_service import (
        ProcessSandboxServiceInjector,
    )
    from openhands.app_server.sandbox.process_sandbox_spec_service import (
        ProcessSandboxSpecServiceInjector,
    )
    from openhands.app_server.sandbox.remote_sandbox_service import (
        RemoteSandboxServiceInjector,
    )
    from openhands.app_server.sandbox.remote_sandbox_spec_service import (
        RemoteSandboxSpecServiceInjector,
    )
    from openhands.app_server.user.auth_user_context import (
        AuthUserContextInjector,
    )

    config: AppServerConfig = from_env(AppServerConfig, 'OH')  # type: ignore

    if config.llm_model is None:
        from openhands.app_server.config_api.default_llm_model_service import (
            DefaultLLMModelServiceInjector,
        )

        llm_model_kwargs: dict = {}
        aws_region = os.getenv('AWS_REGION_NAME')
        aws_key = os.getenv('AWS_ACCESS_KEY_ID')
        aws_secret = os.getenv('AWS_SECRET_ACCESS_KEY')
        if aws_region and aws_key and aws_secret:
            llm_model_kwargs['aws_region_name'] = aws_region
            llm_model_kwargs['aws_access_key_id'] = SecretStr(aws_key)
            llm_model_kwargs['aws_secret_access_key'] = SecretStr(aws_secret)

        ollama_url = os.getenv('OLLAMA_BASE_URL')
        if ollama_url:
            llm_model_kwargs['ollama_base_url'] = ollama_url

        config.llm_model = DefaultLLMModelServiceInjector(**llm_model_kwargs)

    if config.event is None:
        provider = get_storage_provider()

        if provider == StorageProvider.AWS:
            # AWS S3 storage configuration
            bucket_name = os.environ.get('FILE_STORE_PATH')
            if not bucket_name:
                raise ValueError(
                    'FILE_STORE_PATH environment variable is required for S3 storage'
                )
            config.event = AwsEventServiceInjector(bucket_name=bucket_name)
        elif provider == StorageProvider.GCP:
            # Google Cloud storage configuration
            bucket_name = os.environ.get('FILE_STORE_PATH')
            if not bucket_name:
                raise ValueError(
                    'FILE_STORE_PATH environment variable is required for Google Cloud storage'
                )
            config.event = GoogleCloudEventServiceInjector(bucket_name=bucket_name)
        else:
            config.event = FilesystemEventServiceInjector()

    if config.event_callback is None:
        config.event_callback = SQLEventCallbackServiceInjector()

    def sandbox_injector(runtime: str | None) -> SandboxServiceInjector:
        if runtime == 'remote':
            return RemoteSandboxServiceInjector(
                api_key=os.environ['SANDBOX_API_KEY'],
                api_url=os.environ['SANDBOX_REMOTE_RUNTIME_API_URL'],
            )
        elif runtime == 'e2b':
            return E2BSandboxServiceInjector()
        elif runtime == 'k8s-agent-sandbox':
            return K8sAgentSandboxServiceInjector()
        elif runtime == 'opensandbox':
            return OpenSandboxSandboxServiceInjector()
        elif runtime in ('local', 'process'):
            return ProcessSandboxServiceInjector()
        else:
            # Support legacy environment variables for Docker sandbox configuration
            docker_sandbox_kwargs: dict = {}
            if os.getenv('SANDBOX_HOST_PORT'):
                docker_sandbox_kwargs['host_port'] = int(
                    os.environ['SANDBOX_HOST_PORT']
                )
            if os.getenv('SANDBOX_CONTAINER_URL_PATTERN'):
                docker_sandbox_kwargs['container_url_pattern'] = os.environ[
                    'SANDBOX_CONTAINER_URL_PATTERN'
                ]
            # Allow configuring sandbox startup grace period
            # This is useful for slower machines or cloud environments where
            # the agent-server container takes longer to initialize
            if os.getenv('SANDBOX_STARTUP_GRACE_SECONDS'):
                docker_sandbox_kwargs['startup_grace_seconds'] = int(
                    os.environ['SANDBOX_STARTUP_GRACE_SECONDS']
                )
            # Parse SANDBOX_VOLUMES and convert to VolumeMount objects
            # This is set by the CLI's --mount-cwd flag
            sandbox_volumes = os.getenv('SANDBOX_VOLUMES')
            if sandbox_volumes:
                from openhands.app_server.sandbox.docker_sandbox_service import (
                    VolumeMount,
                )

                mounts = []
                for mount_spec in sandbox_volumes.split(','):
                    mount_spec = mount_spec.strip()
                    if not mount_spec:
                        continue
                    parts = mount_spec.split(':')
                    if len(parts) >= 2:
                        host_path = parts[0]
                        container_path = parts[1]
                        mode = parts[2] if len(parts) > 2 else 'rw'
                        mounts.append(
                            VolumeMount(
                                host_path=host_path,
                                container_path=container_path,
                                mode=mode,
                            )
                        )
                if mounts:
                    docker_sandbox_kwargs['mounts'] = mounts
            return DockerSandboxServiceInjector(**docker_sandbox_kwargs)

    def sandbox_spec_injector(runtime: str | None) -> SandboxSpecServiceInjector:
        if runtime == 'remote':
            return RemoteSandboxSpecServiceInjector()
        elif runtime == 'e2b':
            return E2BSandboxSpecServiceInjector()
        elif runtime == 'k8s-agent-sandbox':
            return K8sAgentSandboxSpecServiceInjector()
        elif runtime == 'opensandbox':
            return OpenSandboxSandboxSpecServiceInjector()
        elif runtime in ('local', 'process'):
            return ProcessSandboxSpecServiceInjector()
        else:
            return DockerSandboxSpecServiceInjector()

    if config.sandbox is None:
        config.sandbox = sandbox_injector(os.getenv('RUNTIME'))

    if config.sandbox_spec is None:
        config.sandbox_spec = sandbox_spec_injector(os.getenv('RUNTIME'))

    if isinstance(config.sandbox, OpenSandboxSandboxServiceInjector) and not isinstance(
        config.sandbox_spec, OpenSandboxSandboxSpecServiceInjector
    ):
        raise ValueError(
            "RUNTIME=opensandbox cannot use another runtime's sandbox specs. "
            'Unset OH_SANDBOX_SPEC_KIND.'
        )

    for runtime in get_additional_runtimes():
        injector = sandbox_injector(runtime)
        if isinstance(config.sandbox, type(injector)):
            raise ValueError(f'{runtime!r} is both RUNTIME and in ADDITIONAL_RUNTIMES')
        if isinstance(config.sandbox, ProcessSandboxServiceInjector):
            raise ValueError('RUNTIME=process does not support ADDITIONAL_RUNTIMES')
        # The runtime API's own configs, which name any egress groups.
        injector._sandbox_spec = (
            DynamicRemoteSandboxSpecServiceInjector()
            if runtime == 'remote'
            else sandbox_spec_injector(runtime)
        )
        config.additional_sandboxes[runtime] = injector

    if config.app_conversation_info is None:
        config.app_conversation_info = SQLAppConversationInfoServiceInjector()

    if config.app_conversation_start_task is None:
        config.app_conversation_start_task = (
            SQLAppConversationStartTaskServiceInjector()
        )

    if config.app_conversation is None:
        config.app_conversation = LiveStatusAppConversationServiceInjector()

    if config.pending_message is None:
        from openhands.app_server.pending_messages.pending_message_service import (
            SQLPendingMessageServiceInjector,
        )

        config.pending_message = SQLPendingMessageServiceInjector()

    if config.user is None:
        config.user = AuthUserContextInjector()

    if config.jwt is None:
        config.jwt = JwtServiceInjector(persistence_dir=config.persistence_dir)

    return config


_global_config: AppServerConfig | None = None


def get_global_config() -> AppServerConfig:
    """Get the default local server config shared across the server."""
    global _global_config
    if _global_config is None:
        # Load configuration from environment...
        _global_config = config_from_env()

    return _global_config  # type: ignore


def get_event_service(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[EventService]:
    injector = get_global_config().event
    assert injector is not None
    return injector.context(state, request)


def get_event_callback_service(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[EventCallbackService]:
    injector = get_global_config().event_callback
    assert injector is not None
    return injector.context(state, request)


def _sandbox_service_injector() -> Injector[SandboxService]:
    from openhands.app_server.sandbox.routing_sandbox_service import (
        RoutingSandboxServiceInjector,
    )

    config = get_global_config()
    assert config.sandbox is not None
    if not config.additional_sandboxes:
        return config.sandbox
    return RoutingSandboxServiceInjector(config.sandbox, config.additional_sandboxes)


def get_sandbox_service(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[SandboxService]:
    return _sandbox_service_injector().context(state, request)


@asynccontextmanager
async def get_sandbox_spec_service(
    state: InjectorState, request: Request | None = None
) -> AsyncGenerator[SandboxSpecService, None]:
    from openhands.app_server.sandbox.routing_sandbox_service import (
        RoutingSandboxSpecService,
    )

    config = get_global_config()
    assert config.sandbox_spec is not None
    async with AsyncExitStack() as stack:
        service = await stack.enter_async_context(
            config.sandbox_spec.context(state, request)
        )
        if config.sandbox_spec_access is not None:
            access = await stack.enter_async_context(
                config.sandbox_spec_access.context(state, request)
            )
            service = ScopedSandboxSpecService(delegate=service, access=access)
        if config.additional_sandboxes:
            others = {
                backend: await stack.enter_async_context(
                    injector.sandbox_spec_service(state, request)
                )
                for backend, injector in config.additional_sandboxes.items()
            }
            db_session = await stack.enter_async_context(get_db_session(state, request))
            service = RoutingSandboxSpecService(service, others, db_session)
        yield service


def get_app_conversation_info_service(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[AppConversationInfoService]:
    injector = get_global_config().app_conversation_info
    assert injector is not None
    return injector.context(state, request)


def get_app_conversation_start_task_service(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[AppConversationStartTaskService]:
    injector = get_global_config().app_conversation_start_task
    assert injector is not None
    return injector.context(state, request)


def get_app_conversation_service(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[AppConversationService]:
    injector = get_global_config().app_conversation
    assert injector is not None
    return injector.context(state, request)


def get_pending_message_service(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[PendingMessageService]:
    injector = get_global_config().pending_message
    assert injector is not None
    return injector.context(state, request)


def get_user_context(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[UserContext]:
    injector = get_global_config().user
    assert injector is not None
    return injector.context(state, request)


def get_httpx_client(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[httpx.AsyncClient]:
    return get_global_config().httpx.context(state, request)


def get_jwt_service(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[JwtService]:
    injector = get_global_config().jwt
    assert injector is not None
    return injector.context(state, request)


def get_app_lifespan_service() -> AppLifespanService:
    config = get_global_config()
    return config.lifespan


def depends_event_service(*, scope: Literal['function', 'request'] | None = None):
    injector = get_global_config().event
    assert injector is not None
    return Depends(injector.depends, scope=scope)


def depends_event_callback_service():
    injector = get_global_config().event_callback
    assert injector is not None
    return Depends(injector.depends)


def depends_sandbox_service():
    return Depends(_sandbox_service_injector().depends)


def depends_sandbox_spec_service():
    async def sandbox_spec_service(
        request: Request,
    ) -> AsyncGenerator[SandboxSpecService, None]:
        async with get_sandbox_spec_service(request.state, request) as service:
            yield service

    return Depends(sandbox_spec_service)


def depends_app_conversation_info_service(
    *, scope: Literal['function', 'request'] | None = None
):
    injector = get_global_config().app_conversation_info
    assert injector is not None
    return Depends(injector.depends, scope=scope)


def depends_app_conversation_start_task_service():
    injector = get_global_config().app_conversation_start_task
    assert injector is not None
    return Depends(injector.depends)


def depends_app_conversation_service():
    injector = get_global_config().app_conversation
    assert injector is not None
    return Depends(injector.depends)


def depends_pending_message_service():
    injector = get_global_config().pending_message
    assert injector is not None
    return Depends(injector.depends)


def depends_user_context():
    injector = get_global_config().user
    assert injector is not None
    return Depends(injector.depends)


def depends_httpx_client():
    return Depends(get_global_config().httpx.depends)


def depends_jwt_service():
    injector = get_global_config().jwt
    assert injector is not None
    return Depends(injector.depends)


def get_llm_model_service(
    state: InjectorState, request: Request | None = None
) -> AsyncContextManager[LLMModelService]:
    injector = get_global_config().llm_model
    assert injector is not None
    return injector.context(state, request)


def depends_llm_model_service():
    injector = get_global_config().llm_model
    assert injector is not None
    return Depends(injector.depends)
