import {
  type RouteConfig,
  layout,
  index,
  route,
} from "@react-router/dev/routes";

export default [
  route("login", "routes/login.tsx"),
  route("information-request", "routes/information-request.tsx"),
  route("install", "routes/super-admin-install-layout.tsx", [
    index("routes/super-admin-install-welcome.tsx"),
    route("license", "routes/super-admin-install-license.tsx"),
    route("company", "routes/super-admin-install-company.tsx"),
    route("org", "routes/super-admin-install-org.tsx"),
  ]),
  route("automations/*", "routes/automations-redirect.tsx"),
  route("canvas/*", "routes/cross-app-redirect.tsx", {
    id: "routes/canvas-cross-app-redirect",
  }),
  route("integrations-hub/*", "routes/cross-app-redirect.tsx", {
    id: "routes/integrations-hub-cross-app-redirect",
  }),
  route("external-mcp/*", "routes/cross-app-redirect.tsx", {
    id: "routes/external-mcp-cross-app-redirect",
  }),
  layout("routes/root-layout.tsx", [
    index("routes/root-landing.tsx"),
    route("accept-tos", "routes/accept-tos.tsx"),
    route("launch", "routes/launch.tsx"),
    route("settings", "routes/settings.tsx", [
      index("routes/llm-settings.tsx"),
      route("agent", "routes/agent-settings.tsx"),
      route("agents", "routes/agent-profiles-settings.tsx"),
      route("agent-context", "routes/agent-context-settings.tsx"),
      route("condenser", "routes/condenser-settings.tsx"),
      route("verification", "routes/verification-settings.tsx"),
      route("conversation-limits", "routes/conversation-limits-settings.tsx"),
      route("org-defaults", "routes/org-default-llm-settings.tsx"),
      route(
        "org-defaults/condenser",
        "routes/org-default-condenser-settings.tsx",
      ),
      route(
        "org-defaults/verification",
        "routes/org-default-verification-settings.tsx",
      ),
      route(
        "org-defaults/model-router",
        "routes/org-model-router-settings.tsx",
      ),
      route(
        "org-defaults/conversation-limits",
        "routes/org-default-conversation-limits-settings.tsx",
      ),
      route("mcp", "routes/mcp-settings.tsx"),
      route("skills", "routes/skills-settings.tsx"),
      route("user", "routes/user-settings.tsx"),
      route("integrations", "routes/git-settings.tsx"),
      route("app", "routes/app-settings.tsx"),
      route("billing", "routes/billing.tsx"),
      route("credits", "routes/credits.tsx"),
      route("secrets", "routes/secrets-settings.tsx"),
      route("api-keys", "routes/api-keys.tsx"),
      route("org-members", "routes/manage-organization-members.tsx"),
      route("audit-log", "routes/audit-log.tsx"),
      route("service-accounts", "routes/service-accounts.tsx"),
      route("sandbox-access", "routes/org-sandbox-access.tsx"),
      route("org", "routes/manage-org.tsx"),
      route("usage-monitoring", "routes/usage-monitoring.tsx"),
      route("admin-dashboard", "routes/admin-dashboard.tsx"),
      route("budgets", "routes/budgets.tsx"),
      route("quota", "routes/quota-settings.tsx"),
      route("your-budget", "routes/your-budget.tsx"),
    ]),
    route("super-admin", "routes/super-admin.tsx", [
      index("routes/super-admin-overview.tsx"),
      route("setup", "routes/super-admin-setup.tsx"),
      route("organizations", "routes/super-admin-organizations.tsx"),
      route("users", "routes/super-admin-users.tsx"),
      route("admins", "routes/super-admin-admins.tsx"),
      route("audit-log", "routes/super-admin-audit-log.tsx"),
      route("usage", "routes/super-admin-usage.tsx"),
      route("instance", "routes/super-admin-instance.tsx"),
      route("automations", "routes/super-admin-automation-policy.tsx"),
      route("auth-providers", "routes/super-admin-auth-providers.tsx"),
      route(
        "auth-providers/:providerId",
        "routes/super-admin-auth-provider-edit.tsx",
      ),
      route(
        "auth-providers/:providerId/users",
        "routes/super-admin-auth-provider-users.tsx",
      ),
      route("proxy-allowlist", "routes/super-admin-proxy-allowlist.tsx"),
      route("sandbox-specs", "routes/super-admin-sandboxes.tsx", [
        index("routes/super-admin-sandbox-specs.tsx"),
        route("quotas", "routes/super-admin-sandbox-quotas.tsx"),
      ]),
      route("sandbox-specs/new", "routes/super-admin-sandbox-spec-edit.tsx", {
        id: "super-admin-sandbox-spec-new",
      }),
      route(
        "sandbox-specs/edit/:name",
        "routes/super-admin-sandbox-spec-edit.tsx",
        { id: "super-admin-sandbox-spec-edit" },
      ),
      route(
        "sandbox-specs/permissions/:name",
        "routes/super-admin-sandbox-spec-permissions.tsx",
      ),
      route("license", "routes/super-admin-license.tsx"),
    ]),
    route("conversations/:conversationId", "routes/conversation.tsx"),
    route("oauth/device/verify", "routes/device-verify.tsx"),
  ]),
  // Shared routes that don't require authentication
  route(
    "shared/conversations/:conversationId",
    "routes/shared-conversation.tsx",
  ),
] satisfies RouteConfig;
