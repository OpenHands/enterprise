import asyncio
import base64
import binascii
import logging
import os
import re
import shlex
import tempfile
from abc import ABC
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncGenerator
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from openhands.sdk.settings import ACPAgentSettings, OpenHandsAgentSettings

if TYPE_CHECKING:
    import httpx

import base62

from openhands.app_server.app_conversation.additional_repositories import (
    AdditionalRepository,
    AdditionalRepositoryRequest,
    AdditionalRepositoryStatus,
    assign_repository_folders,
    merge_repository_skills,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    AgentType,
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskStatus,
    SandboxWorkspace,
)
from openhands.app_server.app_conversation.app_conversation_service import (
    AppConversationService,
)
from openhands.app_server.app_conversation.skill_loader import (
    authenticate_marketplace_sources,
    azure_devops_marketplace_orgs,
    azure_devops_user_orgs,
    build_org_configs,
    build_sandbox_config,
    get_azure_devops_bearer_token,
    is_agent_server_repository_source,
    load_skills_from_agent_server,
)
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.sandbox_models import SandboxInfo
from openhands.app_server.settings.settings_models import MarketplaceRegistration
from openhands.app_server.settings.verification_requirement import (
    build_confirmation_policy,
)
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.utils.git import (
    configure_git_user_settings,
    ensure_valid_git_branch_name,
)
from openhands.app_server.utils.public_extension_policy import (
    instance_public_skills_enabled,
    is_public_catalog_skill_source,
)
from openhands.sdk import Agent, LLMSummarizingCondenser
from openhands.sdk.context import AgentContext
from openhands.sdk.llm import LLM
from openhands.sdk.secret import SecretSource
from openhands.sdk.security import (
    ConfirmationPolicyBase,
    LLMSecurityAnalyzer,
    SecurityAnalyzerBase,
)
from openhands.sdk.skills import Skill
from openhands.sdk.utils.redact import redact_url_credentials_in_text
from openhands.sdk.workspace.remote.async_remote_workspace import AsyncRemoteWorkspace

_logger = logging.getLogger(__name__)


def _warn_unresolved_marketplace_sources(
    registered_marketplaces: list[MarketplaceRegistration] | None,
) -> None:
    """Log auto-load marketplaces the agent-server will not treat as repositories."""
    for reg in registered_marketplaces or []:
        source = getattr(reg, 'source', None)
        if (
            getattr(reg, 'auto_load', False) is True
            and isinstance(source, str)
            and not is_agent_server_repository_source(source)
        ):
            _logger.warning(
                'Marketplace %r source %r is not a repository address the '
                'agent-server can clone; it will not load from a repository',
                reg.name,
                source,
            )


PRE_COMMIT_HOOK = '.git/hooks/pre-commit'
PRE_COMMIT_LOCAL = '.git/hooks/pre-commit.local'
SETUP_SCRIPT = '.openhands/setup.sh'
SETUP_SCRIPT_TIMEOUT_SECONDS = 600
# The agent server's own limit is a little later than ours, so ours is the one
# that fires and the server still stops a command we lose track of.
_SETUP_SCRIPT_SERVER_GRACE_SECONDS = 30
_SETUP_SCRIPT_POLL_SECONDS = 1.0
_SETUP_SCRIPT_STOP_TIMEOUT_SECONDS = 10.0
# Consecutive failed output reads after which the result counts as unavailable.
_SETUP_SCRIPT_MAX_READ_FAILURES = 3

# Secret names that carry a user-configured GPG signing key (case-insensitive).
# The secret value is the ASCII-armored private key (optionally base64-encoded)
# and must be passphrase-less so signing works headlessly in the sandbox.
_GPG_SECRET_NAMES = frozenset({'GPG_KEY', 'GPG_PRIVATE_KEY'})

_ADDITIONAL_CLONE_CONCURRENCY = 3


def azure_devops_repositories(
    additional_repositories: Sequence[
        AdditionalRepositoryRequest | AdditionalRepository
    ]
    | None,
) -> list[str]:
    """Names of the Azure DevOps repositories among ``additional_repositories``."""
    return [
        repo.repository
        for repo in additional_repositories or []
        if repo.git_provider == ProviderType.AZURE_DEVOPS
    ]


def get_project_dir(
    working_dir: str,
    selected_repository: str | None = None,
) -> str:
    """Get the project root directory for a conversation.

    When a repository is selected, the project root is the cloned repo directory
    at {working_dir}/{repo_name}.  This is the directory that contains the
    `.openhands/` configuration (setup.sh, pre-commit.sh, skills/, etc.).

    Without a repository, the project root is the working_dir itself.

    This must be used consistently for ALL features that depend on the project root:
    - workspace.working_dir (terminal CWD, file editor root, etc.)
    - .openhands/setup.sh execution
    - .openhands/pre-commit.sh (git hooks setup)
    - .openhands/skills/ (project skills)
    - PLAN.md path

    Args:
        working_dir: Base working directory path in the sandbox
            (e.g., '/workspace/project' from sandbox_spec)
        selected_repository: Repository name (e.g., 'OpenHands/software-agent-sdk')
            If provided, the repo name is appended to working_dir.

    Returns:
        The project root directory path.
    """
    if selected_repository:
        repo_name = selected_repository.split('/')[-1]
        return f'{working_dir}/{repo_name}'
    return working_dir


# The planner writes PLAN.md into a config directory under the project root
# returned by ``get_project_dir``. GitHub/Forgejo and the no-provider case use
# the SDK default ``.agents_tmp``; GitLab and Azure DevOps reject a leading dot
# in the folder name, so the launch flow (and every reader of the plan) must
# use ``agents-tmp-config`` there instead. Keep this in sync with the SDK's
# ``openhands.tools.planning_file_editor`` defaults so Preview→Build reads
# exactly the file the planner wrote, regardless of provider or grouping
# strategy.
PLAN_FILENAME = 'PLAN.md'
DEFAULT_PLAN_CONFIG_DIR = '.agents_tmp'
GITLAB_AZURE_PLAN_CONFIG_DIR = 'agents-tmp-config'


def plan_config_dir(git_provider: ProviderType | None) -> str:
    """The PLAN.md config directory for a provider.

    GitLab and Azure DevOps cannot host a ``.agents_tmp`` folder (a leading
    dot is invalid for them), so the plan lives in ``agents-tmp-config``;
    every other provider, and the no-provider case, use the SDK default.
    """
    if git_provider in (ProviderType.GITLAB, ProviderType.AZURE_DEVOPS):
        return GITLAB_AZURE_PLAN_CONFIG_DIR
    return DEFAULT_PLAN_CONFIG_DIR


def compute_plan_path(project_dir: str, git_provider: ProviderType | None) -> str:
    """Absolute PLAN.md path the planner writes for ``project_dir`` and provider.

    ``project_dir`` is the conversation's authoritative project root (see
    ``get_project_dir``) — the primary repository's folder (or the working
    folder when there is none), resolved from the launch-pinned working
    directory, not the sandbox-spec base. The same resolution is used at
    launch (where the planning tool is handed its ``plan_path``) and at read
    time (Preview and Build), so the file read is the file written, across
    grouping strategies and providers.
    """
    return f'{project_dir}/{plan_config_dir(git_provider)}/{PLAN_FILENAME}'


# Per-conversation file holding the Azure DevOps exchange JWT the credential
# helper reads. Written fresh for each conversation (like GitHub/GitLab re-embed
# their token per conversation), mode 600. The ADO token the helper returns to
# git is never persisted — only this short-lived exchange JWT is, and only in the
# sandbox the conversation controls.
_AZURE_DEVOPS_ACCESS_TOKEN_SUBPATH = '.openhands/azure-devops-access-token'
_AZURE_DEVOPS_ACCESS_TOKEN_FILE = f'$HOME/{_AZURE_DEVOPS_ACCESS_TOKEN_SUBPATH}'


def _azure_devops_credential_helper_script(web_url: str | None) -> str:
    """Git credential helper fetching the user's Azure DevOps token on demand.

    Reads the per-conversation, time-limited access-token JWT from
    ``_AZURE_DEVOPS_ACCESS_TOKEN_FILE`` and exchanges it at
    ``/api/v1/webhooks/secrets`` for the user's Azure DevOps token. The JWT is
    delivered per conversation (not a sandbox-lifetime env var), so a conversation
    that reuses a running sandbox gets its own fresh, masked credential. The ADO
    token itself is never written to disk; only this script, its config and the
    short-lived exchange JWT are.
    """
    app_base_url = shlex.quote(web_url if isinstance(web_url, str) else '')
    token_file = _AZURE_DEVOPS_ACCESS_TOKEN_FILE
    return f"""#!/bin/sh
if [ "$1" != "get" ]; then
  exit 0
fi

token_file="{token_file}"
access_token=""
if [ -r "$token_file" ]; then
  access_token="$(cat "$token_file" 2>/dev/null)"
fi
webhook_url="${{OH_WEBHOOKS_0_BASE_URL:-}}"
app_base_url={app_base_url}
if [ -n "$webhook_url" ]; then
  base_url="${{webhook_url%/api/v1/webhooks}}"
else
  base_url="$app_base_url"
fi
if [ -z "$access_token" ] || [ -z "$base_url" ]; then
  exit 0
fi

secret_url="$base_url/api/v1/webhooks/secrets"
token="$(curl -fsS \\
  -H "X-Access-Token: $access_token" \\
  "$secret_url" 2>/dev/null)"
if [ -z "$token" ]; then
  echo "openhands: Azure DevOps credential exchange failed (token may be expired)" >&2
  exit 0
fi

printf '%s\\n' "username=oauth2"
printf 'password=%s\\n' "$token"
"""


def _credential_helper_clone_url(
    remote_repo_url: str, prefixes: Iterable[str]
) -> str | None:
    """The URL to clone instead of an authenticated one a credential helper serves.

    ``prefixes`` are the ``<protocol>://<host>`` contexts the setup flow
    configured a helper for (``_configure_git_credential_helpers``). A URL that
    carries credentials under one of them comes back without its userinfo: git
    asks the helper for the token, and nothing lands in ``.git/config``
    (OHE-3812). None when the URL carries no credentials or no helper covers
    it, Azure DevOps included (its helper is wired separately): the
    authenticated URL is then the only way to clone.
    """
    parsed = urlsplit(remote_repo_url)
    hostname = parsed.hostname
    if not hostname or not parsed.username:
        return None
    host = hostname if parsed.port is None else f'{hostname}:{parsed.port}'
    clean_url = urlunsplit(parsed._replace(netloc=host))
    for prefix in prefixes:
        prefix = prefix.rstrip('/')
        if clean_url == prefix or clean_url.startswith(prefix + '/'):
            return clean_url
    return None


def _sandbox_home(result: Any) -> str | None:
    """``$HOME`` as the last command of a setup chain printed it, or None.

    Only the sandbox can expand ``$HOME``; a file upload needs the absolute
    path. None when the chain failed or printed something else.
    """
    if result.exit_code:
        return None
    home = result.stdout.strip()
    return home if home.startswith('/') else None


# Per-conversation exchange JWTs for the other git providers, one file per
# provider (``<provider>.token``, mode 600), read by the shared credential helper
# below. The provider token the helper returns to git is never persisted.
_GIT_CREDENTIAL_TOKEN_SUBDIR = '.openhands/git-credentials'
_GIT_CREDENTIAL_TOKEN_DIR = f'$HOME/{_GIT_CREDENTIAL_TOKEN_SUBDIR}'
_GIT_CREDENTIAL_HELPER = '$HOME/.openhands/git-credential-helper'

# Brokered GitLab (OHE-4328): the relay lease lives only in memory, and a
# helper scoped to the relay's origin hands it to git. Nothing GitLab-bound is
# persisted: the remote stays the plain project URL.
_GITLAB_RELAY_LEASE_DIR = '/dev/shm/openhands-gitlab-relay'
_GITLAB_RELAY_LEASE_FILE = f'{_GITLAB_RELAY_LEASE_DIR}/lease'
_GITLAB_RELAY_HELPER = '$HOME/.openhands/gitlab-relay-credential-helper'
_GITLAB_RELAY_USERNAME = 'openhands-relay'
_GITLAB_RELAY_HELPER_SCRIPT = f"""#!/bin/sh
if [ "$1" != "get" ]; then
  exit 0
fi
cat > /dev/null
lease_file="{_GITLAB_RELAY_LEASE_FILE}"
if [ ! -r "$lease_file" ]; then
  echo "openhands: no GitLab relay lease in this sandbox" >&2
  exit 0
fi
printf 'username=%s\\n' "{_GITLAB_RELAY_USERNAME}"
printf 'password=%s\\n' "$(cat "$lease_file")"
"""

# The git username each provider pairs with a token. Bitbucket tokens stored as
# ``user:secret`` carry their own username, which the helper uses instead.
_GIT_CREDENTIAL_USERNAMES = {
    ProviderType.GITHUB: 'x-access-token',
    ProviderType.GITLAB: 'oauth2',
    ProviderType.BITBUCKET: 'x-token-auth',
    ProviderType.BITBUCKET_DATA_CENTER: 'x-token-auth',
    ProviderType.FORGEJO: 'x-access-token',
}


def credential_helper_key(
    provider: ProviderType, git_provider_id: int | None = None
) -> str:
    """Name of a credential helper's token file and of its helper argument.

    The provider's value, plus the connected row's id when the credential is
    that of one row of a type the user connected several times, so rows of one
    type never share a token file in a sandbox.
    """
    if git_provider_id is None:
        return provider.value
    return f'{provider.value}-{git_provider_id}'


def parse_credential_helper_key(key: str) -> tuple[ProviderType, int | None]:
    """The provider and connected row id a ``credential_helper_key`` names."""
    value, _, suffix = key.partition('-')
    return ProviderType(value), int(suffix) if suffix else None


def request_git_provider_ids(request: AppConversationStartRequest) -> list[int]:
    """The connected git providers a start request names, primary first."""
    ids = [request.git_provider_id] + [
        item.git_provider_id for item in request.additional_repositories or []
    ]
    return list(dict.fromkeys(i for i in ids if i is not None))


def _git_credential_helper_script(web_url: str | None) -> str:
    """Git credential helper fetching a provider token on demand.

    Installed once per sandbox and configured per provider host as
    ``credential.<protocol>://<host>.helper = !<helper> <provider>``. On ``get``
    it reads that provider's per-conversation exchange JWT from
    ``_GIT_CREDENTIAL_TOKEN_DIR`` and exchanges it at ``/api/v1/webhooks/secrets``
    for the user's current token. A ``user:secret`` token (Bitbucket) supplies
    the username; a bare token or the ``x-token-auth:<token>`` form leaves the
    configured ``credential.<host>.username`` in place.
    Mirrors ``_azure_devops_credential_helper_script``.
    """
    app_base_url = shlex.quote(web_url if isinstance(web_url, str) else '')
    return f"""#!/bin/sh
provider="$1"
if [ "$2" != "get" ]; then
  exit 0
fi
cat > /dev/null
token_file="{_GIT_CREDENTIAL_TOKEN_DIR}/$provider.token"
access_token=""
if [ -r "$token_file" ]; then
  access_token="$(cat "$token_file" 2>/dev/null)"
fi
webhook_url="${{OH_WEBHOOKS_0_BASE_URL:-}}"
app_base_url={app_base_url}
if [ -n "$webhook_url" ]; then
  base_url="${{webhook_url%/api/v1/webhooks}}"
else
  base_url="$app_base_url"
fi
if [ -z "$access_token" ] || [ -z "$base_url" ]; then
  exit 0
fi

secret_url="$base_url/api/v1/webhooks/secrets"
secret="$(curl -fsS \\
  -H "X-Access-Token: $access_token" \\
  "$secret_url" 2>/dev/null)"
if [ -z "$secret" ]; then
  echo "openhands: $provider credential exchange failed (token may be expired)" >&2
  exit 0
fi

case "$secret" in
  x-token-auth:*)
    # Not a user: keep the username configured for this host.
    printf 'password=%s\\n' "${{secret#*:}}"
    ;;
  *:*)
    printf 'username=%s\\n' "${{secret%%:*}}"
    printf 'password=%s\\n' "${{secret#*:}}"
    ;;
  *)
    printf 'password=%s\\n' "$secret"
    ;;
esac
"""


@dataclass
class AppConversationServiceBase(AppConversationService, ABC):
    """App Conversation service which adds git specific functionality.

    Sets up repositories and installs hooks
    """

    init_git_in_empty_workspace: bool
    user_context: UserContext

    async def load_and_merge_all_skills(
        self,
        sandbox: SandboxInfo,
        selected_repository: str | None,
        project_dir: str,
        agent_server_url: str,
        registered_marketplaces: list[MarketplaceRegistration] | None = None,
        additional_repositories: Sequence[AdditionalRepository] = (),
        *,
        load_public: bool | None = None,
    ) -> list[Skill]:
        """Load skills from all sources via the agent-server.

        This method calls the agent-server's /api/skills endpoint to load and
        merge skills from all sources. The agent-server handles:
        - Public skills (from OpenHands/skills GitHub repo)
        - User skills (from ~/.openhands/skills/)
        - Organization skills (from {org}/.openhands repo)
        - Project/repo skills (from repo .agents/skills/, .openhands/microagents/, and legacy .openhands/skills/)
        - Sandbox skills (from exposed URLs)
        - Registered marketplaces (from user settings)

        Args:
            sandbox: SandboxInfo containing exposed URLs and agent-server URL
            selected_repository: Repository name or None
            project_dir: Project root directory (resolved via get_project_dir).
            agent_server_url: Agent-server URL (required)
            registered_marketplaces: Optional list of MarketplaceRegistration objects
                from user settings. Marketplaces with auto_load=True will have
                their plugins loaded automatically.
            additional_repositories: Repositories cloned beside the main one;
                each cloned one's project skills are loaded with its own call.

        Returns:
            List of merged Skill objects from all sources, or empty list on failure
        """
        if not agent_server_url:
            _logger.warning('No agent-server URL available, cannot load skills')
            return []

        if load_public is None:
            load_public = await instance_public_skills_enabled()
        try:
            _logger.debug('Loading skills for V1 conversation via agent-server')

            # Build org configs (authentication handled by app-server)
            org_configs = await build_org_configs(
                selected_repository,
                self.user_context,
                [repo.repository for repo in additional_repositories],
            )

            # Build sandbox config (exposed URLs)
            sandbox_config = build_sandbox_config(sandbox)

            await self._configure_marketplace_git_credentials(
                sandbox, agent_server_url, project_dir, registered_marketplaces
            )

            # Swap marketplace sources for authenticated git URLs so the
            # agent-server can clone private marketplace repos. Never raises;
            # unresolvable sources pass through unchanged.
            registered_marketplaces = await authenticate_marketplace_sources(
                registered_marketplaces, self.user_context
            )
            _warn_unresolved_marketplace_sources(registered_marketplaces)

            # Single API call to agent-server for ALL skills
            all_skills = await load_skills_from_agent_server(
                agent_server_url=agent_server_url,
                session_api_key=sandbox.session_api_key,
                project_dir=project_dir,
                org_configs=org_configs,
                sandbox_config=sandbox_config,
                load_public=load_public,
                load_user=True,
                # Without a primary the project folder is the parent of the
                # clones; their skills load per repository below instead.
                load_project=bool(selected_repository) or not additional_repositories,
                load_org=True,
                registered_marketplaces=registered_marketplaces,
                load_registered_marketplaces=True,
            )

            cloned = [
                repo
                for repo in additional_repositories
                if repo.status == AdditionalRepositoryStatus.CLONED
            ]
            # The agent works from the parent folder whenever additional
            # repositories were requested, even if none of them cloned.
            if additional_repositories:
                per_repository = await asyncio.gather(
                    *(
                        load_skills_from_agent_server(
                            agent_server_url=agent_server_url,
                            session_api_key=sandbox.session_api_key,
                            project_dir=repo.path,
                            load_public=False,
                            load_user=False,
                            load_project=True,
                            load_org=False,
                        )
                        for repo in cloned
                    )
                )
                all_skills = merge_repository_skills(
                    all_skills,
                    project_dir if selected_repository else None,
                    selected_repository.split('/')[-1] if selected_repository else None,
                    list(zip(cloned, per_repository, strict=True)),
                )

            _logger.info(
                f'Loaded {len(all_skills)} total skills from agent-server: '
                f'{[s.name for s in all_skills]}'
            )

            return all_skills

        except Exception as e:
            _logger.warning(f'Failed to load skills: {e}', exc_info=True)
            # Return empty list on failure - skills will be loaded again later if needed
            return []

    def _create_agent_with_skills(self, agent, skills: list[Skill]):
        """Create or update agent with skills in its context.

        Args:
            agent: The agent to update
            skills: List of Skill objects to add to agent context

        Returns:
            Updated agent with skills in context
        """
        if agent.agent_context:
            # Merge with existing context (new skills override existing ones)
            existing_skills = agent.agent_context.skills
            all_skills = self._merge_skills([existing_skills, skills])
            agent = agent.model_copy(
                update={
                    'agent_context': agent.agent_context.model_copy(
                        update={'skills': all_skills}
                    )
                }
            )
        else:
            # Create new context
            agent_context = AgentContext(skills=skills)
            agent = agent.model_copy(update={'agent_context': agent_context})

        return agent

    def _merge_skills(self, skill_lists: list[list[Skill]]) -> list[Skill]:
        """Merge multiple skill lists, avoiding duplicates by name.

        Later lists take precedence over earlier lists for duplicate names.

        Args:
            skill_lists: List of skill lists to merge

        Returns:
            Deduplicated list of skills with later lists overriding earlier ones
        """
        skills_by_name: dict[str, Skill] = {}

        for skill_list in skill_lists:
            for skill in skill_list:
                skills_by_name[skill.name] = skill

        return list(skills_by_name.values())

    async def _load_skills_and_update_agent(
        self,
        sandbox: SandboxInfo,
        agent: Agent | OpenHandsAgentSettings | ACPAgentSettings,
        remote_workspace: AsyncRemoteWorkspace,
        selected_repository: str | None,
        project_dir: str,
        disabled_skills: list[str] | None = None,
        registered_marketplaces: list[MarketplaceRegistration] | None = None,
        additional_repositories: Sequence[AdditionalRepository] = (),
    ):
        """Load all skills and update agent with them.

        Args:
            agent: The agent to update
            remote_workspace: AsyncRemoteWorkspace for loading repo skills
            selected_repository: Repository name or None (used for org config)
            project_dir: Project root directory (already resolved via get_project_dir).
            disabled_skills: Optional list of skill names to exclude
            registered_marketplaces: Optional composed marketplaces (instance +
                org + user) whose auto_load plugins the agent-server should load.
            additional_repositories: Repositories cloned beside the main one.

        Returns:
            Updated agent with skills loaded into context
        """
        agent_server_url = remote_workspace.host
        load_public = await instance_public_skills_enabled()
        all_skills = await self.load_and_merge_all_skills(
            sandbox,
            selected_repository,
            project_dir,
            agent_server_url,
            registered_marketplaces=registered_marketplaces,
            additional_repositories=additional_repositories,
            load_public=load_public,
        )

        # Filter out disabled skills
        if disabled_skills:
            disabled_set = set(disabled_skills)
            all_skills = [s for s in all_skills if s.name not in disabled_set]

        # Preserve explicit and workspace skills while removing public catalog
        # entries materialized by older versions of the settings loader.
        if agent.agent_context is not None and not load_public:
            context = agent.agent_context
            agent = agent.model_copy(
                update={
                    'agent_context': context.model_copy(
                        update={
                            'load_public_skills': False,
                            'skills': [
                                skill
                                for skill in context.skills
                                if not is_public_catalog_skill_source(skill.source)
                            ],
                        }
                    )
                }
            )
        return self._create_agent_with_skills(agent, all_skills)

    async def run_setup_scripts(
        self,
        task: AppConversationStartTask,
        sandbox: SandboxInfo,
        workspace: AsyncRemoteWorkspace,
        agent_server_url: str,
        conversation_id: UUID,
    ) -> AsyncGenerator[AppConversationStartTask, None]:
        task.status = AppConversationStartTaskStatus.PREPARING_REPOSITORY
        yield task
        # Deliver this conversation's per-provider git credentials before any
        # clone: a helper per provider host, so hooks and the agent can clone any
        # repository the user can reach with plain git, and so the clones below
        # can leave the token out of their remote URL (OHE-3812).
        task._git_credential_prefixes = await self._configure_git_credential_helpers(
            workspace, getattr(task, '_git_credential_access_tokens', None)
        )
        # A brokered GitLab sandbox reaches its project only through the relay
        # (OHE-4328), the initial clone included.
        relay_url = getattr(task, '_gitlab_relay_url', None)
        if isinstance(relay_url, str):
            await self._configure_gitlab_relay(
                workspace,
                relay_url,
                task._gitlab_relay_clone_url,
                task._gitlab_relay_lease,
            )
        await self.clone_or_init_git_repo(task, workspace, sandbox)

        # Deliver this conversation's Azure DevOps credential (per conversation,
        # like GitHub/GitLab re-embed their token), independent of which repo was
        # selected, so plain git works on any of the user's Azure DevOps repos.
        await self._configure_azure_devops_git_credentials(
            workspace,
            task._azure_devops_access_token,
            task.request.selected_repository,
            azure_devops_repositories(task.request.additional_repositories),
        )

        task._additional_repositories = await self.clone_additional_repositories(
            task, workspace
        )
        failed = [
            repo.repository
            for repo in task._additional_repositories
            if repo.status == AdditionalRepositoryStatus.FAILED
        ]
        if failed:
            task.detail = 'Could not clone additional repositories: ' + ', '.join(
                failed
            )
            if task.request.require_all:
                raise ValueError(task.detail)

        # Compute the project root — the cloned repo directory when a repo is
        # selected, or the sandbox working_dir otherwise.  This must be used
        # for all .openhands/ features (setup.sh, pre-commit.sh, skills).
        project_dir = get_project_dir(
            workspace.working_dir, task.request.selected_repository
        )

        task.status = AppConversationStartTaskStatus.RUNNING_SETUP_SCRIPT
        yield task
        setup_warning = await self.maybe_run_setup_script(workspace, project_dir)
        if setup_warning:
            # As with additional repositories, the start goes on: the warning
            # is kept in the task detail (after any clone failure) and given to
            # the agent when the conversation is started.
            setup_warning = f'Repository setup did not complete: {setup_warning}'
            task._setup_script_warning = setup_warning
            task.detail = (
                f'{task.detail}\n{setup_warning}' if task.detail else setup_warning
            )
            _logger.warning(
                'Repository setup script did not complete',
                extra={
                    'conversation_id': str(conversation_id),
                    'detail': setup_warning,
                },
            )

        task.status = AppConversationStartTaskStatus.SETTING_UP_GIT_HOOKS
        yield task
        await self.maybe_setup_git_hooks(workspace, project_dir)
        for repo in task._additional_repositories:
            if repo.status == AdditionalRepositoryStatus.CLONED:
                await self.maybe_setup_git_hooks(workspace, repo.path)

        # Inject the user's stored memory context into the sandbox before the
        # conversation starts. This writes the MEMORY.md file so the SDK's
        # load_memory() picks it up on the first send_message/run.
        await self.maybe_inject_memory_context(workspace, project_dir)

    async def _configure_git_user_settings(
        self,
        workspace: AsyncRemoteWorkspace,
    ) -> None:
        """Configure git global user settings from user preferences.

        Reads git_user_name and git_user_email from user settings and
        configures them (or the default identity) as git global settings in
        the workspace.

        Args:
            workspace: The remote workspace to configure git settings in.
        """
        try:
            user_info = await self.user_context.get_user_info()
            await configure_git_user_settings(
                workspace,
                user_info.git_user_name,
                user_info.git_user_email,
            )
        except Exception as e:
            _logger.warning(f'Failed to configure git user settings: {e}')

    async def _configure_gpg_signing(
        self,
        workspace: AsyncRemoteWorkspace,
    ) -> None:
        """Configure GPG commit signing from a user-configured signing key.

        If the user has registered a secret named ``GPG_KEY`` or
        ``GPG_PRIVATE_KEY`` (case-insensitive), the armored private key is
        imported into the sandbox keyring, signing is enabled, and the commit
        author identity is pinned to the key's UID so that GitHub (and other
        hosts) mark commits as "Verified".

        Requirements on the key:
            - It must be the **private** key (``-----BEGIN PGP PRIVATE KEY
              BLOCK-----``), not just the public key -- only the private half
              can sign.
            - It must have **no passphrase** (empty protection). A passphrase
              would require a TTY/pinentry that does not exist in the headless
              sandbox. The standard automated-signing approach is a
              passphrase-less key.
            - The secret value may be raw ASCII-armored text **or**
              base64-encoded; both are accepted.

        How to create a suitable key (run on a trusted workstation)::

            # 1. Generate a passphrase-less signing key.
            cat > /tmp/keyparam <<'EOF'
            %no-protection
            Key-Type: RSA
            Key-Length: 4096
            Name-Real: Your Name
            Name-Email: you@example.com
            Expire-Date: 1y
            %commit
            EOF
            gpg --batch --generate-key /tmp/keyparam

            # 2. Export the PRIVATE key (NOT --export-secret-subkeys, which
            #    omits the primary key). The export must NOT prompt.
            KEY_ID=$(gpg --list-secret-keys --keyid-format=long \\
                | awk '/^sec/{print $2}' | cut -d/ -f2 | head -1)
            gpg --export-secret-keys --armor "$KEY_ID" > gpg-private.asc

            # 3. (Optional) base64-encode for single-line storage.
            base64 -w0 gpg-private.asc > gpg-private.b64

            # 4. Register the value as a secret named GPG_KEY (or
            #    GPG_PRIVATE_KEY) in the OpenHands Secrets panel.

            # 5. Register the PUBLIC key on GitHub so commits show
            #    "Verified": Settings -> SSH and GPG keys -> New GPG key,
            #    paste `gpg --armor --export "$KEY_ID"`.

        Args:
            workspace: The remote workspace to configure GPG signing in.
        """
        try:
            secrets = await self.user_context.get_secrets()
            gpg_entry = self._find_gpg_secret(secrets)
            if gpg_entry is None:
                return  # No signing key configured -- signing stays off.

            secret_name, secret_source = gpg_entry
            key_material = secret_source.get_value()
            if not key_material:
                _logger.warning(
                    f'GPG signing key secret {secret_name} is empty; '
                    'commit signing disabled.'
                )
                return

            # Accept base64-encoded or raw ASCII-armored key material.
            armored = self._decode_key_material(key_material)
            if armored is None:
                _logger.warning(
                    f'GPG signing key {secret_name} is not valid ASCII-armored '
                    f'or base64-encoded key material; commit signing disabled.'
                )
                return

            # Upload the key to a temp file in the sandbox, import, then shred.
            # The upload keeps the key material out of the process list and
            # out of the bash API's command log on the sandbox volume.
            key_path = f'/tmp/.oh-gpg-import-{base62.encodebytes(os.urandom(16))}'
            if not await self._upload_secret_file(workspace, key_path, armored):
                _logger.warning(
                    'Failed to write GPG key file; commit signing disabled.'
                )
                return

            try:
                # Reload gpg-agent so a stale (possibly passphrase-protected)
                # cached key cannot shadow the fresh import.
                await workspace.execute_command(
                    'gpgconf --kill gpg-agent 2>/dev/null || true',
                    workspace.working_dir,
                )
                import_result = await workspace.execute_command(
                    f'chmod 600 {shlex.quote(key_path)} && '
                    f'gpg --batch --import {shlex.quote(key_path)}',
                    workspace.working_dir,
                )
            finally:
                await workspace.execute_command(
                    f'rm -f {shlex.quote(key_path)}',
                    workspace.working_dir,
                )

            if import_result.exit_code:
                _logger.warning(
                    f'GPG key import failed (exit {import_result.exit_code}): '
                    f'{import_result.stderr}'
                )
                return

            # Parse the imported key for the key ID and the UID's email.
            list_result = await workspace.execute_command(
                'gpg --list-secret-keys --keyid-format=long --with-colons',
                workspace.working_dir,
            )
            key_id, key_email, key_name = self._parse_gpg_key_info(list_result.stdout)
            if not key_id:
                _logger.warning(
                    'GPG key imported but no usable secret key found. '
                    'Ensure the secret contains the PRIVATE key (not just the '
                    'public key) and is passphrase-less.'
                )
                return

            # Enable signing and pin the key.
            await self._run_git_config(workspace, 'commit.gpgsign', 'true')
            await self._run_git_config(workspace, 'user.signingkey', key_id)

            # Pin the commit author to the key's UID. GitHub marks a commit
            # "Verified" only when the author email matches the key's UID, so
            # the key's identity overrides any pre-set git user settings.
            if key_email:
                await self._run_git_config(workspace, 'user.email', key_email)
            if key_name:
                await self._run_git_config(workspace, 'user.name', key_name)

            _logger.info(
                f'GPG commit signing enabled with key {key_id} '
                f'(uid={key_name} <{key_email}>)'
            )
        except Exception as e:
            _logger.warning(f'Failed to configure GPG signing: {e}')

    def _find_gpg_secret(
        self, secrets: dict[str, SecretSource]
    ) -> tuple[str, SecretSource] | None:
        """Return the (name, source) of the configured GPG secret, if any."""
        for name, source in secrets.items():
            if name and name.upper() in _GPG_SECRET_NAMES:
                return name, source
        return None

    @staticmethod
    def _decode_key_material(value: str) -> str | None:
        """Return ASCII-armored key text, accepting raw or base64 input.

        Returns ``None`` if the value is neither valid ASCII-armored PGP key
        material nor decodable base64 that yields such material.
        """
        if 'BEGIN PGP PRIVATE KEY BLOCK' in value:
            return value
        try:
            decoded = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            return None
        decoded_str = decoded.decode('utf-8', errors='replace')
        if 'BEGIN PGP PRIVATE KEY BLOCK' in decoded_str:
            return decoded_str
        return None

    @staticmethod
    def _parse_gpg_key_info(
        colons_output: str,
    ) -> tuple[str | None, str | None, str | None]:
        """Extract (key_id, email, name) from ``gpg --with-colons`` output.

        Looks for the first ``sec:`` line (the primary secret key) for the key
        ID, and the first ``uid:`` line for the user ID string. Returns
        ``(None, None, None)`` if no secret key is listed.
        """
        key_id: str | None = None
        email: str | None = None
        name: str | None = None
        for line in colons_output.splitlines():
            fields = line.split(':')
            if fields[0] == 'sec' and not key_id:
                # Field 5 is the key ID in --keyid-format=long.
                if len(fields) > 4 and fields[4]:
                    key_id = fields[4]
            elif fields[0] == 'uid' and not email:
                # The user ID string (e.g. "Name <email>") lives in field 10
                # of the colon format, but some variants place it elsewhere;
                # scan for the field containing the angle-bracketed address.
                uid_str = ''
                for f in fields[1:]:
                    if '<' in f and '>' in f:
                        uid_str = f
                        break
                if not uid_str:
                    # Fall back to the last non-empty field.
                    for f in reversed(fields[1:]):
                        if f:
                            uid_str = f
                            break
                if uid_str:
                    match = re.search(r'<([^>]+)>', uid_str)
                    if match:
                        email = match.group(1)
                    name = uid_str.split(' <')[0].strip() or None
            if key_id and email:
                break
        return key_id, email, name

    async def _run_git_config(
        self,
        workspace: AsyncRemoteWorkspace,
        key: str,
        value: str,
    ) -> None:
        """Set a global git config value, logging on failure."""
        cmd = f'git config --global {shlex.quote(key)} {shlex.quote(value)}'
        result = await workspace.execute_command(cmd, workspace.working_dir)
        if result.exit_code:
            _logger.warning(f'Git config {key} failed: {result.stderr}')

    async def clone_or_init_git_repo(
        self,
        task: AppConversationStartTask,
        workspace: AsyncRemoteWorkspace,
        sandbox: SandboxInfo | None = None,
    ):
        request = task.request

        # Create the projects directory if it does not exist yet
        parent = Path(workspace.working_dir).parent
        result = await workspace.execute_command(
            f'mkdir -p {workspace.working_dir}', parent
        )
        if result.exit_code:
            _logger.warning(f'mkdir failed: {result.stderr}')

        # Configure git user settings from user preferences
        await self._configure_git_user_settings(workspace)

        # Configure GPG commit signing if the user registered a GPG key secret.
        # Runs after _configure_git_user_settings so the key's UID can override
        # the commit author identity for host-side verification.
        await self._configure_gpg_signing(workspace)

        if not request.selected_repository:
            # A parent folder holding additional repositories stays a plain folder.
            if self.init_git_in_empty_workspace and not request.additional_repositories:
                _logger.debug('Initializing a new git repository in the workspace.')
                cmd = (
                    'git init && git config --global '
                    f'--add safe.directory {workspace.working_dir}'
                )
                result = await workspace.execute_command(cmd, workspace.working_dir)
                if result.exit_code:
                    _logger.warning(f'Git init failed: {result.stderr}')
            else:
                _logger.info('Not initializing a new git repository.')
            return

        user_info = await self.user_context.get_user_info()
        relay_clone_url = getattr(task, '_gitlab_relay_clone_url', None)
        remote_repo_url: str
        if isinstance(relay_clone_url, str):
            # The plain GitLab URL: the sandbox's git rewrites it to the relay,
            # and the remote it persists carries no credential (OHE-4328).
            remote_repo_url = relay_clone_url
        else:
            remote_repo_url = await self.user_context.get_authenticated_git_url(
                request.selected_repository,
                specified_provider=request.git_provider,
                git_provider_id=request.git_provider_id,
            )
        if not remote_repo_url:
            raise ValueError('Missing either Git token or valid repository')

        dir_name = request.selected_repository.split('/')[-1]
        if request.selected_branch:
            ensure_valid_git_branch_name(request.selected_branch)

        full_clone = bool(getattr(user_info, 'git_full_clone', False))
        cloned = await self._clone_repository(
            workspace,
            remote_repo_url,
            dir_name,
            request.selected_branch,
            request.git_provider,
            full_clone,
            task=task,
        )
        if not cloned:
            at_branch = (
                f' at branch {request.selected_branch!r}'
                if request.selected_branch
                else ''
            )
            raise ValueError(
                'Could not clone the selected repository '
                f'{request.selected_repository!r}{at_branch}. Check that the '
                'repository and branch exist and that you have access to '
                'them, then try again.'
            )

    async def _clone_repository(
        self,
        workspace: AsyncRemoteWorkspace,
        remote_repo_url: str,
        dir_name: str,
        branch: str | None,
        git_provider: ProviderType | None,
        full_clone: bool,
        task: AppConversationStartTask | None = None,
    ) -> bool:
        """Clone a repository into ``dir_name`` and check out its branch.

        Returns False when nothing usable was cloned. Never includes git's
        output in errors: the URL and that output can hold credentials.

        With ``task``, a repository under one of the ``<protocol>://<host>``
        contexts the setup flow installed a credential helper for
        (``_configure_git_credential_helpers``) is cloned with the URL stripped
        of its embedded credentials, so none lands in ``.git/config``
        (OHE-3812); the helper supplies the token to git. Otherwise the
        authenticated URL is cloned as before.
        """
        prefixes = getattr(task, '_git_credential_prefixes', None)
        if not isinstance(prefixes, (set, frozenset)):
            prefixes = frozenset()
        clean_url = _credential_helper_clone_url(remote_repo_url, prefixes)
        clone_url = remote_repo_url if clean_url is None else clean_url
        quoted_remote_repo_url = shlex.quote(clone_url)
        quoted_dir_name = shlex.quote(dir_name)
        git_dir = Path(workspace.working_dir) / dir_name
        azure_devops_bearer_token = await self._get_azure_devops_bearer_token_for_git(
            git_provider,
            remote_repo_url,
        )

        clone_flags = ''
        if not full_clone:
            clone_flags = ' --depth 1'
            if branch:
                clone_flags += f' --branch {shlex.quote(branch)}'

        # Clone the repo - this is the slow part!
        if azure_devops_bearer_token:
            auth_header = shlex.quote(
                f'Authorization: Bearer {azure_devops_bearer_token}'
            )
            clone_command = (
                f'git -c http.extraheader={auth_header} clone{clone_flags} '
                f'{quoted_remote_repo_url} {quoted_dir_name}'
            )
        else:
            clone_command = (
                f'git clone{clone_flags} {quoted_remote_repo_url} {quoted_dir_name}'
            )
        result = await workspace.execute_command(
            clone_command, workspace.working_dir, 120
        )
        if result.exit_code:
            _logger.warning(
                f'Git clone failed: {redact_url_credentials_in_text(result.stderr)}'
            )
            # A conversation sharing its sandbox (e.g. a sub-conversation) finds
            # the repository already cloned and keeps using it. Otherwise,
            # including an empty repository left by an earlier failed clone,
            # nothing usable was cloned.
            existing = await workspace.execute_command(
                f'test -d {quoted_dir_name}/.git && '
                f'git -C {quoted_dir_name} rev-parse --verify --quiet HEAD',
                workspace.working_dir,
            )
            if existing.exit_code:
                return False
            if clean_url is not None:
                await self._strip_origin_credentials(workspace, git_dir, prefixes)
            # A conversation started in the workspace of another one keeps the
            # checkout as it is: its branch and uncommitted changes stay.
            if (
                task is not None
                and task.request.sandbox_workspace == SandboxWorkspace.SAME
            ):
                return True

        # Checkout the appropriate branch
        if branch:
            # Needed for full clones; harmless no-op after shallow clones with --branch.
            checkout_command = f'git checkout {shlex.quote(branch)}'
        else:
            # Generate a random branch name to avoid conflicts
            random_str = base62.encodebytes(os.urandom(16))
            openhands_workspace_branch = f'openhands-workspace-{random_str}'
            checkout_command = (
                f'git checkout -b {shlex.quote(openhands_workspace_branch)}'
            )
        result = await workspace.execute_command(checkout_command, git_dir)
        if result.exit_code:
            _logger.warning(f'Git checkout failed: {result.stderr}')
        return True

    async def clone_additional_repositories(
        self,
        task: AppConversationStartTask,
        workspace: AsyncRemoteWorkspace,
    ) -> list[AdditionalRepository]:
        """Clone the request's additional repositories beside the main one.

        A repository that fails is reported in its result and never fails the
        start.
        """
        request = task.request
        if not request.additional_repositories:
            return []
        folders = assign_repository_folders(
            request.selected_repository, request.additional_repositories
        )
        user_info = await self.user_context.get_user_info()
        full_clone = bool(getattr(user_info, 'git_full_clone', False))
        semaphore = asyncio.Semaphore(_ADDITIONAL_CLONE_CONCURRENCY)

        async def clone(
            item: AdditionalRepositoryRequest, folder: str
        ) -> AdditionalRepository:
            async with semaphore:
                error = await self._clone_additional_repository(
                    workspace, item, folder, full_clone, task=task
                )
            return AdditionalRepository(
                repository=item.repository,
                branch=item.branch,
                git_provider=item.git_provider,
                git_provider_id=item.git_provider_id,
                folder=folder,
                path=f'{workspace.working_dir}/{folder}',
                status=(
                    AdditionalRepositoryStatus.FAILED
                    if error
                    else AdditionalRepositoryStatus.CLONED
                ),
                error=error,
            )

        return list(
            await asyncio.gather(
                *(
                    clone(item, folder)
                    for item, folder in zip(
                        request.additional_repositories, folders, strict=True
                    )
                )
            )
        )

    async def _clone_additional_repository(
        self,
        workspace: AsyncRemoteWorkspace,
        item: AdditionalRepositoryRequest,
        folder: str,
        full_clone: bool,
        task: AppConversationStartTask | None = None,
    ) -> str | None:
        """Clone one additional repository; return an error message on failure."""
        at_branch = f' at branch {item.branch!r}' if item.branch else ''
        failure = (
            f'Could not clone {item.repository!r}{at_branch}. Check that the '
            'repository and branch exist and that you have access to them.'
        )
        try:
            remote_repo_url = await self.user_context.get_authenticated_git_url(
                item.repository,
                specified_provider=item.git_provider,
                git_provider_id=item.git_provider_id,
            )
            if not remote_repo_url:
                return failure
            if await self._clone_repository(
                workspace,
                remote_repo_url,
                folder,
                item.branch,
                item.git_provider,
                full_clone,
                task=task,
            ):
                return None
        except Exception as exc:
            _logger.warning(
                'Additional repository clone failed: %s', type(exc).__name__
            )
        return failure

    async def _get_azure_devops_bearer_token_for_git(
        self,
        git_provider: ProviderType | None,
        remote_repo_url: str,
    ) -> str | None:
        if (
            git_provider != ProviderType.AZURE_DEVOPS
            and 'dev.azure.com' not in remote_repo_url
        ):
            return None

        return await get_azure_devops_bearer_token(self.user_context)

    async def _strip_origin_credentials(
        self, workspace: AsyncRemoteWorkspace, git_dir: Path, prefixes: Iterable[str]
    ) -> None:
        """Drop embedded credentials from ``origin`` of an already-present clone.

        A sub-conversation sharing its sandbox finds the repository cloned by an
        earlier conversation with the token in the remote URL. Now that a
        credential helper covers ``prefixes``, an origin under one of them is
        rewritten without its userinfo so the token leaves ``.git/config``.
        """
        result = await workspace.execute_command('git remote get-url origin', git_dir)
        if result.exit_code:
            return
        clean_url = _credential_helper_clone_url(result.stdout.strip(), prefixes)
        if clean_url is None:
            return
        result = await workspace.execute_command(
            f'git remote set-url origin {shlex.quote(clean_url)}', git_dir
        )
        if result.exit_code:
            _logger.warning(
                'Git remote set-url failed: '
                f'{redact_url_credentials_in_text(result.stderr)}'
            )

    async def _configure_gitlab_relay(
        self,
        workspace: AsyncRemoteWorkspace,
        relay_url: str | None,
        clone_url: str | None,
        lease: str | None,
    ) -> None:
        """Route the brokered project's git through the relay (OHE-4328).

        The lease goes to a mode-600 file in memory (``/dev/shm``), never into
        a command, a URL or ``.git/config``. A credential helper scoped to the
        relay's origin hands it to git; ``url.<relay>.insteadOf`` rewrites the
        exact project URL, so clone, fetch and push all take the relay while
        the remote git persists stays the plain GitLab URL. Both live in the
        global config under ``$HOME``, which a paused sandbox loses: an owner
        resume delivers them again with a new lease. Raises on any failure: a
        brokered sandbox has no other way to reach the project.
        """
        if not relay_url or not clone_url or not lease:
            raise ValueError('Brokered GitLab setup is incomplete')
        import os

        # OHE-4328: CA file for the relay URL only. Unset keeps git's trust.
        ca_file = os.environ.get('GITLAB_RELAY_SANDBOX_CA_FILE', '').strip()
        if ca_file and (
            not ca_file.startswith('/')
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in ca_file)
        ):
            raise ValueError('GITLAB_RELAY_SANDBOX_CA_FILE must be an absolute path')
        parsed = urlsplit(relay_url)
        relay_origin = urlunsplit((parsed.scheme, parsed.netloc, '', '', ''))
        setup = [
            f'lease_dir={shlex.quote(_GITLAB_RELAY_LEASE_DIR)}',
            'mkdir -p "$lease_dir"',
            'chmod 700 "$lease_dir"',
            'mkdir -p "$HOME/.openhands"',
            f'helper="{_GITLAB_RELAY_HELPER}"',
            f'printf %s {shlex.quote(_GITLAB_RELAY_HELPER_SCRIPT)} > "$helper"',
            'chmod 700 "$helper"',
        ]
        result = await workspace.execute_command(' && '.join(setup), '/')
        if result.exit_code:
            raise ValueError('Brokered GitLab helper setup failed')
        if not await self._upload_secret_file(
            workspace, _GITLAB_RELAY_LEASE_FILE, lease
        ):
            raise ValueError('Brokered GitLab lease delivery failed')
        helper_key = shlex.quote(f'credential.{relay_origin}.helper')
        commands = [
            f'chmod 600 {shlex.quote(_GITLAB_RELAY_LEASE_FILE)}',
            f'helper="{_GITLAB_RELAY_HELPER}"',
            # An empty entry first drops any helper inherited for the origin.
            f'{{ git config --global --unset-all {helper_key} || true; }}',
            f"git config --global --add {helper_key} ''",
            f'git config --global --add {helper_key} "!\\"$helper\\""',
            'git config --global '
            f'{shlex.quote(f"credential.{relay_origin}.username")} '
            f'{_GITLAB_RELAY_USERNAME}',
            'git config --global '
            f'{shlex.quote(f"http.{relay_origin}/.followRedirects")} false',
            'git config --global --replace-all '
            f'{shlex.quote(f"url.{relay_url}.insteadOf")} {shlex.quote(clone_url)}',
        ]
        if ca_file:
            # Trust the relay CA for the relay repository URL only, before any
            # clone, fetch or push. A missing mounted file fails the setup.
            # (A sandbox-wide GIT_SSL_CAINFO would override this; the chart
            # rejects one that differs.)
            commands += [
                f'test -r {shlex.quote(ca_file)}',
                'git config --global --replace-all '
                f'{shlex.quote(f"http.{relay_url}.sslCAInfo")} {shlex.quote(ca_file)}',
            ]
        result = await workspace.execute_command(' && '.join(commands), '/')
        if result.exit_code:
            raise ValueError('Brokered GitLab git configuration failed')

    async def _upload_secret_file(
        self, workspace: AsyncRemoteWorkspace, path: str, content: str
    ) -> bool:
        """Place ``content`` at the absolute ``path`` in the sandbox.

        Through the file upload, never a shell command: the bash API persists
        every command it runs, verbatim, on the sandbox volume (OHE-3812). The
        caller tightens the file's mode in its next command. False, with a log
        line and no exception, when the upload fails, so a start never breaks
        on a credential it can do without.
        """
        try:
            result = await workspace.file_upload(content.encode(), path)
        except Exception as exc:
            _logger.warning(f'Upload of {path} failed: {type(exc).__name__}')
            return False
        if not getattr(result, 'success', False):
            _logger.warning(
                f'Upload of {path} failed: {getattr(result, "error", None)}'
            )
            return False
        return True

    async def _configure_azure_devops_git_credentials(
        self,
        workspace: AsyncRemoteWorkspace,
        access_token: str | None,
        selected_repository: str | None,
        additional_repositories: Sequence[str] = (),
    ) -> None:
        """Deliver this conversation's Azure DevOps credential to the sandbox.

        Writes the per-conversation exchange JWT to a mode-600 file, installs the
        credential helper globally under ``$HOME`` and wires it for every Azure
        DevOps organization the user can reach, so plain git works on any of the
        user's Azure DevOps repos, not only the selected one. Mirrors
        ``_configure_marketplace_git_credentials``. Skips entirely when no token
        was minted for this conversation, so a sandbox without one is untouched.
        Entra tokens cannot ride in the authenticated URL, so the helper supplies
        them instead.
        """
        if not access_token:
            return
        orgs = await azure_devops_user_orgs(
            self.user_context, selected_repository, additional_repositories
        )
        if not orgs:
            return

        web_url = getattr(self, 'web_url', None)
        if web_url is None:
            _logger.debug(
                'Azure DevOps git credential helper has no configured web_url; '
                'it will rely on OH_WEBHOOKS_0_BASE_URL at runtime.'
            )
        helper_script = _azure_devops_credential_helper_script(web_url)
        # The helper first, then $HOME (which only the sandbox can expand) for
        # the token upload's absolute path. The token is uploaded rather than
        # written by a command: the bash API keeps every command it runs on the
        # sandbox volume (OHE-3812). Run in '/', which always exists (the
        # grouped per-conversation working dir may not yet); every path here is
        # absolute under $HOME.
        setup = [
            'mkdir -p "$HOME/.openhands"',
            'helper="$HOME/.openhands/azure-devops-credential-helper"',
            f'printf %s {shlex.quote(helper_script)} > "$helper"',
            'chmod 700 "$helper"',
            'printf %s "$HOME"',
        ]
        result = await workspace.execute_command(' && '.join(setup), '/')
        home = _sandbox_home(result)
        if home is None:
            _logger.warning(
                f'Azure DevOps git credential setup failed: {result.stderr}'
            )
            return
        token_file = f'{home}/{_AZURE_DEVOPS_ACCESS_TOKEN_SUBPATH}'
        if not await self._upload_secret_file(workspace, token_file, access_token):
            return
        commands = [
            f'chmod 600 {shlex.quote(token_file)}',
            'helper="$HOME/.openhands/azure-devops-credential-helper"',
            'git config --global credential.https://dev.azure.com.useHttpPath true',
        ]
        for org in orgs:
            prefix = f'credential.https://dev.azure.com/{org}'
            commands += [
                f'git config --global {shlex.quote(prefix + ".username")} oauth2',
                'git config --global --replace-all '
                f'{shlex.quote(prefix + ".helper")} "!\\"$helper\\""',
            ]
        result = await workspace.execute_command(' && '.join(commands), '/')
        if result.exit_code:
            _logger.warning(
                f'Azure DevOps git credential setup failed: {result.stderr}'
            )

    async def _git_credential_username(self, provider_handler, provider) -> str:
        """The git username to pair with ``provider``'s token.

        Bitbucket Data Center decides per server and token which username it
        accepts beside a bare token; ask its service, as the clone URL does.
        """
        if provider == ProviderType.BITBUCKET_DATA_CENTER:
            try:
                service = provider_handler.get_service(provider)
                username, _ = await service.get_git_credentials()
                if username:
                    return username
            except Exception as exc:
                _logger.debug(
                    f'Bitbucket Data Center git username lookup failed: {exc}'
                )
        return _GIT_CREDENTIAL_USERNAMES.get(provider, 'x-access-token')

    async def _configure_git_credential_helpers(
        self,
        workspace: AsyncRemoteWorkspace,
        access_tokens: Mapping[str, str] | None,
    ) -> set[str]:
        """Deliver this conversation's per-provider credentials to the sandbox.

        For each provider with a minted exchange JWT, uploads the JWT to a
        mode-600 file and configures the shared credential helper for that
        provider's git host (``credential.<protocol>://<host>``) in the global
        git config, so plain ``git clone/fetch/push`` of any repository on that
        host, from the agent's terminal or a hook, authenticates with the
        user's current token. Returns the ``<protocol>://<host>`` contexts
        whose helper is in place: ``_clone_repository`` clones repositories
        under them without the token in the remote URL. Empty, and the clones
        keep their authenticated URL, when nothing was minted or the setup
        failed. Azure DevOps is handled by
        ``_configure_azure_devops_git_credentials``.

        The JWTs go through the file upload rather than a shell command: the
        bash API keeps every command it runs on the sandbox volume (OHE-3812).
        """
        if not isinstance(access_tokens, Mapping) or not access_tokens:
            return set()
        # Each provider's git host, username and JWT, resolved before anything
        # touches the sandbox.
        targets: list[tuple[str, str, str, str]] = []
        for value, token in access_tokens.items():
            try:
                provider, git_provider_id = parse_credential_helper_key(value)
            except ValueError:
                continue
            if provider == ProviderType.AZURE_DEVOPS or not token:
                continue
            try:
                provider_handler = await self.user_context.get_provider_handler(
                    git_provider_id
                )
            except Exception as exc:
                _logger.debug(f'No provider handler for git credential helpers: {exc}')
                continue
            try:
                protocol, host = provider_handler.get_git_host(provider)
            except ValueError as exc:
                _logger.warning(f'Skipping git credential helper for {value}: {exc}')
                continue
            if not host:
                continue
            username = await self._git_credential_username(provider_handler, provider)
            targets.append((value, f'{protocol}://{host}', username, token))
        if not targets:
            return set()

        web_url = getattr(self, 'web_url', None)
        if web_url is None:
            _logger.debug(
                'Git credential helper has no configured web_url; '
                'it will rely on OH_WEBHOOKS_0_BASE_URL at runtime.'
            )
        helper_script = _git_credential_helper_script(web_url)
        # The helper and the token directory, then $HOME (which only the
        # sandbox can expand) for the uploads' absolute paths. Run in '/',
        # which always exists; every path here is absolute under $HOME.
        setup = [
            f'token_dir="{_GIT_CREDENTIAL_TOKEN_DIR}"',
            'mkdir -p "$token_dir"',
            'chmod 700 "$token_dir"',
            f'helper="{_GIT_CREDENTIAL_HELPER}"',
            f'printf %s {shlex.quote(helper_script)} > "$helper"',
            'chmod 700 "$helper"',
            'printf %s "$HOME"',
        ]
        result = await workspace.execute_command(' && '.join(setup), '/')
        home = _sandbox_home(result)
        if home is None:
            _logger.warning(f'Git credential helper setup failed: {result.stderr}')
            return set()

        commands = [f'helper="{_GIT_CREDENTIAL_HELPER}"']
        configured: list[str] = []
        prefixes: set[str] = set()
        for value, prefix, username, token in targets:
            token_file = f'{home}/{_GIT_CREDENTIAL_TOKEN_SUBDIR}/{value}.token'
            if not await self._upload_secret_file(workspace, token_file, token):
                continue
            username_key = f'credential.{prefix}.username'
            helper_key = f'credential.{prefix}.helper'
            commands += [
                f'chmod 600 {shlex.quote(token_file)}',
                f'git config --global {shlex.quote(username_key)} '
                f'{shlex.quote(username)}',
                'git config --global --replace-all '
                f'{shlex.quote(helper_key)} "!\\"$helper\\" {value}"',
            ]
            configured.append(f'{value}@{prefix}')
            prefixes.add(prefix)
        if not configured:
            return set()
        result = await workspace.execute_command(' && '.join(commands), '/')
        if result.exit_code:
            _logger.warning(f'Git credential helper setup failed: {result.stderr}')
            return set()
        _logger.info(f'Git credential helpers configured for {configured}')
        return prefixes

    async def _configure_marketplace_git_credentials(
        self,
        sandbox: SandboxInfo,
        agent_server_url: str,
        working_dir: str,
        registered_marketplaces: list[MarketplaceRegistration] | None,
    ) -> None:
        """Let the agent-server clone Azure DevOps marketplaces with an Entra token.

        PATs ride in the authenticated source URL; Entra tokens cannot, so the
        repository credential helper is installed globally for each org instead.
        This relies on the agent-server running marketplace git commands with its
        full environment (the SDK's ``_run_git_subprocess``, not ``sanitized_env``).
        """
        orgs = await azure_devops_marketplace_orgs(
            registered_marketplaces, self.user_context
        )
        if not orgs or not await get_azure_devops_bearer_token(self.user_context):
            return

        web_url = getattr(self, 'web_url', None)
        helper_script = _azure_devops_credential_helper_script(web_url)
        commands = [
            'helper="$HOME/.openhands/azure-devops-credential-helper"',
            'mkdir -p "$HOME/.openhands"',
            f'printf %s {shlex.quote(helper_script)} > "$helper"',
            'chmod 700 "$helper"',
            'git config --global credential.https://dev.azure.com.useHttpPath true',
        ]
        for org in orgs:
            prefix = f'credential.https://dev.azure.com/{org}'
            commands += [
                f'git config --global {shlex.quote(prefix + ".username")} oauth2',
                'git config --global --replace-all '
                f'{shlex.quote(prefix + ".helper")} "!\\"$helper\\""',
            ]
        try:
            workspace = AsyncRemoteWorkspace(
                host=agent_server_url,
                api_key=sandbox.session_api_key,
                working_dir=working_dir,
            )
            try:
                result = await workspace.execute_command(' && '.join(commands), '/')
            finally:
                await workspace.reset_client()
            if result.exit_code:
                _logger.warning(
                    'Azure DevOps marketplace credential helper setup failed: '
                    f'{result.stderr}'
                )
        except Exception as e:
            _logger.warning(
                f'Azure DevOps marketplace credential helper setup failed: {e}'
            )

    async def maybe_run_setup_script(
        self,
        workspace: AsyncRemoteWorkspace,
        project_dir: str,
    ) -> str | None:
        """Run .openhands/setup.sh if it exists in the project root.

        The agent server runs commands with /bin/sh, so the script is run by
        bash explicitly (it may use bash syntax and need not be executable).
        A repository without the script is a no-op. Its output is never read,
        so bash gets /dev/null for stdin, stdout and stderr: a process the
        script leaves running in the background then holds none of the agent
        server's output pipes, which the server waits on before it reports the
        exit code.

        The command is started and polled with cooperative waits, so a long
        script does not hold the event loop. One monotonic deadline bounds the
        start, the polls and the wait; a command still running when it passes,
        when its output is lost, or when the start is cancelled is stopped
        with a bounded request. The launch is never retried.

        Args:
            workspace: Remote workspace for command execution.
            project_dir: Project root directory (repo root when a repo is selected).

        Returns:
            None when the script succeeded or does not exist; otherwise a
            warning that names only the script and, for an observed exit, its
            exit code, never its output. Cancellation propagates.
        """
        setup_script = shlex.quote(f'{project_dir}/{SETUP_SCRIPT}')
        command = (
            f'if [ -f {setup_script} ]; then '
            f'bash {setup_script} </dev/null >/dev/null 2>&1; fi'
        )
        deadline = asyncio.timeout(SETUP_SCRIPT_TIMEOUT_SECONDS)
        command_id: str | None = None
        exit_code: Any = None
        try:
            async with deadline:
                command_id = await workspace.start_command(
                    command,
                    cwd=project_dir,
                    timeout=SETUP_SCRIPT_TIMEOUT_SECONDS
                    + _SETUP_SCRIPT_SERVER_GRACE_SECONDS,
                )
                exit_code = await self._wait_for_setup_script_exit(
                    workspace, command_id
                )
        except Exception as e:
            if deadline.expired():
                return (
                    f'{SETUP_SCRIPT} did not finish within '
                    f'{SETUP_SCRIPT_TIMEOUT_SECONDS} seconds.'
                )
            # The start or the output reads failed: no result to report. Only
            # the type is logged; the message can carry a URL or a response.
            _logger.info(
                'No result from the repository setup script',
                extra={'error_type': type(e).__name__},
            )
            return f'No result was received from {SETUP_SCRIPT}.'
        finally:
            if command_id is not None and exit_code is None:
                await self._stop_setup_script(workspace, command_id)
        if not isinstance(exit_code, int) or exit_code < 0:
            # Not a shell exit status: the agent server reports -1 when it
            # stops a command at its own limit or cannot run it.
            return f'No exit status was received from {SETUP_SCRIPT}.'
        if exit_code:
            return f'{SETUP_SCRIPT} exited with code {exit_code}.'
        return None

    async def _wait_for_setup_script_exit(
        self, workspace: AsyncRemoteWorkspace, command_id: str
    ) -> Any:
        """Poll the command's latest output until it carries an exit code."""
        read_failures = 0
        while True:
            try:
                output = await workspace.get_command_output(command_id)
            except Exception:
                read_failures += 1
                if read_failures >= _SETUP_SCRIPT_MAX_READ_FAILURES:
                    raise
                output = None
            else:
                read_failures = 0
            if output is not None and output.get('exit_code') is not None:
                return output['exit_code']
            await asyncio.sleep(_SETUP_SCRIPT_POLL_SECONDS)

    async def _stop_setup_script(
        self, workspace: AsyncRemoteWorkspace, command_id: str
    ) -> None:
        try:
            async with asyncio.timeout(_SETUP_SCRIPT_STOP_TIMEOUT_SECONDS):
                await workspace.stop_command(command_id)
        except Exception as e:
            # The agent server stops it at its own, later limit.
            _logger.info(
                'Could not stop the repository setup script',
                extra={'error_type': type(e).__name__},
            )

    async def maybe_setup_git_hooks(
        self,
        workspace: AsyncRemoteWorkspace,
        project_dir: str,
    ):
        """Set up git hooks if .openhands/pre-commit.sh exists in the project root.

        Args:
            workspace: Remote workspace for command execution.
            project_dir: Project root directory (repo root when a repo is selected).
        """
        command = 'mkdir -p .git/hooks && chmod +x .openhands/pre-commit.sh'
        pre_commit_command_result = await workspace.execute_command(
            command, project_dir
        )
        if pre_commit_command_result.exit_code:
            return

        # File transfers need absolute paths inside the repository.
        hook_path = f'{project_dir}/{PRE_COMMIT_HOOK}'
        local_hook_path = f'{project_dir}/{PRE_COMMIT_LOCAL}'

        # Check if there's an existing pre-commit hook
        with tempfile.TemporaryDirectory() as temp_dir:
            existing_hook = Path(temp_dir) / 'pre-commit'
            download_result = await workspace.file_download(hook_path, existing_hook)
            if download_result.success:
                _logger.info('Preserving existing pre-commit hook')
                # an existing pre-commit hook exists
                if (
                    'This hook was installed by OpenHands'
                    not in existing_hook.read_text(errors='replace')
                ):
                    # Move the existing hook to pre-commit.local
                    command = (
                        f'mv {shlex.quote(hook_path)} {shlex.quote(local_hook_path)} && '
                        f'chmod +x {shlex.quote(local_hook_path)}'
                    )
                    mv_chmod_result = await workspace.execute_command(
                        command, project_dir
                    )
                    if mv_chmod_result.exit_code != 0:
                        _logger.error(
                            f'Failed to preserve existing pre-commit hook: {mv_chmod_result.stderr}',
                        )
                        return

        # write the pre-commit hook
        upload_result = await workspace.file_upload(
            source_path=Path(__file__).parent / 'git' / 'pre-commit.sh',
            destination_path=hook_path,
        )
        if not upload_result.success:
            _logger.error(f'Failed to write pre-commit hook: {upload_result.error}')
            return

        # Make the pre-commit hook executable
        chmod_result = await workspace.execute_command(
            f'chmod +x {shlex.quote(hook_path)}', project_dir
        )
        if chmod_result.exit_code:
            _logger.error(
                f'Failed to make pre-commit hook executable: {chmod_result.stderr}'
            )
            return

        _logger.info('Git pre-commit hook installed successfully')

    async def maybe_inject_memory_context(
        self,
        workspace: AsyncRemoteWorkspace,
        project_dir: str,
    ) -> None:
        """Inject the user's stored memory context into the sandbox.

        If the user has ``enable_memory_context`` enabled and a non-empty
        ``memory_context`` on their user record, writes the content to
        ``<project_dir>/.openhands/memory/MEMORY.md`` in the sandbox so the
        SDK's ``load_memory()`` picks it up on the first
        ``send_message()``/``run()``.

        Args:
            workspace: Remote workspace for command execution.
            project_dir: Project root directory (repo root when a repo is selected).
        """
        try:
            user_info = await self.user_context.get_user_info()
        except Exception as e:
            _logger.warning(f'Failed to get user info for memory injection: {e}')
            return

        if not getattr(user_info, 'enable_memory_context', False):
            return

        memory_context = getattr(user_info, 'memory_context', None)
        if not memory_context:
            return

        memory_dir = f'{project_dir}/.openhands/memory'
        memory_file = f'{memory_dir}/MEMORY.md'

        # Create the memory directory and write the file content. The content
        # is base64-encoded to safely handle arbitrary text (quotes, special
        # chars, newlines) through a shell command.
        encoded = base64.b64encode(memory_context.encode('utf-8')).decode('ascii')
        command = (
            f'mkdir -p {memory_dir} && echo "{encoded}" | base64 -d > {memory_file}'
        )
        result = await workspace.execute_command(command, project_dir)
        if result.exit_code:
            _logger.error(f'Failed to write memory context to sandbox: {result.stderr}')
        else:
            _logger.info(
                'Injected memory_context (%d chars) into sandbox at %s',
                len(memory_context),
                memory_file,
            )

    def _create_condenser(
        self,
        llm: LLM,
        agent_type: AgentType,
        condenser_max_size: int | None,
    ) -> LLMSummarizingCondenser:
        """Create a condenser based on user settings and agent type.

        Args:
            llm: The LLM instance to use for condensation
            agent_type: Type of agent (PLAN or DEFAULT)
            condenser_max_size: condenser_max_size setting

        Returns:
            Configured LLMSummarizingCondenser instance
        """
        # LLMSummarizingCondenser SDK defaults: max_size=240, keep_first=2
        condenser_kwargs: dict[str, Any] = {
            'llm': llm.model_copy(
                update={
                    'usage_id': (
                        'condenser'
                        if agent_type == AgentType.DEFAULT
                        else 'planning_condenser'
                    )
                }
            ),
        }
        # Only override max_size if user has a custom value
        if condenser_max_size is not None:
            condenser_kwargs['max_size'] = condenser_max_size

        condenser = LLMSummarizingCondenser(**condenser_kwargs)

        return condenser

    def _create_security_analyzer_from_string(
        self, security_analyzer_str: str | None
    ) -> SecurityAnalyzerBase | None:
        """Convert security analyzer string from settings to SecurityAnalyzerBase instance.

        Args:
            security_analyzer_str: String value from settings. Valid values:
                - "llm" -> LLMSecurityAnalyzer
                - "none" or None -> None
                - Other values -> None (unsupported analyzers are ignored)

        Returns:
            SecurityAnalyzerBase instance or None
        """
        if not security_analyzer_str or security_analyzer_str.lower() == 'none':
            return None

        if security_analyzer_str.lower() == 'llm':
            return LLMSecurityAnalyzer()

        # For unknown values, log a warning and return None
        _logger.warning(
            f'Unknown security analyzer value: {security_analyzer_str}. '
            'Supported values: "llm", "none". Defaulting to None.'
        )
        return None

    def _select_confirmation_policy(
        self, confirmation_mode: bool, security_analyzer: str | None
    ) -> ConfirmationPolicyBase:
        """Choose confirmation policy using only mode flag and analyzer string.

        Same mapping as launch and the org verification floor.
        """
        return build_confirmation_policy(confirmation_mode, security_analyzer)

    async def _set_security_analyzer_from_settings(
        self,
        agent_server_url: str,
        session_api_key: str | None,
        conversation_id: UUID,
        security_analyzer_str: str | None,
        httpx_client: 'httpx.AsyncClient',
    ) -> None:
        """Set security analyzer on conversation using only the analyzer string.

        Args:
            agent_server_url: URL of the agent server
            session_api_key: Session API key for authentication
            conversation_id: ID of the conversation to update
            security_analyzer_str: String value from settings
            httpx_client: HTTP client for making API requests
        """
        if session_api_key is None:
            return

        security_analyzer = self._create_security_analyzer_from_string(
            security_analyzer_str
        )

        # Only make API call if we have a security analyzer to set
        # (None is the default, so we can skip the call if it's None)
        if security_analyzer is None:
            return

        try:
            # Prepare the request payload
            payload = {'security_analyzer': security_analyzer.model_dump()}

            # Call agent server API to set security analyzer
            response = await httpx_client.post(
                f'{agent_server_url}/api/conversations/{conversation_id}/security_analyzer',
                json=payload,
                headers={'X-Session-API-Key': session_api_key},
                timeout=30.0,
            )
            response.raise_for_status()
            _logger.info(
                f'Successfully set security analyzer for conversation {conversation_id}'
            )
        except Exception as e:
            # Log error but don't fail conversation creation
            _logger.warning(
                f'Failed to set security analyzer for conversation {conversation_id}: {e}',
                exc_info=True,
            )
