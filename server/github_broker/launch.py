"""Plan a fresh, service-account GitHub App automation launch."""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

import httpx

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationStartRequest,
    BrokeredAutomationStart,
    ConversationTrigger,
)
from openhands.app_server.integrations.service_types import ProviderType
from server.github_broker.config import (
    github_broker_allowed_for_org,
    is_github_broker_enabled,
)
from server.github_broker.token_adapter import (
    GitHubBrokerRefusal,
    load_github_connection,
    mint_repository_token,
    revoke_probe_token,
    valid_github_repository,
)
from server.gitlab_relay.config import (
    gitlab_relay_base_url,
    relay_direct_listener_declared,
)
from server.gitlab_relay.launch import BrokeredScope, GitLabBrokerError
from server.gitlab_relay.runtime_identity import runtime_declares_pod_identity

if TYPE_CHECKING:
    from openhands.app_server.user.user_context import UserContext


@dataclass(frozen=True)
class GitHubBrokeredScope(BrokeredScope):
    github_app_id: int
    github_installation_id: int
    github_connection_version: datetime
    provider: str = 'github'


async def plan_github_brokered_automation(
    request: AppConversationStartRequest,
    user_context: 'UserContext',
    org_id: UUID | None,
    intent: BrokeredAutomationStart,
) -> GitHubBrokeredScope:
    if (
        not is_github_broker_enabled()
        or not github_broker_allowed_for_org(org_id)
        or gitlab_relay_base_url() is None
        or not relay_direct_listener_declared()
        or not await runtime_declares_pod_identity()
    ):
        raise GitLabBrokerError(
            503, 'github_broker_unavailable', 'Brokered GitHub access is unavailable.'
        )
    choice = request.github_broker
    repository = intent.github_repository
    access = intent.github_access
    if (
        intent.provider != 'github'
        or choice is None
        or request.gitlab_broker is not None
        or request.trigger != ConversationTrigger.AUTOMATION
        or request.source_conversation_id is not None
        or request.sandbox_id is not None
        or request.parent_conversation_id is not None
        or request.additional_repositories
        or request.plugins
        or request.secrets
        or request.client_tools
        or request.git_provider_id is not None
        or request.git_provider != ProviderType.GITHUB
        or repository is None
        or access is None
        or repository != choice.repository
        or access != choice.access
        or request.selected_repository != repository
        or intent.host != 'github.com'
        or not valid_github_repository(repository)
        or intent.app_id is None
        or intent.installation_id is None
    ):
        raise GitLabBrokerError(
            400, 'github_broker_scope', 'Unsupported brokered GitHub automation start.'
        )
    user_id = await user_context.get_user_id()
    if user_id is None or org_id is None:
        raise GitLabBrokerError(
            403, 'github_broker_identity', 'Organization authorization required.'
        )
    try:
        connection = await load_github_connection(
            org_id,
            UUID(str(user_id)),
            app_id=intent.app_id,
            installation_id=intent.installation_id,
        )
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            probe = await mint_repository_token(
                client,
                app_id=intent.app_id,
                installation_id=intent.installation_id,
                private_key=connection.credentials['private_key'],
                repository_id=intent.project_id,
                repository=repository,
                access=access,
            )
            await revoke_probe_token(client, probe)
    except GitHubBrokerRefusal as exc:
        raise GitLabBrokerError(
            503 if exc.transient else 409,
            f'github_broker_{exc.reason}',
            'The saved GitHub repository or connection cannot be used.',
        ) from None
    return GitHubBrokeredScope(
        user_id=UUID(str(user_id)),
        org_id=org_id,
        git_provider_id=None,
        gitlab_host='github.com',
        project_id=intent.project_id,
        project_path=repository,
        access=access,
        github_app_id=intent.app_id,
        github_installation_id=intent.installation_id,
        github_connection_version=connection.updated_at,
    )
