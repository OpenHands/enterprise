"""Access levels for API keys.

An API key may carry one access level, stored in ``api_keys.token_role``. A
request made with such a key is allowed only on the routes listed here for its
level. The role checks inside each route still run afterwards, so the key can
never do more than its owner's role allows. A key with no level has full
access, which is how every key behaved before levels existed.

Routes are denied unless listed: a new route is out of reach of every level
until someone adds it to ``_SCOPE_ROUTES``. Before listing a route, check that
its response cannot carry a credential.

Only ``read_only`` and ``org_auditor`` contain a key. The levels that start
agents or automations do not: a run still receives its owner's unrestricted
keys. Likewise ``provisioner``, which returns keys for the users it provisions.
"""

from dataclasses import dataclass

from fastapi import HTTPException, Request, status
from fastapi.routing import APIRoute

from server.auth.authorization import Permission
from server.logger import logger

# Accepted when creating a key; stored as NULL.
FULL_ACCESS = 'full_access'

# The session key of a sandbox, and the routes that read its filesystem.
SANDBOXES_CONNECT = 'sandboxes:connect'
AUTOMATIONS_WRITE_OWN = 'automation:automations:write:own'
AUTOMATIONS_WRITE_ORG = 'automation:automations:write:org'
# The LLM gateway admin API refuses every API key without this scope, including
# full-access keys; see server.llm_gateway.admin_access.
LLM_GATEWAY_ADMIN = 'org:llm_gateway:admin'


@dataclass(frozen=True)
class AccessLevel:
    scopes: frozenset[str]
    # The permission a user must hold to create a key with this level, so that
    # nobody is offered a level their role cannot use.
    required_permission: Permission | None = None


_READ_ONLY = frozenset(
    {
        'identity:read',
        'org:read',
        'conversations:read',
        'sandboxes:read',
        'settings:read',
        'secrets:read',
        'automation:worklogs:read',
    }
)
_RUN_AGENTS = frozenset(
    {
        'conversations:start',
        'conversations:write',
        'conversations:inject',
        'conversations:delete',
        'sandboxes:write',
        'sandboxes:delete',
        'git:read',
    }
)
_ORG_AUDITOR = _READ_ONLY | {'org:conversations:read', 'billing:read'}

ACCESS_LEVELS: dict[str, AccessLevel] = {
    'read_only': AccessLevel(_READ_ONLY),
    'agent_runner': AccessLevel(
        _READ_ONLY | _RUN_AGENTS | {SANDBOXES_CONNECT, 'mcp:invoke'}
    ),
    'automation_builder': AccessLevel(
        _READ_ONLY | _RUN_AGENTS | {AUTOMATIONS_WRITE_OWN}
    ),
    'org_auditor': AccessLevel(_ORG_AUDITOR, Permission.VIEW_ORG_CONVERSATIONS),
    'org_admin': AccessLevel(
        _ORG_AUDITOR
        | {
            'org:settings:write',
            'org:llm:write',
            'org:members:write',
            'org:secrets:write',
            'org:mcp_servers:write',
            'org:integrations:write',
            'org:service_accounts:write',
            'org:budgets:write',
            'org:conversations:write',
            'mcp:invoke',
            AUTOMATIONS_WRITE_ORG,
            LLM_GATEWAY_ADMIN,
        },
        Permission.EDIT_ORG_SETTINGS,
    ),
    'provisioner': AccessLevel(
        frozenset(
            {
                'identity:read',
                'instance:read',
                'instance:orgs:write',
                'instance:users:provision',
                'org:members:write',
            }
        ),
        Permission.CREATE_ORGANIZATION,
    ),
}

_SCOPE_ROUTES: dict[str, tuple[str, ...]] = {
    'identity:read': (
        'GET /api/admin/instance-settings',
        'GET /api/admin/setup-state',
        'GET /api/admin/super-admins/me',
        'GET /api/keys/current',
        'GET /api/license/usage',
        'GET /api/organizations',
        'GET /api/v1/users/git-info',
        'GET /api/v1/users/git-organizations',
        # The automation service authenticates every caller through this route.
        'GET /api/v1/users/me',
    ),
    'org:read': (
        'GET /api/agent-profiles',
        'GET /api/agent-profiles/{name}',
        'POST /api/agent-profiles/{name}/materialize',
        'GET /api/organizations/app',
        'GET /api/organizations/llm',
        'GET /api/organizations/{org_id}',
        'GET /api/organizations/{org_id}/budgets/me',
        'GET /api/organizations/{org_id}/canvas-extensions/installed',
        'GET /api/organizations/{org_id}/canvas-extensions/installed/{name}/bundle',
        'GET /api/organizations/{org_id}/conversations/my-usage',
        'GET /api/organizations/{org_id}/git-claims',
        'GET /api/organizations/{org_id}/mcp-servers',
        'GET /api/organizations/{org_id}/members',
        'GET /api/organizations/{org_id}/members/count',
        'GET /api/organizations/{org_id}/members/{user_id}',
        'GET /api/organizations/{org_id}/meta-profiles',
        'GET /api/organizations/{org_id}/meta-profiles/{name}',
        'GET /api/organizations/{org_id}/profiles',
        'GET /api/organizations/{org_id}/profiles/{name}',
        'GET /api/organizations/{org_id}/provider-connections',
        'GET /api/organizations/{org_id}/secrets',
        'GET /api/organizations/{org_id}/secrets/{secret_name}/version',
        'GET /api/organizations/{org_id}/service-accounts',
        'GET /api/organizations/{org_id}/service-accounts/{sa_id}',
        'GET /api/organizations/{org_id}/service-accounts/{sa_id}/secrets',
        'GET /api/organizations/{org_id}/settings',
        'GET /api/tools/catalog',
    ),
    'conversations:read': (
        'GET /api/v1/app-conversations',
        'GET /api/v1/app-conversations/count',
        'GET /api/v1/app-conversations/search',
        'GET /api/v1/app-conversations/start-tasks/count',
        # The trajectory export: the same events as the routes below, zipped.
        'GET /api/v1/app-conversations/{conversation_id}/download',
        'GET /api/v1/app-conversations/{conversation_id}/hooks',
        'GET /api/v1/app-conversations/{conversation_id}/skills',
        'GET /api/v1/conversation/{conversation_id}/events',
        'GET /api/v1/conversation/{conversation_id}/events/count',
        'GET /api/v1/conversation/{conversation_id}/events/search',
    ),
    'sandboxes:read': (
        'GET /api/v1/sandboxes',
        'GET /api/v1/sandboxes/search',
    ),
    'settings:read': (
        'GET /api/users/app',
        'GET /api/v1/settings',
        'GET /api/v1/settings/agent-schema',
        'GET /api/v1/settings/conversation-schema',
        'GET /api/v1/settings/profiles',
        'GET /api/v1/settings/profiles/{name}',
        'GET /api/v1/skills/search',
    ),
    'secrets:read': (
        'GET /api/v1/secrets/oauth-tokens',
        'GET /api/v1/secrets/search',
    ),
    'automation:worklogs:read': (
        'GET /api/organizations/{org_id}/factories/{factory_id}/entries',
        'GET /api/organizations/{org_id}/factories/{factory_id}/worklogs',
        'GET /api/organizations/{org_id}/factories/{factory_id}/worklogs/{worklog}/entries',
        'GET /api/organizations/{org_id}/worklog-summaries',
    ),
    'conversations:start': (
        'POST /api/v1/app-conversations',
        'POST /api/v1/app-conversations/stream-start',
        # Start tasks belong to starting a conversation.
        'GET /api/v1/app-conversations/start-tasks',
        'GET /api/v1/app-conversations/start-tasks/search',
    ),
    'conversations:write': (
        'PATCH /api/v1/app-conversations/{conversation_id}',
        'POST /api/v1/app-conversations/{conversation_id}/send-message',
        'POST /api/v1/app-conversations/{conversation_id}/switch_acp_effort',
        'POST /api/v1/app-conversations/{conversation_id}/switch_acp_model',
        'POST /api/v1/app-conversations/{conversation_id}/switch_profile',
        'POST /api/v1/conversations/{conversation_id}/pending-messages',
    ),
    'conversations:inject': (
        'POST /api/v1/app-conversations/{conversation_id}/mcp',
        'POST /api/v1/app-conversations/{conversation_id}/secrets',
    ),
    'conversations:delete': ('DELETE /api/v1/app-conversations/{conversation_id}',),
    'sandboxes:write': (
        # Specs are only needed to start a sandbox.
        'GET /api/v1/sandbox-specs',
        'GET /api/v1/sandbox-specs/search',
        'POST /api/v1/sandboxes',
        'POST /api/v1/sandboxes/start-with-agent-profile',
        'POST /api/v1/sandboxes/{sandbox_id}/pause',
        'POST /api/v1/sandboxes/{sandbox_id}/resume',
    ),
    'sandboxes:delete': ('DELETE /api/v1/sandboxes/{sandbox_id}',),
    # These routes read the sandbox filesystem, including the plan artifact.
    SANDBOXES_CONNECT: (
        'GET /api/v1/app-conversations/{conversation_id}/file',
        'GET /api/v1/app-conversations/{conversation_id}/files',
        'GET /api/v1/app-conversations/{conversation_id}/git/changes',
        'GET /api/v1/app-conversations/{conversation_id}/git/diff',
        'GET /api/v1/app-conversations/{conversation_id}/plan',
    ),
    'git:read': (
        'GET /api/v1/git/branches/search',
        'GET /api/v1/git/installations/search',
        'GET /api/v1/git/repositories/details',
        'GET /api/v1/git/repositories/search',
        'GET /api/v1/git/suggested-tasks/search',
        'GET /oauth/git-providers',
        'POST /oauth/git-providers/{provider_id}/check',
    ),
    'mcp:invoke': (
        'DELETE /api/organizations/{org_id}/mcp-servers/{name}/connection',
        'PUT /api/organizations/{org_id}/mcp-servers/{name}/connection',
        'POST /api/v1/mcp/oauth/start',
        'GET /api/v1/mcp/oauth/status/{job_id}',
        'POST /api/v1/mcp/servers/{server_name}/call-tool',
        'POST /api/v1/mcp/test',
    ),
    'org:conversations:read': (
        'GET /api/organizations/{org_id}/conversations',
        'GET /api/organizations/{org_id}/conversations/export',
        'GET /api/organizations/{org_id}/conversations/stats',
        'GET /api/organizations/{org_id}/conversations/usage-stats',
        'GET /api/organizations/{org_id}/conversations/user-usage',
        'GET /api/organizations/{org_id}/conversations/{conversation_id}',
        'GET /api/organizations/{org_id}/conversations/{conversation_id}/usage',
    ),
    'billing:read': (
        'GET /api/billing/credits',
        'POST /api/billing/has-payment-method',
        'GET /api/billing/subscription-access',
        'GET /api/organizations/{org_id}/budgets',
        'GET /api/organizations/{org_id}/members/financial',
        'GET /api/quota/status',
    ),
    'org:settings:write': (
        'DELETE /api/agent-profiles/{profile_id}/org-default',
        'POST /api/agent-profiles/{profile_id}/org-default',
        'PATCH /api/organizations/{org_id}',
        'PATCH /api/organizations/{org_id}/canvas-extensions/installed/{name}',
        'PATCH /api/organizations/{org_id}/settings',
    ),
    'org:llm:write': (
        'POST /api/organizations/llm',
        'PATCH /api/organizations/{org_id}/meta-profiles',
        'DELETE /api/organizations/{org_id}/meta-profiles/{name}',
        'POST /api/organizations/{org_id}/meta-profiles/{name}',
        'POST /api/organizations/{org_id}/meta-profiles/{name}/activate',
        'POST /api/organizations/{org_id}/meta-profiles/{name}/deactivate',
        'DELETE /api/organizations/{org_id}/profiles/{name}',
        'POST /api/organizations/{org_id}/profiles/{name}',
        'POST /api/organizations/{org_id}/profiles/{name}/activate',
        'POST /api/organizations/{org_id}/profiles/{name}/rename',
        'POST /api/organizations/{org_id}/provider-connections',
        'DELETE /api/organizations/{org_id}/provider-connections/{connection_id}',
        'PATCH /api/organizations/{org_id}/provider-connections/{connection_id}',
    ),
    'org:members:write': (
        # Invitations are read by whoever may send them.
        'GET /api/organizations/{org_id}/members/invite',
        'POST /api/organizations/{org_id}/members/invite',
        'DELETE /api/organizations/{org_id}/members/invite/{invitation_id}',
        'DELETE /api/organizations/{org_id}/members/{user_id}',
        'PATCH /api/organizations/{org_id}/members/{user_id}',
    ),
    'org:secrets:write': (
        'POST /api/organizations/{org_id}/secrets',
        'DELETE /api/organizations/{org_id}/secrets/{secret_name}',
        'PUT /api/organizations/{org_id}/secrets/{secret_name}',
        'PUT /api/organizations/{org_id}/secrets/{secret_name}/value',
    ),
    'org:mcp_servers:write': (
        'POST /api/organizations/{org_id}/mcp-servers',
        'DELETE /api/organizations/{org_id}/mcp-servers/{name}',
        'PUT /api/organizations/{org_id}/mcp-servers/{name}',
    ),
    'org:integrations:write': (
        'POST /api/organizations/{org_id}/git-claims',
        'DELETE /api/organizations/{org_id}/git-claims/{claim_id}',
        'POST /integration/jira-dc/workspaces',
        'POST /integration/jira/workspaces',
    ),
    'org:service_accounts:write': (
        'POST /api/organizations/{org_id}/service-accounts',
        'DELETE /api/organizations/{org_id}/service-accounts/{sa_id}',
        'PATCH /api/organizations/{org_id}/service-accounts/{sa_id}',
        'POST /api/organizations/{org_id}/service-accounts/{sa_id}/disable',
        'POST /api/organizations/{org_id}/service-accounts/{sa_id}/enable',
        'DELETE /api/organizations/{org_id}/service-accounts/{sa_id}/secrets/{secret_name}',
        'PUT /api/organizations/{org_id}/service-accounts/{sa_id}/secrets/{secret_name}',
    ),
    # No response returns a member's key; see server.llm_gateway.admin_routes.
    LLM_GATEWAY_ADMIN: (
        'GET /api/organizations/{org_id}/llm-gateway',
        'PUT /api/organizations/{org_id}/llm-gateway',
        'POST /api/organizations/{org_id}/llm-gateway/probe',
        'GET /api/organizations/{org_id}/llm-gateway/credentials',
        'PUT /api/organizations/{org_id}/llm-gateway/credentials/{user_id}',
        'PATCH /api/organizations/{org_id}/llm-gateway/credentials/{user_id}',
        'DELETE /api/organizations/{org_id}/llm-gateway/credentials/{user_id}',
        'POST /api/organizations/{org_id}/llm-gateway/credentials/import',
    ),
    'org:budgets:write': (
        'PATCH /api/organizations/{org_id}/budgets',
        'DELETE /api/organizations/{org_id}/budgets/overrides/{user_id}',
        'PUT /api/organizations/{org_id}/budgets/overrides/{user_id}',
    ),
    'org:conversations:write': (
        'POST /api/organizations/{org_id}/conversations/{conversation_id}/stop',
    ),
    'instance:read': (
        'GET /api/admin/directory/users',
        'GET /api/admin/directory/users/{user_id}',
        'GET /api/admin/feature-flags',
        'GET /api/admin/feature-flags/{key}',
        'GET /api/admin/oauth-providers',
        'GET /api/admin/oauth-providers/{provider_id}',
        'GET /api/admin/oauth-providers/{provider_id}/users',
        'GET /api/admin/organizations',
        'GET /api/admin/quota/requests',
        'GET /api/admin/super-admins',
        'GET /api/admin/users',
        'GET /api/admin/users/count',
        'GET /api/admin/warm-runtimes/{name}/access',
        'GET /api/admin/warm-runtimes/{name}/test/{test_id}',
        'GET /api/license',
    ),
    'instance:orgs:write': (
        'DELETE /api/admin/organizations/{org_id}',
        'PATCH /api/admin/organizations/{org_id}',
        'POST /api/organizations',
    ),
    'instance:users:provision': (
        'POST /api/idp/password-users',
        'POST /api/organizations/provision-user',
    ),
}

# (method, route path template) -> the scope a key needs to call it.
ROUTE_SCOPES: dict[tuple[str, str], str] = {
    (method, path): scope
    for scope, routes in _SCOPE_ROUTES.items()
    for method, path in (route.split(' ', 1) for route in routes)
}


def has_scope(token_role: str | None, scope: str) -> bool:
    """Whether a key with this access level holds ``scope``.

    A key with no level holds every scope; an unknown level holds none.
    """
    if token_role is None:
        return True
    level = ACCESS_LEVELS.get(token_role)
    return level is not None and scope in level.scopes


def enforce_access_level(request: Request, token_role: str, key_id: int) -> None:
    """Refuse a request made with an API key whose level does not allow it.

    Raises:
        HTTPException: 403 unless the matched route is listed for the level.
            An unknown level, an unlisted route and a request that matched no
            FastAPI route (a mounted app such as ``/mcp``) are all refused.
    """
    route = request.scope.get('route')
    scope = (
        ROUTE_SCOPES.get((request.method, route.path))
        if isinstance(route, APIRoute)
        else None
    )
    if scope is not None and has_scope(token_role, scope):
        return
    logger.warning(
        'api_key_access_level_denied',
        extra={'api_key_id': key_id, 'token_role': token_role, 'scope': scope},
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"Access level '{token_role}' does not allow {scope or 'this request'}",
    )


def narrow_permissions(token_role: str, permissions: list[str]) -> list[str]:
    """Drop the automation permissions a key's access level does not grant.

    The automation service authorizes a caller from the permissions that
    ``GET /api/v1/users/me`` returns. There, ``view_automations`` is enough to
    create and run one's own automations, so a level that may not write
    automations does not get it.
    """
    hidden = set()
    if not has_scope(token_role, AUTOMATIONS_WRITE_ORG):
        hidden.add(Permission.MANAGE_AUTOMATIONS.value)
        if not has_scope(token_role, AUTOMATIONS_WRITE_OWN):
            hidden.add(Permission.VIEW_AUTOMATIONS.value)
    return [permission for permission in permissions if permission not in hidden]
