import asyncio
import importlib
import logging
import os
from abc import ABC, abstractmethod
from functools import cache
from typing import TYPE_CHECKING, Awaitable, Callable

from openhands.agent_server import env_parser
from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.sandbox_spec_models import (
    AgentProfileSandboxSpec,
    SandboxSpecInfo,
    SandboxSpecInfoPage,
    spec_egress_group,
)
from openhands.app_server.services.injector import Injector
from openhands.sdk.utils.models import DiscriminatedUnionMixin

if TYPE_CHECKING:
    from openhands.app_server.user.user_context import UserContext

ProfileSpecLookup = Callable[[], Awaitable[str | None]]

_DEFAULT_REPOSITORY = 'ghcr.io/openhands/agent-server'
_logger = logging.getLogger(__name__)


@cache
def _bundled_agent_server_version() -> str:
    """Version of the installed openhands-agent-server package.

    openhands-agent-server is a hard runtime dependency of the V1 app server;
    if it's not installed the V1 app server has no business starting. Let
    PackageNotFoundError surface at first call rather than degrading silently
    to a wrong default. Memoised via ``functools.cache`` so the lookup runs
    once per process and remains mockable in tests.
    """
    return importlib.metadata.version('openhands-agent-server')


def _bundled_default_image() -> str:
    """Image URL of the bundled agent-server: ``<repo>:<version>-python``."""
    return f'{_DEFAULT_REPOSITORY}:{_bundled_agent_server_version()}-python'


def sandbox_selector_enabled() -> bool:
    """Whether users may pick a sandbox spec for a single conversation."""
    return os.getenv('ENABLE_SANDBOX_SELECTOR', 'false').lower() in ('true', '1')


class SandboxSpecService(ABC):
    """Service for managing Sandbox specs.

    At present this is read only. The plan is that later this class will allow building
    and deleting sandbox specs and limiting access by user and group. It would also be
    nice to be able to set the desired number of warm sandboxes for a spec and scale
    this up and down.
    """

    @abstractmethod
    async def search_sandbox_specs(
        self, page_id: str | None = None, limit: int = 100
    ) -> SandboxSpecInfoPage:
        """Search for sandbox specs."""

    @abstractmethod
    async def get_sandbox_spec(self, sandbox_spec_id: str) -> SandboxSpecInfo | None:
        """Get a single sandbox spec, returning None if not found."""

    async def get_default_sandbox_spec(self) -> SandboxSpecInfo:
        """Get the default sandbox spec."""
        page = await self.search_sandbox_specs()
        if not page.items:
            raise SandboxError('No sandbox specs available!')
        return page.items[0]

    async def has_egress_groups(self) -> bool:
        """Whether any spec this service offers names an egress group (PRD-224).

        Lets callers skip resolving a spec's group on deployments without any.
        Only the runtime-api backed spec service can return True.
        """
        return False

    async def is_sandbox_spec_accessible(self, sandbox_spec_id: str) -> bool:
        """Whether a new sandbox may use, or an existing one be reused on, this spec.

        A spec this service does not know is treated as accessible: its absence is
        handled where specs are resolved, not here.
        """
        return True

    async def resolve_existing_sandbox_spec(
        self, sandbox_spec_id: str, sandbox_id: str
    ) -> SandboxSpecInfo:
        """Return the spec an existing sandbox was created from, or the default.

        Runtime-api advertises only the current agent-server image, so a sandbox
        created before an image bump has no spec of its own. Callers read only
        ``working_dir`` from the result, which the default is assumed to share; do
        not use this for image-specific fields (command, initial_env, run_as_user).
        Raises ``SandboxError`` when there is no default either.
        """
        spec = await self.get_sandbox_spec(sandbox_spec_id)
        if spec is not None:
            return spec
        spec = await self.get_default_sandbox_spec()
        _logger.warning(
            'Sandbox spec %s not found for sandbox %s; using default spec %s '
            '(working_dir=%s)',
            sandbox_spec_id,
            sandbox_id,
            spec.id,
            spec.working_dir,
        )
        return spec

    async def batch_get_sandbox_specs(
        self, sandbox_spec_ids: list[str]
    ) -> list[SandboxSpecInfo | None]:
        """Get a batch of sandbox specs, returning None for any not found."""
        results = await asyncio.gather(
            *[
                self.get_sandbox_spec(sandbox_spec_id)
                for sandbox_spec_id in sandbox_spec_ids
            ]
        )
        return results


class SandboxSpecServiceInjector(
    DiscriminatedUnionMixin, Injector[SandboxSpecService], ABC
):
    async def prepare(self) -> None:
        """Make the specs ready to use. The app runs this once, at startup,
        before it accepts requests."""


async def resolve_sandbox_spec(
    sandbox_spec_id: str | None,
    sandbox_spec_service: SandboxSpecService,
    logger: logging.Logger,
    profile_spec_lookup: ProfileSpecLookup | None = None,
    supports_egress_groups: bool = False,
    profile_spec_fallback: bool | None = None,
) -> SandboxSpecInfo:
    """Return the SandboxSpecInfo to use for a new sandbox.

    Resolution order:
    1. ``sandbox_spec_id`` (caller-explicit) — not found is a hard error.
    2. ``profile_spec_lookup()`` (the Agent Profile's sandbox spec), awaited
       only when no explicit spec was given. A spec the profile assigns that
       no longer resolves falls back to the default, with a warning, only
       where that cannot lose an egress group
       (``profile_spec_fallback_allowed``); otherwise it is refused (422,
       ``agent_profile_spec_unavailable``). ``profile_spec_fallback``
       overrides that decision for callers that already made it.
    3. System default (first spec returned by the service), when the profile
       assigns none.

    A spec that names an egress group (PRD-224) is refused unless the caller's
    backend can honor it (``supports_egress_groups``; only the runtime-api
    backend can). The refusal comes before anything is allocated, and there is
    no fallback to another, less restricted spec.
    """
    spec = await _resolve_sandbox_spec(
        sandbox_spec_id,
        sandbox_spec_service,
        logger,
        profile_spec_lookup,
        supports_egress_groups,
        profile_spec_fallback,
    )
    group = spec_egress_group(spec)
    if group and not supports_egress_groups:
        raise SandboxError(
            f'Sandbox spec {spec.id!r} names egress group {group!r}, but this '
            'sandbox backend cannot apply egress groups. Egress groups need the '
            'Kubernetes runtime-api backend.',
            status_code=409,
        )
    return spec


async def _resolve_sandbox_spec(
    sandbox_spec_id: str | None,
    sandbox_spec_service: SandboxSpecService,
    logger: logging.Logger,
    profile_spec_lookup: ProfileSpecLookup | None,
    supports_egress_groups: bool,
    profile_spec_fallback: bool | None,
) -> SandboxSpecInfo:
    if sandbox_spec_id is not None:
        spec = await sandbox_spec_service.get_sandbox_spec(sandbox_spec_id)
        if spec is None:
            raise ValueError(f'Sandbox Spec {sandbox_spec_id!r} not found')
        return spec

    profile_spec_id = await profile_spec_lookup() if profile_spec_lookup else None
    if profile_spec_id is not None:
        spec = await sandbox_spec_service.get_sandbox_spec(profile_spec_id)
        if spec is not None:
            return spec
        if profile_spec_fallback is None:
            profile_spec_fallback = await profile_spec_fallback_allowed(
                sandbox_spec_service, supports_egress_groups
            )
        if not profile_spec_fallback:
            # The assigned spec may have named an egress group (PRD-224):
            # never put the launch on the default instead.
            logger.warning('Agent profile sandbox spec %r not found.', profile_spec_id)
            raise agent_profile_spec_unavailable(profile_spec_id)
        logger.warning(
            'Agent profile sandbox spec %r not found; falling back.',
            profile_spec_id,
        )
    return await sandbox_spec_service.get_default_sandbox_spec()


async def profile_spec_fallback_allowed(
    sandbox_spec_service: SandboxSpecService,
    supports_egress_groups: object,
) -> bool:
    """Whether a missing Agent Profile spec may fall back to the default.

    Only where the missing spec provably could not have put the launch in an
    egress group (PRD-224):

    - the backend cannot launch a grouped spec at all
      (``supports_egress_groups`` is ``False``: Docker, process, E2B, the
      Kubernetes agent backend), so the spec never had a group to lose. Their
      spec IDs follow the bundled agent-server image, so a profile saved
      before an upgrade keeps launching, as it did before PRD-224;
    - the backend can (``True``, runtime-api) but the spec catalog names no
      group anywhere, as on a runtime-api without egress groups, or with only
      the default specs.

    Anything else is refused: a catalog that lists a group, a catalog that
    cannot be read (the error propagates), or a backend whose capability is
    unknown (``supports_egress_groups`` not a ``bool``).
    """
    if supports_egress_groups is False:
        return True
    if supports_egress_groups is not True:
        return False
    return not await sandbox_spec_service.has_egress_groups()


def agent_profile_spec_unavailable(spec_id: str) -> SandboxError:
    """The refusal for an Agent Profile whose assigned sandbox spec no longer
    resolves for the caller: deleted, renamed, or not shared with the org.

    422 with the same ``detail`` the profile sandbox start route has always
    returned, so every launch path reports it alike.
    """
    return SandboxError(
        {
            'code': 'agent_profile_sandbox_spec_unavailable',
            'message': (
                f'Sandbox spec {spec_id!r} of the selected Agent Profile is not '
                'available. Choose another sandbox spec for the profile.'
            ),
        },
        status_code=422,
    )


def agent_profile_spec_lookup(
    user_context: 'UserContext | None',
    profile_sandbox: AgentProfileSandboxSpec | None,
) -> ProfileSpecLookup:
    """Where a new sandbox's Agent Profile sandbox spec comes from.

    A launch that already resolved its profile passes that snapshot, even one
    without a sandbox spec, so the spec matches the recorded provenance.
    Without a snapshot the user's effective profile is looked up, if there is
    a user.
    """

    async def lookup() -> str | None:
        if profile_sandbox is not None:
            return profile_sandbox.spec_id
        if user_context is None:
            return None
        return await user_context.get_agent_profile_sandbox_spec_id()

    return lookup


@cache  # memoize so the auto-correct warning fires once per process
def get_agent_server_image() -> str:
    repository = os.getenv('AGENT_SERVER_IMAGE_REPOSITORY') or _DEFAULT_REPOSITORY
    bundled_version = _bundled_agent_server_version()
    tag = os.getenv('AGENT_SERVER_IMAGE_TAG') or f'{bundled_version}-python'

    if repository == _DEFAULT_REPOSITORY:
        parts = tag.split('-', 1)
        if len(parts) == 2 and parts[0] != bundled_version:
            parts[0] = bundled_version
            updated_tag = '-'.join(parts)
            logging.getLogger(__name__).warning(
                f'AGENT_SERVER_IMAGE_TAG={tag} does not match the installed '
                f'openhands-sdk (using {updated_tag} instead). Pin to a custom '
                f'image repository via AGENT_SERVER_IMAGE_REPOSITORY if you '
                f'need to use a different build.'
            )
            tag = updated_tag

    return f'{repository}:{tag}'


def is_custom_sandbox_spec(sandbox_spec_id: str) -> bool:
    """True when the sandbox spec differs from the bundled release default (e.g. a
    custom image registered via runtime-api). The bundled spec always matches the
    SDK the app server ships with, so non-default specs are the only ones worth
    flagging on a sandbox-create failure."""
    return sandbox_spec_id != _bundled_default_image()


def looks_like_image_reference(sandbox_spec_id: str) -> bool:
    """Whether ``sandbox_spec_id`` is an image reference rather than a spec name.

    Sandboxes created before specs were keyed by name store the image as their
    spec ID, always ``<repo-path>:<tag>``. This only recognizes that shape and
    errs toward false negatives: spec names contain no ``/``.
    """
    return '/' in sandbox_spec_id and ':' in sandbox_spec_id


# Prefixes for environment variables that should be auto-forwarded to agent-server
# These are typically configuration variables that affect the agent's behavior
AUTO_FORWARD_PREFIXES = ('LLM_', 'LMNR_', 'OH_TELEMETRY_')


def get_agent_server_env() -> dict[str, str]:
    """Get environment variables to be injected into agent server sandbox environments.

    This function combines two sources of environment variables:

    1. **Auto-forwarded variables**: Environment variables with certain prefixes
       (e.g., LLM_*, LMNR_*) are automatically forwarded to the agent-server container.
       This ensures that LLM configuration like timeouts and retry settings
       work correctly in the two-container V1 architecture, as well as
       Laminar monitoring/analytics configuration.

    2. **Explicit overrides via OH_AGENT_SERVER_ENV**: A JSON string that allows
       setting arbitrary environment variables in the agent-server container.
       Values set here take precedence over auto-forwarded variables.

    Auto-forwarded prefixes:
        - LLM_* : LLM configuration (timeout, retries, model settings, etc.)
        - LMNR_* : Laminar monitoring/analytics configuration
        - OH_TELEMETRY_* : agent-server product telemetry configuration

    Usage:
        # Auto-forwarding (no action needed):
        export LLM_TIMEOUT=3600
        export LLM_NUM_RETRIES=10
        # These will automatically be available in the agent-server

        # Auto-forwarding for Laminar:
        export LMNR_PROJECT_API_KEY=your-api-key
        export LMNR_BASE_URL=https://app.lmnr.ai
        # These will automatically be available in the agent-server

        # Explicit override via JSON:
        OH_AGENT_SERVER_ENV='{"DEBUG": "true", "CUSTOM_VAR": "value"}'

        # Override an auto-forwarded variable:
        export LLM_TIMEOUT=3600  # Would be auto-forwarded as 3600
        OH_AGENT_SERVER_ENV='{"LLM_TIMEOUT": "7200"}'  # Overrides to 7200

    Returns:
        dict[str, str]: Dictionary of environment variable names to values.
                       Returns empty dict if no variables are found.

    Raises:
        JSONDecodeError: If OH_AGENT_SERVER_ENV contains invalid JSON.
    """
    result: dict[str, str] = {}

    # Step 1: Auto-forward environment variables with recognized prefixes
    for key, value in os.environ.items():
        if any(key.startswith(prefix) for prefix in AUTO_FORWARD_PREFIXES):
            result[key] = value

    # Step 2: Apply explicit overrides from OH_AGENT_SERVER_ENV
    # These take precedence over auto-forwarded variables
    explicit_env = env_parser.from_env(dict[str, str], 'OH_AGENT_SERVER_ENV')
    result.update(explicit_env)

    return result
