export const ProviderOptions = {
  github: "github",
  gitlab: "gitlab",
  bitbucket: "bitbucket",
  bitbucket_data_center: "bitbucket_data_center",
  azure_devops: "azure_devops",
  forgejo: "forgejo",
  enterprise_sso: "enterprise_sso",
} as const;

export const SandboxGroupingStrategyOptions = {
  NO_GROUPING: "NO_GROUPING",
  GROUP_BY_NEWEST: "GROUP_BY_NEWEST",
  LEAST_RECENTLY_USED: "LEAST_RECENTLY_USED",
  FEWEST_CONVERSATIONS: "FEWEST_CONVERSATIONS",
  ADD_TO_ANY: "ADD_TO_ANY",
} as const;

export type SandboxGroupingStrategy =
  keyof typeof SandboxGroupingStrategyOptions;

export type Provider = keyof typeof ProviderOptions;

export type ProviderToken = {
  token: string;
  host: string | null;
};

export type MCPJsonValue =
  | boolean
  | number
  | string
  | null
  | MCPJsonValue[]
  | { [key: string]: MCPJsonValue };

export type MCPAuthCredential =
  | { strategy: "none" }
  | { strategy: "api_key"; value?: string | null; header_name?: string | null }
  | { strategy: "bearer"; value?: string | null }
  | { strategy: "basic"; username: string; password?: string | null }
  | { strategy: "header"; headers?: Record<string, string> | null }
  | {
      strategy: "oauth2";
      authentication?: Record<string, MCPJsonValue> | null;
      state?: Record<string, MCPJsonValue> | null;
    };

/**
 * Stored state every MCP server keeps through a save from Settings > MCP.
 * `enabled` is the on/off switch; absent means on. `passthrough` holds the
 * stored settings the page has no field for (description, icon, working
 * directory, timeouts set from agent-canvas or the API).
 */
type MCPServerStoredState = {
  enabled?: boolean;
  passthrough?: Record<string, MCPJsonValue>;
};

export type MCPSSEServer = MCPServerStoredState & {
  name?: string;
  url: string;
  api_key?: string;
  auth?: MCPAuthCredential;
  headers?: Record<string, string>;
};

export type MCPStdioServer = MCPServerStoredState & {
  name: string;
  command: string;
  args?: string[];
  env?: Record<string, string>;
};

export type MCPSHTTPServer = MCPServerStoredState & {
  name?: string;
  url: string;
  api_key?: string;
  auth?: MCPAuthCredential;
  headers?: Record<string, string>;
  timeout?: number;
};

export type MCPConfig = {
  sse_servers: (string | MCPSSEServer)[];
  stdio_servers: MCPStdioServer[];
  shttp_servers: (string | MCPSHTTPServer)[];
};

export type SettingsChoiceValue = boolean | number | string;

export type SettingsChoice = {
  label: string;
  value: SettingsChoiceValue;
};

export type SettingsValue =
  | boolean
  | number
  | string
  | null
  | SettingsValue[]
  | { [key: string]: SettingsValue };

export type SettingsValueType =
  "string" | "integer" | "number" | "boolean" | "array" | "object";

export type SettingProminence = "critical" | "major" | "minor";

export type SettingsFieldSchema = {
  key: string;
  label: string;
  description?: string | null;
  section: string;
  section_label: string;
  value_type: SettingsValueType;
  default?: SettingsValue;
  choices: SettingsChoice[];
  depends_on: string[];
  prominence: SettingProminence;
  secret: boolean;
  required: boolean;
};

export type SettingsSectionSchema = {
  key: string;
  label: string;
  fields: SettingsFieldSchema[];
  // SDK agent-settings is a discriminated union; non-shared sections are
  // tagged with their variant ("openhands"/"acp"). null/absent = shared.
  variant?: string | null;
};

export type SettingsSchema = {
  model_name: string;
  sections: SettingsSectionSchema[];
};

export type SkillInfo = {
  name: string;
  type: string;
  source: string;
  triggers?: string[];
  description?: string | null;
};

// A plugin advertised by a marketplace manifest. The UI operates at the plugin
// level, so a plugin's bundled skills are not expanded into this shape.
export type MarketplacePluginInfo = {
  name: string;
  description?: string | null;
  source: string; // the marketplace registration source (e.g. github:owner/repo)
  marketplace: string; // the marketplace registration name
};

// A marketplace skill whose name collides with a built-in skill. Enablement is
// keyed by name, so disabling the built-in also disables the marketplace skill.
export type SkillNameConflict = {
  name: string;
  marketplace: string; // the marketplace registration name
  source: string; // the marketplace registration source (e.g. github:owner/repo)
  conflicts_with: string; // source of the built-in skill (e.g. global)
};

export type SettingsScope = "personal" | "org";

export type MarketplaceRegistration = {
  name: string;
  source: string;
  ref?: string;
  repo_path?: string;
  auto_load?: boolean;
  // Backend-derived; present on reads, omitted from write payloads (the backend
  // sets scope per storage layer). Optional so save payloads need not include it.
  scope?: "instance" | "org" | "personal";
};

export interface SkillWithState extends SkillInfo {
  id: string;
  repository: string;
  // Registration name of the marketplace the skill comes from, if any.
  marketplaceName?: string;
  scope: "instance" | "org" | "personal";
  isEnabled: boolean;
  isAutoLoad: boolean;
}

export type SettingsOperation = "set" | "extend" | "remove" | "inherit";
export type SettingsEdit = {
  path: string[];
  op: SettingsOperation;
  value?: unknown;
};

export type Settings = {
  org_settings_revision?: string | null;
  member_settings_revision?: string | null;
  org_marketplace_revision?: string | null;
  member_settings_denials?: Record<string, SettingsOperation[]> | null;
  llm_model: string;
  llm_base_url: string;
  agent: string;
  language: string;
  llm_api_key: string | null;
  llm_api_key_set: boolean;
  // Self-hosted: conversation start would refuse this user for having no
  // model. Absent (older API) or null means unknown.
  no_default_model?: boolean | null;
  search_api_key_set: boolean;
  confirmation_mode: boolean;
  security_analyzer: string | null;
  max_iterations: number | null;
  remote_runtime_resource_factor: number | null;
  provider_tokens_set: Partial<Record<Provider, string | null>>;
  enable_default_condenser: boolean;
  condenser_max_size: number | null;
  enable_sound_notifications: boolean;
  enable_proactive_conversation_starters: boolean;
  enable_solvability_analysis: boolean;
  user_consents_to_analytics: boolean | null;
  search_api_key?: string;
  is_new_user?: boolean;
  mcp_config?: MCPConfig;
  disabled_skills?: string[];
  max_budget_per_task: number | null;
  email?: string;
  email_verified?: boolean;
  git_user_name?: string;
  git_user_email?: string;
  git_full_clone?: boolean;
  v1_enabled?: boolean;
  agent_settings_schema?: SettingsSchema | null;
  agent_settings?: Record<string, SettingsValue> | null;
  conversation_settings_schema?: SettingsSchema | null;
  conversation_settings?: Record<string, SettingsValue> | null;
  enable_memory_context?: boolean;
  // null means no org/user override is set — the server falls back to its
  // deployment-configured default, then NO_GROUPING.
  sandbox_grouping_strategy?: SandboxGroupingStrategy | null;
  registered_marketplaces?: MarketplaceRegistration[];
  inherited_marketplaces?: MarketplaceRegistration[];
  updated_at?: string;
  default_sandbox_spec_id?: string | null;
  // Personal settings (SaaS): the floor an org's "Require confirmation" puts
  // on confirmation_mode / security_analyzer. The server has already applied
  // it to conversation_settings; null/absent when the org sets none.
  org_verification_requirement?: OrgVerificationRequirement | null;
  // Organization default settings (SaaS): the org's "Require confirmation".
  require_verification_confirmation?: boolean;
};

export type OrgVerificationRequirement = {
  confirmation_mode: boolean;
  security_analyzer: string | null;
};
