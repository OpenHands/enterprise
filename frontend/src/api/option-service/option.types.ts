import { Provider } from "#/types/settings";

export type DeploymentMode = "cloud" | "self_hosted";

/**
 * Structured response from ``GET /api/options/models``.
 *
 * The backend is the single source of truth — the frontend no longer carries
 * its own hardcoded verified-model lists.
 */
export interface ModelsResponse {
  /** Flat list of ``provider/model`` strings (bare names already prefixed). */
  models: string[];
  /** Model names (without provider) that OpenHands has verified to work well. */
  verified_models: string[];
  /** Provider names shown in the "Verified" section of the model selector. */
  verified_providers: string[];
  /** Recommended default model id (e.g. ``openhands/claude-opus-4-5-20251101``). */
  default_model: string;
  /** ``provider/model`` strings the backend serves but does not promote
   *  (e.g. legacy alias routes on a managed LiteLLM proxy): not dropdown
   *  options, but saved settings referencing them still count as available.
   *  Optional so older backends (no field) behave as before. */
  hidden_models?: string[];
}

/**
 * Structured response from ``GET /api/v1/release``.
 *
 * Only non-sensitive, allowlisted fields are surfaced here deliberately:
 * host/network details, usernames, org ids, and credentials are never
 * part of this payload and must not be added to it. Unlike ``/server_info``
 * (an unauthenticated operational diagnostics endpoint), this endpoint
 * requires an authenticated session.
 */
export interface ReleaseInfo {
  /** This application server package's own release (e.g. ``1.94.1``). */
  app_version: string;
  /** Agent SDK (``openhands-sdk``) version bundled with the server. */
  sdk_version: string;
  /** Installed customer-facing release (e.g. the Enterprise release notes
   *  number), supplied explicitly by installation packaging — never derived
   *  from ``app_version`` or a Helm chart's own ``version``/``appVersion``,
   *  which can legitimately differ from the customer-facing release.
   *  Optional/``null`` on older servers or packaging that doesn't set it. */
  enterprise_release?: string | null;
}

export interface WebClientFeatureFlags {
  enable_billing: boolean;
  hide_llm_settings: boolean;
  enable_jira: boolean;
  enable_jira_dc: boolean;
  enable_linear: boolean;
  hide_users_page: boolean;
  hide_billing_page: boolean;
  hide_integrations_page: boolean;
  /** Hide personal workspaces from the org list/selector for users who
   *  belong to at least one team org (OHE "org-only" installs). */
  hide_personal_workspaces?: boolean;
  /** When false, hide the BYOK editing UI (custom model, base URL, API key)
   *  in LLM settings — users only pick from the managed model dropdown.
   *  Defaults to true (absent ⇒ allowed) so SaaS/existing installs are
   *  unaffected. Saved BYOK settings keep working at runtime either way. */
  allow_user_llm_configuration?: boolean;
  enable_acp?: boolean;
  deployment_mode?: DeploymentMode;
  enable_automations?: boolean;
  enable_sandbox_selector?: boolean;
  enable_agent_canvas_banner?: boolean;
  /** When true, LLM API key export (BYOR) is enabled for every org regardless
   *  of billing/credits. Mirrors the ENABLE_BYOR_EXPORT env var so the API keys
   *  page can distinguish "export disabled on this deployment" from "buy credits
   *  to enable" when billing is off. */
  enable_byor_export?: boolean;
  /** When true, show Super Admin entry points and allow /super-admin/*
   *  for instance Super Admins. Defaults to false until ENABLE_SUPER_ADMIN
   *  is set. */
  enable_super_admin?: boolean;
  /** Whether the integrated, locally-hosted IDP (email+password login) is
   *  available. Mirrors the ENABLE_INTEGRATED_IDP env var — when on, it
   *  takes priority over any configured real IDP rather than only filling
   *  in for a missing one. Used to show an email+password login form
   *  instead of OAuth provider buttons. */
  enable_integrated_idp?: boolean;
  /** When true, unauthenticated users are sent to the new OAuth v2 entry
   *  point (``/oauth/idp-login``, a backend redirect) instead of the legacy
   *  ``/login`` page. Mirrors the ENABLE_OAUTH_V2_LOGIN env var. */
  enable_oauth_v2_login?: boolean;
  /** Deployment-wide switch for the bundled/external LiteLLM gateway.
   *  Defaults to true for backward compatibility with existing installs.
   *  When false, hide every feature that depends on LiteLLM (Budgets,
   *  managed/OpenHands models, managed LLM key create/refresh) and show a
   *  "Please enable LiteLLM to use this feature" placeholder instead. */
  enable_litellm?: boolean;
  /** When true, Personal Settings shows the dedicated Agent Context page
   *  (``/settings/agent-context``). Off by default until bug bash. */
  enable_agent_context_page?: boolean;
  /** When true, the personal ``Agent`` page is replaced by Agent Profiles
   *  (``/settings/agents``). Off by default until bug bash. */
  enable_agent_profiles_page?: boolean;
  /** When true, org admins can add, edit and delete the organization's
   *  shared Agent Profiles on the Agent Profiles page. Off by default. */
  enable_org_agent_profiles?: boolean;
  /** When true, Settings > MCP shows the organization's MCP server listings
   *  and both Agent Profile editors list them. Mirrors the
   *  ENABLE_ORG_MCP_SERVERS env var; off by default (OHE-3091). */
  enable_org_mcp_servers?: boolean;
  /** The Super Admin Instance switch for proxy secret delivery (OHE-4274),
   *  resolved from the ENABLE_SECRET_PROXY database flag only; off by
   *  default. On its own it offers nothing: an organization must also be on
   *  the flag's allowlist and the operator must run the secret proxy. The
   *  secrets form asks GET /api/v1/secrets/proxy-delivery per organization. */
  enable_secret_proxy?: boolean;
  /** Whether the operator configured the secret proxy transport
   *  (SECRET_PROXY_ENABLED with SECRET_PROXY_CONTROL_TOKEN). */
  secret_proxy_transport_configured?: boolean;
  /** When true, Agent Canvas shows the Factories sidebar entry and pages.
   *  Resolved from the ENABLE_FACTORIES database flag only (no env var);
   *  off by default. */
  enable_factories?: boolean;
  /** When true, Agent Canvas shows each factory's Overview page. Resolved
   *  from the ENABLE_FACTORY_DASHBOARDS database flag only (no env var); off
   *  by default. It also needs Factories on and a license that grants
   *  factory_dashboards. */
  enable_factory_dashboards?: boolean;
  /** When true, Agent Canvas shows the Apps page and the server serves the
   *  organization's approved apps. Resolved from the ENABLE_CANVAS_APPS
   *  database flag only (no env var); off by default (OHE-3773). */
  enable_canvas_apps?: boolean;
  /** When true, the org "Model Router" settings page is shown and the
   *  server applies the org's active Model Router to conversation launches.
   *  Mirrors the ENABLE_MODEL_ROUTER env var; off by default (OHE-3508). */
  enable_model_router?: boolean;
  /** When true, the Service Accounts settings page is shown and the
   *  service account API answers. Resolved from the ENABLE_SERVICE_ACCOUNTS
   *  database flag, then the env var; off by default (OHE-3795). */
  enable_service_accounts?: boolean;
  /** When true, the repository picker leaves out the user's personal GitHub
   *  repositories and shows only those of the organizations the GitHub App
   *  is installed on. Resolved from the GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS database
   *  flag, then the env var; off by default. */
  github_scope_repo_search_to_installations?: boolean;
  /** When true, Org Admins get Organization > Sandbox Access, where they
   *  choose which granted sandbox specs their org allows and its default
   *  (OHE-4441). What an org saved is enforced either way. Resolved from the
   *  ENABLE_ORG_SANDBOX_SPECS database flag only (no env var); off by
   *  default. */
  enable_org_sandbox_specs?: boolean;
  /** When true, Org Owners and Admins get the "Audit Log" settings page,
   *  Super Admins get the instance-wide one, and the server serves the audit
   *  events of both. Events are recorded either way. Resolved from the
   *  ENABLE_AUDIT_LOG database flag only (no env var); off by default
   *  (OHE-4287). */
  enable_audit_log?: boolean;
  /** When true, Org Admins get the "All Hands Mode" switch on Settings >
   *  Organization, and the server lets the members of an org that turned it
   *  on follow up on its service account automations. Resolved from the
   *  ENABLE_ALL_HANDS_MODE database flag only (no env var); off by default
   *  (OHE-4276). */
  enable_all_hands_mode?: boolean;
}

/** One entry of a model picker; built from what an ACP session reported. */
export interface ACPModelOption {
  id: string;
  label: string;
}

/**
 * A built-in ACP harness the deployment offers. Carries no model list: the
 * models an agent offers depend on the account it runs under, so the session
 * reports them (``V1AppConversation.acp_available_models``).
 */
export interface ACPProviderConfig {
  key: string;
  display_name: string;
  default_command: string[];
  api_key_env_var?: string | null;
  base_url_env_var?: string | null;
}

export interface WebClientConfig {
  app_mode: "saas" | "oss";
  posthog_client_key: string | null;
  feature_flags: WebClientFeatureFlags;
  providers_configured: Provider[];
  maintenance_start_time: string | null;
  auth_url: string | null;
  recaptcha_site_key: string | null;
  faulty_models: string[];
  error_message: string | null;
  updated_at: string;
  github_app_slug: string | null;
  gitlab_enabled?: boolean;
  provider_default_hosts?: Partial<Record<Provider, string>>;
  slack_enabled?: boolean;
  email_enabled?: boolean;
  email_change_enabled?: boolean;
  /** True when the admin provision-user route is registered on the server. */
  user_provisioning_enabled?: boolean;
  /** Mirrors REQUIRE_VERIFIED_EMAILS: unverified users are restricted only when true. */
  require_verified_emails?: boolean;
  /** Extra paths the Agent Canvas deployment is served at, such as "/code".
   *  Absent or empty ⇒ none. */
  agent_canvas_extra_mounts?: string[];
  acp_providers?: ACPProviderConfig[];
  /** Jira DC host when DC OAuth is configured; used to pre-fill + lock the
   *  configure form's host field. Null/absent in email-match mode. */
  jira_dc_oauth_host?: string | null;
  /** True when Jira DC service-account credentials are managed by OHE/KOTS. */
  jira_dc_service_account_managed?: boolean;
  /** Non-secret service-account email when managed by OHE/KOTS. */
  jira_dc_service_account_email?: string | null;
  /** Non-secret Jira DC service-account env config error, if any. */
  jira_dc_service_account_config_error?: string | null;
  /** False when the install links Jira Cloud users by email match instead of
   *  Atlassian OAuth; drives direct-save + manual-webhook UI in the configure
   *  flow. Absent ⇒ true (OAuth), so SaaS/older backends are unaffected. */
  jira_oauth_enabled?: boolean;
}
