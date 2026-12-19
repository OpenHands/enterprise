import { WebClientFeatureFlags } from "#/api/option-service/option.types";
import { Settings, SettingsValue } from "#/types/settings";
import { getProviderId } from "#/utils/map-provider";
import { PermissionKey } from "#/utils/org/permissions";

const extractBasicFormData = (formData: FormData) => {
  const providerDisplay = formData.get("llm-provider-input")?.toString();
  const provider = providerDisplay ? getProviderId(providerDisplay) : undefined;
  const model = formData.get("llm-model-input")?.toString();

  return {
    llmModel: provider && model ? `${provider}/${model}` : undefined,
    llmApiKey: formData.get("llm-api-key-input")?.toString(),
    agent: formData.get("agent")?.toString(),
    language: formData.get("language")?.toString(),
  };
};

export const extractSettings = (
  formData: FormData,
): Partial<Settings> & Record<string, unknown> => {
  const { llmModel, llmApiKey, agent, language } =
    extractBasicFormData(formData);

  const llm: Record<string, unknown> = {};
  if (llmModel) llm.model = llmModel;
  if (llmApiKey !== undefined) llm.api_key = llmApiKey;

  const agentSettings: Record<string, SettingsValue> = {};
  if (Object.keys(llm).length > 0)
    agentSettings.llm = llm as Record<string, SettingsValue>;
  if (agent) agentSettings.agent = agent;

  return {
    ...(Object.keys(agentSettings).length > 0
      ? { agent_settings_diff: agentSettings }
      : {}),
    ...(language ? { language } : {}),
  };
};

/**
 * Org admin pages and the `/me` permission each one needs: the permission the
 * backend enforces on the page's API. Used by the settings loader and the nav.
 */
export const ADMIN_ONLY_SETTINGS_PATHS = new Map<string, PermissionKey>([
  ["/settings/usage-monitoring", "view_org_conversations"],
  ["/settings/budgets", "edit_org_settings"],
  // The org's default conversation limits (enterprise#1876). A member sets
  // the same field for themselves on ``/settings/conversation-limits``, so
  // the org-default page is org-admin only.
  ["/settings/org-defaults/conversation-limits", "edit_org_settings"],
  ["/settings/service-accounts", "manage_service_accounts"],
  ["/settings/sandbox-access", "edit_org_settings"],
  ["/settings/audit-log", "view_audit_log"],
]);

/**
 * The Agent Context page (OHE-3456) is on when its own flag is, or when the
 * Agent Profiles page is: that page replaces the Agent page which hosted the
 * memory toggle, so it needs the toggle's new home too.
 */
export function isAgentContextPageEnabled(
  featureFlags: WebClientFeatureFlags | undefined,
): boolean {
  return !!(
    featureFlags?.enable_agent_context_page ||
    featureFlags?.enable_agent_profiles_page
  );
}

/**
 * Checks if a settings page should be hidden based on feature flags.
 * Used by both the route loader and navigation hook to keep logic in sync.
 */
export function isSettingsPageHidden(
  path: string,
  featureFlags: WebClientFeatureFlags | undefined,
): boolean {
  if (
    featureFlags?.hide_llm_settings &&
    (path === "/settings" || path.startsWith("/settings/org-defaults"))
  )
    return true;
  if (featureFlags?.hide_users_page && path === "/settings/user") return true;
  if (
    featureFlags?.hide_billing_page &&
    (path === "/settings/billing" || path === "/settings/credits")
  )
    return true;
  if (featureFlags?.hide_integrations_page && path === "/settings/integrations")
    return true;
  // OHE-3456 pages stay hidden until their flag is turned on.
  if (
    !isAgentContextPageEnabled(featureFlags) &&
    path === "/settings/agent-context"
  )
    return true;
  if (!featureFlags?.enable_agent_profiles_page && path === "/settings/agents")
    return true;
  // The org Model Router page (OHE-3508) stays hidden until its flag is on.
  if (
    !featureFlags?.enable_model_router &&
    path === "/settings/org-defaults/model-router"
  )
    return true;
  if (
    !featureFlags?.enable_service_accounts &&
    path === "/settings/service-accounts"
  )
    return true;
  if (
    !featureFlags?.enable_org_sandbox_specs &&
    path === "/settings/sandbox-access"
  )
    return true;
  if (!featureFlags?.enable_audit_log && path === "/settings/audit-log")
    return true;
  // The Conversation limits page (enterprise#1876) stays hidden until its flag
  // is on: both the personal page and the Organization Defaults one.
  if (
    !featureFlags?.enable_conversation_limits_page &&
    (path === "/settings/conversation-limits" ||
      path === "/settings/org-defaults/conversation-limits")
  )
    return true;
  return false;
}

/**
 * Budgets and the member-facing "Your budget" page are enforced through the
 * bundled/external LiteLLM gateway. Unlike ``isSettingsPageHidden`` (which
 * redirects away from a hidden page), these pages stay reachable and render
 * a "Please enable LiteLLM to use this feature" placeholder instead -- only
 * the nav entry is hidden.
 */
export function isLiteLlmOnlyNavItem(path: string): boolean {
  return path === "/settings/budgets" || path === "/settings/your-budget";
}

/**
 * Find the first available settings page that is not hidden.
 * Returns null if no page is available (shouldn't happen in practice).
 */
export function getFirstAvailablePath(
  isSaas: boolean,
  featureFlags: WebClientFeatureFlags | undefined,
): string | null {
  const saasFallbackOrder = [
    { path: "/settings/user", hidden: !!featureFlags?.hide_users_page },
    {
      path: "/settings/integrations",
      hidden: !!featureFlags?.hide_integrations_page,
    },
    { path: "/settings/app", hidden: false },
    { path: "/settings", hidden: !!featureFlags?.hide_llm_settings },
    { path: "/settings/billing", hidden: !!featureFlags?.hide_billing_page },
    { path: "/settings/secrets", hidden: false },
    { path: "/settings/api-keys", hidden: false },
    { path: "/settings/mcp", hidden: false },
  ];

  const ossFallbackOrder = [
    { path: "/settings", hidden: !!featureFlags?.hide_llm_settings },
    { path: "/settings/mcp", hidden: false },
    {
      path: "/settings/integrations",
      hidden: !!featureFlags?.hide_integrations_page,
    },
    { path: "/settings/app", hidden: false },
    { path: "/settings/secrets", hidden: false },
  ];

  const fallbackOrder = isSaas ? saasFallbackOrder : ossFallbackOrder;
  const firstAvailable = fallbackOrder.find((item) => !item.hidden);

  return firstAvailable?.path ?? null;
}
