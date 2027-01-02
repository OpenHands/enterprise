"""Every mutating route records an audit event or says why it does not (OHE-4399).

The audit log (OHE-4287) records who changed what. A POST, PUT, PATCH or DELETE
route is listed in ``AUDITED`` with the action it records, or in ``EXEMPT``
with the reason it records none. A new route fails
``test_every_mutating_route_is_audited_or_exempt`` until it is in one of them.

The lists only declare coverage. That a route really records its action is
tested where the route is tested.
"""

from server.services.audit_service import (
    API_KEY_CREATED,
    API_KEY_DELETED,
    AUDIT_LOG_RETENTION_UPDATED,
    AUTH_LOGIN_SUCCEEDED,
    AUTH_LOGOUT,
    AUTH_PASSWORD_SET,
    AUTH_PROVIDER_CREATED,
    AUTH_PROVIDER_DELETED,
    AUTH_PROVIDER_UPDATED,
    AUTH_PROVIDER_USER_LINK_UPDATED,
    CYBER_AUTHORIZATION_CONFIRMED,
    CYBER_DOMAIN_ADDED,
    CYBER_DOMAIN_CHECKED,
    CYBER_DOMAIN_REMOVED,
    CYBER_FINDING_STATUS_CHANGED,
    CYBER_RUN_STOPPED,
    FEATURE_FLAG_CREATED,
    FEATURE_FLAG_DELETED,
    FEATURE_FLAG_RULE_ADDED,
    FEATURE_FLAG_RULE_REMOVED,
    FEATURE_FLAG_UPDATED,
    INSTANCE_SETTINGS_UPDATED,
    INTEGRATION_WEBHOOK_INSTALLED,
    INTEGRATION_WEBHOOK_REMOVED,
    INTEGRATION_WEBHOOK_UPDATED,
    INTEGRATION_WORKSPACE_LINKED,
    INTEGRATION_WORKSPACE_UNLINKED,
    INTEGRATION_WORKSPACE_UPDATED,
    LICENSE_SAVED,
    LLM_KEY_ROTATED,
    MODEL_CREATED,
    MODEL_DELETED,
    MODEL_UPDATED,
    ORG_BUDGET_OVERRIDE_REMOVED,
    ORG_BUDGET_OVERRIDE_SET,
    ORG_BUDGET_UPDATED,
    ORG_CREATED,
    ORG_DELETED,
    ORG_GIT_CLAIM_ADDED,
    ORG_GIT_CLAIM_REMOVED,
    ORG_INVITATION_ACCEPTED,
    ORG_INVITATION_REVOKED,
    ORG_MEMBER_ADDED,
    ORG_MEMBER_INVITED,
    ORG_MEMBER_JOINED,
    ORG_MEMBER_REMOVED,
    ORG_MEMBER_ROLE_CHANGED,
    ORG_SECRET_CREATED,
    ORG_SECRET_DELETED,
    ORG_SECRET_UPDATED,
    ORG_SECRET_VALUE_REPLACED,
    ORG_STATUS_CHANGED,
    ORG_UPDATED,
    PROXY_ALLOWLIST_CREATED,
    PROXY_ALLOWLIST_DELETED,
    PROXY_ALLOWLIST_UPDATED,
    SANDBOX_SPEC_ACCESS_UPDATED,
    SANDBOX_SPEC_CREATED,
    SANDBOX_SPEC_DELETED,
    SANDBOX_SPEC_UPDATED,
    SERVICE_ACCOUNT_CREATED,
    SERVICE_ACCOUNT_DELETED,
    SERVICE_ACCOUNT_DISABLED,
    SERVICE_ACCOUNT_ENABLED,
    SERVICE_ACCOUNT_GIT_CONNECTION_DELETED,
    SERVICE_ACCOUNT_GIT_CONNECTION_SET,
    SERVICE_ACCOUNT_RENAMED,
    SERVICE_ACCOUNT_SECRET_DELETED,
    SERVICE_ACCOUNT_SECRET_SET,
    SUPER_ADMIN_GRANTED,
    SUPER_ADMIN_REVOKED,
    USER_CREATED,
    USER_DELETED,
    USER_DISABLED,
    USER_ENABLED,
    USER_PROVISIONED,
    USER_SIGNUP_LINK_CREATED,
    USER_UPDATED,
)
from tests.unit.server.routes.test_service_account_guard import _scan_saas_routes

AUDITED: dict[tuple[str, str], str] = {
    ('POST', '/api/v1/cyber/domains'): CYBER_DOMAIN_ADDED,
    ('POST', '/api/v1/cyber/domains/{domain_id}/check'): CYBER_DOMAIN_CHECKED,
    ('DELETE', '/api/v1/cyber/domains/{domain_id}'): CYBER_DOMAIN_REMOVED,
    (
        'POST',
        '/api/v1/cyber/domains/{domain_id}/authorizations',
    ): CYBER_AUTHORIZATION_CONFIRMED,
    ('POST', '/api/v1/cyber/runs/{run_id}/stop'): CYBER_RUN_STOPPED,
    ('PATCH', '/api/v1/cyber/findings/{finding_id}'): CYBER_FINDING_STATUS_CHANGED,
    ('POST', '/api/organizations/{org_id}/secrets'): ORG_SECRET_CREATED,
    ('PUT', '/api/organizations/{org_id}/secrets/{secret_name}'): ORG_SECRET_UPDATED,
    (
        'PUT',
        '/api/organizations/{org_id}/secrets/{secret_name}/value',
    ): ORG_SECRET_VALUE_REPLACED,
    ('DELETE', '/api/organizations/{org_id}/secrets/{secret_name}'): ORG_SECRET_DELETED,
    ('POST', '/api/admin/proxy-allowlist'): PROXY_ALLOWLIST_CREATED,
    ('PUT', '/api/admin/proxy-allowlist/{entry_id}'): PROXY_ALLOWLIST_UPDATED,
    ('DELETE', '/api/admin/proxy-allowlist/{entry_id}'): PROXY_ALLOWLIST_DELETED,
    ('PUT', '/api/admin/audit-log-retention'): AUDIT_LOG_RETENTION_UPDATED,
    ('POST', '/api/keys'): API_KEY_CREATED,
    ('DELETE', '/api/keys/{key_id}'): API_KEY_DELETED,
    ('POST', '/api/keys/llm/byor/refresh'): LLM_KEY_ROTATED,
    ('POST', '/api/keys/llm/managed/refresh'): LLM_KEY_ROTATED,
    ('POST', '/oauth/device/verify-authenticated'): API_KEY_CREATED,
    ('POST', '/api/organizations/{org_id}/service-accounts'): SERVICE_ACCOUNT_CREATED,
    (
        'PATCH',
        '/api/organizations/{org_id}/service-accounts/{sa_id}',
    ): SERVICE_ACCOUNT_RENAMED,
    (
        'DELETE',
        '/api/organizations/{org_id}/service-accounts/{sa_id}',
    ): SERVICE_ACCOUNT_DELETED,
    (
        'POST',
        '/api/organizations/{org_id}/service-accounts/{sa_id}/disable',
    ): SERVICE_ACCOUNT_DISABLED,
    (
        'POST',
        '/api/organizations/{org_id}/service-accounts/{sa_id}/enable',
    ): SERVICE_ACCOUNT_ENABLED,
    (
        'PUT',
        '/api/organizations/{org_id}/service-accounts/{sa_id}/git-connection',
    ): SERVICE_ACCOUNT_GIT_CONNECTION_SET,
    (
        'DELETE',
        '/api/organizations/{org_id}/service-accounts/{sa_id}/git-connection',
    ): SERVICE_ACCOUNT_GIT_CONNECTION_DELETED,
    (
        'PUT',
        '/api/organizations/{org_id}/service-accounts/{sa_id}/secrets/{secret_name}',
    ): SERVICE_ACCOUNT_SECRET_SET,
    (
        'DELETE',
        '/api/organizations/{org_id}/service-accounts/{sa_id}/secrets/{secret_name}',
    ): SERVICE_ACCOUNT_SECRET_DELETED,
    ('POST', '/api/organizations'): ORG_CREATED,
    ('PATCH', '/api/organizations/{org_id}'): ORG_UPDATED,
    ('DELETE', '/api/organizations/{org_id}'): ORG_DELETED,
    ('POST', '/api/organizations/provision-user'): USER_PROVISIONED,
    ('POST', '/api/organizations/{org_id}/members/invite'): ORG_MEMBER_INVITED,
    (
        'DELETE',
        '/api/organizations/{org_id}/members/invite/{invitation_id}',
    ): ORG_INVITATION_REVOKED,
    ('POST', '/api/organizations/members/invite/accept'): ORG_INVITATION_ACCEPTED,
    (
        'PATCH',
        '/api/organizations/{org_id}/members/{user_id}',
    ): ORG_MEMBER_ROLE_CHANGED,
    ('DELETE', '/api/organizations/{org_id}/members/{user_id}'): ORG_MEMBER_REMOVED,
    ('POST', '/api/organizations/{org_id}/git-claims'): ORG_GIT_CLAIM_ADDED,
    (
        'DELETE',
        '/api/organizations/{org_id}/git-claims/{claim_id}',
    ): ORG_GIT_CLAIM_REMOVED,
    ('POST', '/oauth/idp/invite'): ORG_MEMBER_JOINED,
    ('PATCH', '/api/organizations/{org_id}/settings'): ORG_UPDATED,
    ('POST', '/api/organizations/app'): ORG_UPDATED,
    ('POST', '/api/organizations/llm'): ORG_UPDATED,
    ('PUT', '/api/organizations/{org_id}/sandbox-access'): ORG_UPDATED,
    ('PATCH', '/api/organizations/{org_id}/budgets'): ORG_BUDGET_UPDATED,
    (
        'PUT',
        '/api/organizations/{org_id}/budgets/overrides/{user_id}',
    ): ORG_BUDGET_OVERRIDE_SET,
    (
        'DELETE',
        '/api/organizations/{org_id}/budgets/overrides/{user_id}',
    ): ORG_BUDGET_OVERRIDE_REMOVED,
    ('POST', '/oauth/idp/login'): AUTH_LOGIN_SUCCEEDED,
    ('POST', '/saml/{provider_id}/acs'): AUTH_LOGIN_SUCCEEDED,
    ('POST', '/api/logout'): AUTH_LOGOUT,
    ('POST', '/api/idp/password'): AUTH_PASSWORD_SET,
    ('POST', '/oauth/idp/signup'): USER_CREATED,
    ('POST', '/api/idp/password-users'): USER_CREATED,
    ('POST', '/api/idp/signup-links'): USER_SIGNUP_LINK_CREATED,
    ('POST', '/api/admin/super-admins'): SUPER_ADMIN_GRANTED,
    ('DELETE', '/api/admin/super-admins/{user_id}'): SUPER_ADMIN_REVOKED,
    ('DELETE', '/api/admin/users/{user_id}'): USER_DELETED,
    ('POST', '/api/admin/users/{user_id}/disable'): USER_DISABLED,
    ('POST', '/api/admin/users/{user_id}/enable'): USER_ENABLED,
    ('PATCH', '/api/admin/directory/users/{user_id}'): USER_DISABLED,
    ('DELETE', '/api/admin/directory/users/{user_id}'): USER_DELETED,
    ('POST', '/api/admin/directory/users/{user_id}/groups'): ORG_MEMBER_ADDED,
    ('PATCH', '/api/admin/organizations/{org_id}'): ORG_STATUS_CHANGED,
    ('DELETE', '/api/admin/organizations/{org_id}'): ORG_DELETED,
    ('PATCH', '/api/admin/instance-settings'): INSTANCE_SETTINGS_UPDATED,
    ('PATCH', '/api/admin/operational-settings'): INSTANCE_SETTINGS_UPDATED,
    ('PUT', '/api/admin/resolver-label'): INSTANCE_SETTINGS_UPDATED,
    ('POST', '/api/admin/oauth-providers'): AUTH_PROVIDER_CREATED,
    ('PATCH', '/api/admin/oauth-providers/{provider_id}'): AUTH_PROVIDER_UPDATED,
    ('DELETE', '/api/admin/oauth-providers/{provider_id}'): AUTH_PROVIDER_DELETED,
    (
        'PATCH',
        '/api/admin/oauth-providers/{provider_id}/users/{link_id}',
    ): AUTH_PROVIDER_USER_LINK_UPDATED,
    ('PUT', '/api/license'): LICENSE_SAVED,
    ('POST', '/api/admin/feature-flags'): FEATURE_FLAG_CREATED,
    ('PATCH', '/api/admin/feature-flags/{key}'): FEATURE_FLAG_UPDATED,
    ('DELETE', '/api/admin/feature-flags/{key}'): FEATURE_FLAG_DELETED,
    ('POST', '/api/admin/feature-flags/{key}/rules'): FEATURE_FLAG_RULE_ADDED,
    (
        'DELETE',
        '/api/admin/feature-flags/{key}/rules/{rule_id}',
    ): FEATURE_FLAG_RULE_REMOVED,
    ('DELETE', '/api/admin/organizations/{org_id}/sandbox-access'): ORG_UPDATED,
    ('PUT', '/api/admin/quota/orgs/{org_id}/quota'): ORG_UPDATED,
    ('PUT', '/api/admin/quota/users/{user_id}/quota'): USER_UPDATED,
    ('POST', '/api/admin/quota/requests/{request_id}/approve'): USER_UPDATED,
    (
        'PUT',
        '/api/admin/gitlab-relay/organizations/{org_id}',
    ): FEATURE_FLAG_RULE_ADDED,
    (
        'DELETE',
        '/api/admin/gitlab-relay/organizations/{org_id}',
    ): FEATURE_FLAG_RULE_REMOVED,
    ('POST', '/api/admin/warm-runtimes'): SANDBOX_SPEC_CREATED,
    ('PUT', '/api/admin/warm-runtimes/{name}'): SANDBOX_SPEC_UPDATED,
    ('DELETE', '/api/admin/warm-runtimes/{name}'): SANDBOX_SPEC_DELETED,
    ('PUT', '/api/admin/warm-runtimes/{name}/access'): SANDBOX_SPEC_ACCESS_UPDATED,
    ('POST', '/api/admin/models'): MODEL_CREATED,
    ('PUT', '/api/admin/models/{provider}/{model_name:path}'): MODEL_UPDATED,
    ('DELETE', '/api/admin/models/{provider}/{model_name:path}'): MODEL_DELETED,
    ('POST', '/api/admin/verified-models'): MODEL_CREATED,
    ('PUT', '/api/admin/verified-models/{provider}/{model_name:path}'): MODEL_UPDATED,
    (
        'DELETE',
        '/api/admin/verified-models/{provider}/{model_name:path}',
    ): MODEL_DELETED,
    ('POST', '/integration/jira/workspaces'): INTEGRATION_WORKSPACE_LINKED,
    ('POST', '/integration/jira/workspaces/unlink'): INTEGRATION_WORKSPACE_UNLINKED,
    ('POST', '/integration/jira-dc/workspaces'): INTEGRATION_WORKSPACE_LINKED,
    ('POST', '/integration/jira-dc/workspaces/status'): INTEGRATION_WORKSPACE_UPDATED,
    ('POST', '/integration/jira-dc/workspaces/unlink'): INTEGRATION_WORKSPACE_UNLINKED,
    ('POST', '/integration/gitlab/reinstall-webhook'): INTEGRATION_WEBHOOK_INSTALLED,
    (
        'POST',
        '/integration/azure-devops/reinstall-webhook',
    ): INTEGRATION_WEBHOOK_INSTALLED,
    (
        'POST',
        '/integration/azure-devops/uninstall-webhook',
    ): INTEGRATION_WEBHOOK_REMOVED,
    ('POST', '/integration/bitbucket-dc/enroll-webhook'): INTEGRATION_WEBHOOK_INSTALLED,
    (
        'POST',
        '/integration/bitbucket-dc/reinstall-webhook',
    ): INTEGRATION_WEBHOOK_INSTALLED,
    (
        'POST',
        '/integration/bitbucket-dc/uninstall-webhook',
    ): INTEGRATION_WEBHOOK_REMOVED,
    ('PATCH', '/integration/bitbucket-dc/webhook-id'): INTEGRATION_WEBHOOK_UPDATED,
}

# Not recorded yet. The ticket in the reason adds the events, and that change
# moves its routes from EXEMPT to AUDITED.
_PHASE_5 = 'not recorded yet: org configuration events (OHE-4407)'

# Never recorded: outside what the audit log covers (OHE-4287, "Not in scope").
_CONVERSATION = 'conversation, sandbox and agent activity is out of scope'
_PERSONAL = 'changes only the settings, secrets or connections of the caller'
_CALLBACK = 'callback from a sandbox or an outside service; no signed-in user'
_SERVICE = 'called by the automations service or one of its runs; no signed-in user'
_SERVICE_EVENT = (
    'records the event the calling service reports; that service names the action'
)
_WORKLOG = 'worklog content, not a setting'
_APP_STORAGE = 'data a Canvas App stores, not a setting'
_CHECK = 'changes nothing: a read, check, probe or dry run sent as POST'

EXEMPT: dict[tuple[str, str], str] = {
    (
        'PUT',
        '/api/organizations/{org_id}/secrets/{secret_name}/delivery',
    ): 'not recorded yet: org secret delivery and approved hosts (OHE-4400)',
    ('POST', '/api/organizations/{org_id}/profiles/{name}'): _PHASE_5,
    ('DELETE', '/api/organizations/{org_id}/profiles/{name}'): _PHASE_5,
    ('POST', '/api/organizations/{org_id}/profiles/{name}/activate'): _PHASE_5,
    ('POST', '/api/organizations/{org_id}/profiles/{name}/rename'): _PHASE_5,
    ('PATCH', '/api/organizations/{org_id}/meta-profiles'): _PHASE_5,
    ('POST', '/api/organizations/{org_id}/meta-profiles/{name}'): _PHASE_5,
    ('DELETE', '/api/organizations/{org_id}/meta-profiles/{name}'): _PHASE_5,
    ('POST', '/api/organizations/{org_id}/meta-profiles/{name}/activate'): _PHASE_5,
    ('POST', '/api/organizations/{org_id}/meta-profiles/{name}/deactivate'): _PHASE_5,
    ('POST', '/api/organizations/{org_id}/provider-connections'): _PHASE_5,
    (
        'PATCH',
        '/api/organizations/{org_id}/provider-connections/{connection_id}',
    ): _PHASE_5,
    (
        'DELETE',
        '/api/organizations/{org_id}/provider-connections/{connection_id}',
    ): _PHASE_5,
    ('POST', '/api/organizations/{org_id}/mcp-servers'): _PHASE_5,
    ('PUT', '/api/organizations/{org_id}/mcp-servers/{name}'): _PHASE_5,
    ('DELETE', '/api/organizations/{org_id}/mcp-servers/{name}'): _PHASE_5,
    ('POST', '/api/organizations/{org_id}/canvas-extensions/install'): _PHASE_5,
    (
        'PATCH',
        '/api/organizations/{org_id}/canvas-extensions/installed/{name}',
    ): _PHASE_5,
    (
        'DELETE',
        '/api/organizations/{org_id}/canvas-extensions/installed/{name}',
    ): _PHASE_5,
    ('POST', '/api/agent-profiles/{name}'): _PHASE_5,
    ('DELETE', '/api/agent-profiles/{name}'): _PHASE_5,
    ('POST', '/api/agent-profiles/{name}/rename'): _PHASE_5,
    ('POST', '/api/agent-profiles/{profile_id}/org-default'): _PHASE_5,
    ('DELETE', '/api/agent-profiles/{profile_id}/org-default'): _PHASE_5,
    ('POST', '/api/billing/create-checkout-session'): _PHASE_5,
    ('POST', '/api/billing/create-customer-setup-session'): _PHASE_5,
    ('POST', '/api/v1/app-conversations'): _CONVERSATION,
    ('POST', '/api/v1/app-conversations/stream-start'): _CONVERSATION,
    ('PATCH', '/api/v1/app-conversations/{conversation_id}'): _CONVERSATION,
    ('DELETE', '/api/v1/app-conversations/{conversation_id}'): _CONVERSATION,
    ('POST', '/api/v1/app-conversations/{conversation_id}/mcp'): _CONVERSATION,
    ('POST', '/api/v1/app-conversations/{conversation_id}/secrets'): _CONVERSATION,
    (
        'POST',
        '/api/v1/app-conversations/{conversation_id}/send-message',
    ): _CONVERSATION,
    (
        'POST',
        '/api/v1/app-conversations/{conversation_id}/switch_acp_effort',
    ): _CONVERSATION,
    (
        'POST',
        '/api/v1/app-conversations/{conversation_id}/switch_acp_model',
    ): _CONVERSATION,
    (
        'POST',
        '/api/v1/app-conversations/{conversation_id}/switch_profile',
    ): _CONVERSATION,
    (
        'POST',
        '/api/v1/conversations/{conversation_id}/pending-messages',
    ): _CONVERSATION,
    (
        'POST',
        '/api/organizations/{org_id}/conversations/{conversation_id}/stop',
    ): _CONVERSATION,
    (
        'POST',
        '/api/all-hands/conversations/{conversation_id}/heartbeat',
    ): _CONVERSATION,
    (
        'POST',
        '/api/all-hands/conversations/{conversation_id}/messages',
    ): _CONVERSATION,
    ('POST', '/api/v1/sandboxes'): _CONVERSATION,
    ('POST', '/api/v1/sandboxes/start-with-agent-profile'): _CONVERSATION,
    ('DELETE', '/api/v1/sandboxes/{sandbox_id}'): _CONVERSATION,
    ('POST', '/api/v1/sandboxes/{sandbox_id}/pause'): _CONVERSATION,
    ('POST', '/api/v1/sandboxes/{sandbox_id}/resume'): _CONVERSATION,
    ('POST', '/api/v1/mcp/servers/{server_name}/call-tool'): _CONVERSATION,
    ('POST', '/api/v1/settings'): _PERSONAL,
    ('POST', '/api/v1/settings/profiles/{name}'): _PERSONAL,
    ('DELETE', '/api/v1/settings/profiles/{name}'): _PERSONAL,
    ('POST', '/api/v1/settings/profiles/{name}/activate'): _PERSONAL,
    ('POST', '/api/v1/settings/profiles/{name}/rename'): _PERSONAL,
    ('POST', '/api/v1/secrets'): _PERSONAL,
    ('PUT', '/api/v1/secrets/{secret_id}'): _PERSONAL,
    ('DELETE', '/api/v1/secrets/{secret_id}'): _PERSONAL,
    ('POST', '/api/v1/secrets/git-providers'): _PERSONAL,
    ('DELETE', '/api/v1/secrets/git-providers'): _PERSONAL,
    ('DELETE', '/api/v1/users/git-providers/{provider}'): _PERSONAL,
    ('POST', '/oauth/{provider_id}/link'): _PERSONAL,
    ('DELETE', '/oauth/{provider_id}'): _PERSONAL,
    ('POST', '/oauth/git-providers/{provider_id}/check'): _PERSONAL,
    ('PUT', '/api/organizations/{org_id}/mcp-servers/{name}/connection'): _PERSONAL,
    (
        'DELETE',
        '/api/organizations/{org_id}/mcp-servers/{name}/connection',
    ): _PERSONAL,
    ('POST', '/external-mcp/consent'): _PERSONAL,
    ('POST', '/integration/jira/workspaces/link'): _PERSONAL,
    ('POST', '/integration/jira-dc/workspaces/link'): _PERSONAL,
    ('POST', '/api/agent-profiles/{profile_id}/activate'): _PERSONAL,
    ('POST', '/api/agent-profiles/{profile_id}/deactivate'): _PERSONAL,
    ('POST', '/api/users/app'): _PERSONAL,
    ('POST', '/api/email'): _PERSONAL,
    ('PUT', '/api/email/resend'): _PERSONAL,
    ('POST', '/api/accept_tos'): _PERSONAL,
    ('POST', '/api/organizations/{org_id}/switch'): _PERSONAL,
    ('POST', '/api/v1/webhooks/conversations'): _CALLBACK,
    (
        'POST',
        '/api/v1/webhooks/conversations/{conversation_id}/children',
    ): _CALLBACK,
    ('POST', '/api/v1/webhooks/events/{conversation_id}'): _CALLBACK,
    ('POST', '/api/v1/webhooks/mcp-oauth-state'): _CALLBACK,
    (
        'POST',
        '/api/v1/webhooks/trajectories/{conversation_id}/{capture_id}',
    ): _CALLBACK,
    (
        'PUT',
        '/api/v1/sandboxes/{sandbox_id}/credential-bindings/CODEX_AUTH_JSON',
    ): _CALLBACK,
    ('POST', '/integration/github/events'): _CALLBACK,
    ('POST', '/integration/gitlab/events'): _CALLBACK,
    ('POST', '/integration/bitbucket/events'): _CALLBACK,
    (
        'POST',
        '/integration/bitbucket-dc/connections/{connection_id}/events',
    ): _CALLBACK,
    ('POST', '/integration/azure-devops/events'): _CALLBACK,
    ('POST', '/integration/jira/events'): _CALLBACK,
    ('POST', '/integration/jira-dc/connections/{workspace_id}/events'): _CALLBACK,
    ('POST', '/slack/on-event'): _CALLBACK,
    ('POST', '/slack/on-form-interaction'): _CALLBACK,
    ('POST', '/slack/on-options-load'): _CALLBACK,
    ('POST', '/api/service/users/{user_id}/orgs/{org_id}/api-keys'): _SERVICE,
    (
        'DELETE',
        '/api/service/users/{user_id}/orgs/{org_id}/api-keys/{key_name}',
    ): _SERVICE,
    ('POST', '/api/service/users/{user_id}/orgs/{org_id}/secret-lookups'): _SERVICE,
    ('POST', '/api/service/orgs/{org_id}/factories/{factory_id}/deleted'): _SERVICE,
    ('POST', '/api/service/worklog/entries'): _SERVICE,
    ('POST', '/api/service/worklog/{worklog}/entries'): _SERVICE,
    ('POST', '/api/service/audit-events'): _SERVICE_EVENT,
    ('POST', '/api/organizations/{org_id}/factories/{factory_id}/entries'): _WORKLOG,
    ('POST', '/api/organizations/{org_id}/factories/{factory_id}/worklogs'): _WORKLOG,
    (
        'PATCH',
        '/api/organizations/{org_id}/factories/{factory_id}/worklogs/{worklog}',
    ): _WORKLOG,
    (
        'DELETE',
        '/api/organizations/{org_id}/factories/{factory_id}/worklogs/{worklog}',
    ): _WORKLOG,
    (
        'POST',
        '/api/organizations/{org_id}/factories/{factory_id}/worklogs/{worklog}/entries',
    ): _WORKLOG,
    (
        'PUT',
        '/api/organizations/{org_id}/canvas-extensions/installed/{name}/storage/{key:path}',
    ): _APP_STORAGE,
    (
        'DELETE',
        '/api/organizations/{org_id}/canvas-extensions/installed/{name}/storage/{key:path}',
    ): _APP_STORAGE,
    ('POST', '/api/authenticate'): _CHECK,
    ('POST', '/api/keycloak/link-context'): _CHECK,
    ('POST', '/api/billing/has-payment-method'): _CHECK,
    ('POST', '/api/admin/feature-flags/{key}/evaluate'): _CHECK,
    ('POST', '/api/license/refresh'): _CHECK,
    ('POST', '/api/admin/oauth-providers/saml-metadata-preview'): _CHECK,
    ('POST', '/api/agent-profiles/{name}/materialize'): _CHECK,
    ('POST', '/api/v1/skills/marketplace-check'): _CHECK,
    ('POST', '/api/v1/skills/marketplace-skills'): _CHECK,
    ('POST', '/api/v1/mcp/test'): _CHECK,
    ('POST', '/api/v1/mcp/oauth/start'): _CHECK,
    (
        'POST',
        '/oauth/device/authorize',
    ): 'starts a device login; the API key is created by verify-authenticated',
    (
        'POST',
        '/oauth/device/token',
    ): 'polls a device login; the API key is created by verify-authenticated',
    (
        'POST',
        '/api/admin/warm-runtimes/{name}/test',
    ): 'starts a short-lived test runtime; changes no setting',
    (
        'DELETE',
        '/api/admin/warm-runtimes/{name}/test/{test_id}',
    ): 'stops a short-lived test runtime; changes no setting',
    (
        'POST',
        '/github-proxy/{subdomain}/login/oauth/access_token',
    ): 'login proxy for feature branches; forwards to GitHub and stores nothing',
    (
        'POST',
        '/github-proxy/{subdomain}/{path:path}',
    ): 'login proxy for feature branches; forwards to GitHub and stores nothing',
    (
        'POST',
        '/api/secret-proxy/api/v1/proxy/sync',
    ): 'config sync for the secret proxy, with its own token; changes nothing',
    (
        'PATCH',
        '/api/admin/setup-state',
    ): 'wizard and setup guide progress of the first Super Admin; not a setting',
    ('POST', '/api/analytics/events'): 'records a frontend analytics event',
    ('POST', '/api/quota/increase-request'): 'answers 410 Gone',
    (
        'POST',
        '/api/admin/quota/requests/{request_id}/reject',
    ): 'closes a quota increase request; changes no limit or setting',
}


def test_every_mutating_route_is_audited_or_exempt(tmp_path):
    rows = _scan_saas_routes(tmp_path)
    routes = {(row['method'], row['path']) for row in rows}
    assert len(routes) > 100  # the scan found the real app

    unclassified = routes - AUDITED.keys() - EXEMPT.keys()
    assert not unclassified, (
        'Mutating routes with no audit action and no exemption. Record an audit '
        'event in the handler and list the route in AUDITED with its action, or '
        f'list it in EXEMPT with the reason it records none: {sorted(unclassified)}'
    )

    stale = (AUDITED.keys() | EXEMPT.keys()) - routes
    assert not stale, f'entries for routes that no longer exist: {sorted(stale)}'
    both = AUDITED.keys() & EXEMPT.keys()
    assert not both, f'audited routes need no exemption: {sorted(both)}'
