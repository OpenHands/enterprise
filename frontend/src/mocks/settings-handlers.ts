import { http, delay, HttpResponse } from "msw";
import { WebClientConfig } from "#/api/option-service/option.types";
import { DEFAULT_SETTINGS } from "#/services/settings";
import { Provider, Settings, SettingsValue, MCPConfig } from "#/types/settings";
import { requestWantsFreshSa } from "./mock-fresh-sa";

export { MOCK_FRESH_SA_COOKIE, requestWantsFreshSa } from "./mock-fresh-sa";

/** Simple recursive merge — objects merge, scalars overwrite. */
function deepMerge(
  base: Record<string, unknown>,
  patch: Record<string, unknown>,
): Record<string, unknown> {
  const result = { ...base };
  for (const [key, value] of Object.entries(patch)) {
    if (
      value != null &&
      typeof value === "object" &&
      !Array.isArray(value) &&
      typeof result[key] === "object" &&
      result[key] != null &&
      !Array.isArray(result[key])
    ) {
      result[key] = deepMerge(
        result[key] as Record<string, unknown>,
        value as Record<string, unknown>,
      );
    } else {
      result[key] = value;
    }
  }
  return result;
}

const DEFAULT_AGENT_SETTINGS = DEFAULT_SETTINGS.agent_settings ?? {};
const llmDefaults = (DEFAULT_AGENT_SETTINGS as Record<string, unknown>).llm as
  Record<string, unknown> | undefined;
const DEFAULT_MODEL =
  typeof llmDefaults?.model === "string"
    ? llmDefaults.model
    : "openhands/claude-opus-4-5-20251101";

export const createMockWebClientConfig = (
  overrides: Partial<WebClientConfig> = {},
): WebClientConfig => ({
  app_mode: "oss",
  posthog_client_key: "test-posthog-key",
  feature_flags: {
    enable_billing: false,
    hide_llm_settings: false,
    enable_jira: false,
    enable_jira_dc: false,
    enable_linear: false,
    hide_users_page: false,
    hide_billing_page: false,
    hide_integrations_page: false,
    enable_agent_canvas_banner: false,
    enable_byor_export: false,
    enable_super_admin: false,
    ...overrides.feature_flags,
  },
  providers_configured: [],
  maintenance_start_time: null,
  auth_url: null,
  recaptcha_site_key: null,
  faulty_models: [],
  error_message: null,
  updated_at: new Date().toISOString(),
  github_app_slug: null,
  gitlab_enabled: false,
  provider_default_hosts: {
    github: "github.com",
    gitlab: "gitlab.com",
    bitbucket: "bitbucket.org",
    azure_devops: "dev.azure.com",
    forgejo: "codeberg.org",
  },
  slack_enabled: false,
  email_enabled: false,
  ...overrides,
});

const MOCK_AGENT_SETTINGS_SCHEMA: NonNullable<
  Settings["agent_settings_schema"]
> = {
  model_name: "AgentSettings",
  sections: [
    // Mirrors the SDK schema; the OpenHands UI displays this field on its
    // dedicated Agent settings page by key.
    {
      key: "general",
      label: "General",
      fields: [
        {
          key: "tool_concurrency_limit",
          label: "Parallel tool calls",
          description:
            "Maximum number of tool calls to execute concurrently per agent step. 1 = sequential (default).",
          section: "general",
          section_label: "General",
          value_type: "integer",
          default: 1,
          choices: [],
          depends_on: [],
          prominence: "major",
          secret: false,
          required: false,
        },
      ],
    },
    {
      key: "llm",
      label: "LLM",
      fields: [
        {
          key: "llm.model",
          label: "Model",
          description: "Select the model to use for this conversation.",
          section: "llm",
          section_label: "LLM",
          value_type: "string",
          default: DEFAULT_MODEL,
          choices: [],
          depends_on: [],
          prominence: "critical",
          secret: false,
          required: true,
        },
        {
          key: "llm.api_key",
          label: "API Key",
          description:
            "Provide the API key used to authenticate requests for the selected model.",

          section: "llm",
          section_label: "LLM",
          value_type: "string",
          default: null,
          choices: [],
          depends_on: [],
          prominence: "critical",
          secret: true,
          required: false,
        },
        {
          key: "llm.base_url",
          description:
            "Override the model provider's default API base URL when needed.",

          label: "Base URL",
          section: "llm",
          section_label: "LLM",
          value_type: "string",
          default: null,
          choices: [],
          depends_on: [],
          prominence: "critical",
          secret: false,
          required: false,
        },
        {
          key: "llm.temperature",
          label: "Temperature",
          description: "Adjust randomness for non-deterministic model outputs.",
          section: "llm",
          section_label: "LLM",
          value_type: "number",
          default: null,
          choices: [],
          depends_on: [],
          prominence: "minor",
          secret: false,
          required: false,
        },
      ],
    },
    {
      key: "verification",
      label: "Verification",
      fields: [
        {
          key: "verification.critic_enabled",
          label: "Enable Critic",
          description:
            "Enable an additional critic pass to review the agent's work.",
          section: "verification",
          section_label: "Verification",
          value_type: "boolean",
          default: false,
          choices: [],
          depends_on: [],
          prominence: "critical",
          secret: false,
          required: false,
        },
        {
          key: "verification.critic_mode",
          label: "Critic Mode",
          description: "Choose when the critic should review and intervene.",
          section: "verification",
          section_label: "Verification",
          value_type: "string",
          default: "finish_and_message",
          choices: [
            {
              label: "finish_and_message",
              value: "finish_and_message",
            },
            { label: "all_actions", value: "all_actions" },
          ],
          depends_on: ["verification.critic_enabled"],
          prominence: "major",
          secret: false,
          required: false,
        },
        {
          key: "verification.enable_iterative_refinement",
          label: "Enable Iterative Refinement",
          description:
            "Let the critic send the agent back to refine its work when issues are found.",
          section: "verification",
          section_label: "Verification",
          value_type: "boolean",
          default: false,
          choices: [],
          depends_on: ["verification.critic_enabled"],
          prominence: "critical",
          secret: false,
          required: false,
        },
        {
          key: "verification.critic_threshold",
          label: "Critic Threshold",
          description:
            "Critic success threshold used for iterative refinement.",
          section: "verification",
          section_label: "Verification",
          value_type: "number",
          default: 0.6,
          choices: [],
          depends_on: [
            "verification.critic_enabled",
            "verification.enable_iterative_refinement",
          ],
          prominence: "minor",
          secret: false,
          required: false,
        },
        {
          key: "verification.max_refinement_iterations",
          label: "Max Refinement Iterations",
          description:
            "Maximum number of refinement attempts after critic feedback.",
          section: "verification",
          section_label: "Verification",
          value_type: "integer",
          default: 3,
          choices: [],
          depends_on: [
            "verification.critic_enabled",
            "verification.enable_iterative_refinement",
          ],
          prominence: "minor",
          secret: false,
          required: false,
        },
        {
          key: "verification.critic_server_url",
          label: "Critic Server URL",
          description: "Override the critic service URL.",
          section: "verification",
          section_label: "Verification",
          value_type: "string",
          default: null,
          choices: [],
          depends_on: ["verification.critic_enabled"],
          prominence: "minor",
          secret: false,
          required: false,
        },
        {
          key: "verification.critic_model_name",
          label: "Critic Model Name",
          description: "Override the critic model name.",
          section: "verification",
          section_label: "Verification",
          value_type: "string",
          default: null,
          choices: [],
          depends_on: ["verification.critic_enabled"],
          prominence: "minor",
          secret: false,
          required: false,
        },
      ],
    },
  ],
};

const MOCK_CONVERSATION_SETTINGS_SCHEMA: NonNullable<
  Settings["conversation_settings_schema"]
> = {
  model_name: "ConversationSettings",
  sections: [
    {
      key: "general",
      label: "General",
      fields: [
        {
          key: "max_iterations",
          label: "Max iterations",
          section: "general",
          description:
            "Maximum number of agent steps allowed before the conversation stops.",

          section_label: "General",
          value_type: "integer",
          default: 500,
          choices: [],
          depends_on: [],
          prominence: "major",
          secret: false,
          required: true,
        },
      ],
    },
    {
      key: "verification",
      label: "Verification",
      fields: [
        {
          key: "confirmation_mode",
          label: "Confirmation mode",
          description:
            "Pause for confirmation before the agent performs high-risk actions.",

          section: "verification",
          section_label: "Verification",
          value_type: "boolean",
          default: false,
          choices: [],
          depends_on: [],
          prominence: "critical",
          secret: false,
          required: true,
        },
        {
          key: "security_analyzer",
          label: "Security analyzer",
          description:
            "Choose how OpenHands should analyze actions before asking for confirmation.",

          section: "verification",
          section_label: "Verification",
          value_type: "string",
          default: "llm",
          choices: [
            { label: "llm", value: "llm" },
            { label: "none", value: "none" },
          ],
          depends_on: ["confirmation_mode"],
          prominence: "major",
          secret: false,
          required: false,
        },
      ],
    },
  ],
};

/** Seed MCP servers for mock/design review of /settings/mcp. */
const MOCK_MCP_CONFIG: MCPConfig = {
  sse_servers: [
    {
      name: "linear",
      url: "https://mcp.linear.app/sse",
      api_key: "lin_mock_api_key",
    },
  ],
  stdio_servers: [
    {
      name: "filesystem",
      command: "npx",
      args: ["-y", "@modelcontextprotocol/server-filesystem", "/workspace"],
    },
    {
      name: "github",
      command: "npx",
      args: ["-y", "@modelcontextprotocol/server-github"],
      env: { GITHUB_PERSONAL_ACCESS_TOKEN: "ghp_mock_token" },
    },
    {
      name: "brave-search",
      command: "npx",
      args: ["-y", "@modelcontextprotocol/server-brave-search"],
      env: { BRAVE_API_KEY: "BSA_mock_key" },
    },
  ],
  shttp_servers: [
    {
      name: "notion",
      url: "https://mcp.notion.com/mcp",
      api_key: "ntn_mock_api_key",
      timeout: 30,
    },
    {
      name: "sentry",
      url: "https://mcp.sentry.dev/mcp",
    },
  ],
};

export const MOCK_DEFAULT_USER_SETTINGS: Settings = {
  ...DEFAULT_SETTINGS,
  provider_tokens_set: {},
  mcp_config: MOCK_MCP_CONFIG,
  agent_settings_schema: MOCK_AGENT_SETTINGS_SCHEMA,
  agent_settings: {
    ...DEFAULT_AGENT_SETTINGS,
    verification: {
      critic_enabled: false,
      enable_iterative_refinement: false,
    },
    llm: {
      ...(llmDefaults ?? {}),
      api_key: null,
      model: DEFAULT_MODEL,
    },
    tool_concurrency_limit: 1,
    mcp_config: MOCK_MCP_CONFIG,
  },
  conversation_settings_schema: MOCK_CONVERSATION_SETTINGS_SCHEMA,
  conversation_settings: {
    ...(DEFAULT_SETTINGS.conversation_settings ?? {}),
  },
};

const createInitialMockSettings = (): Settings => {
  const settings = structuredClone(MOCK_DEFAULT_USER_SETTINGS);
  // SaaS integrations QA: seed GitHub as installed so the Configure CTA
  // can show its secondary + external-link treatment.
  if (import.meta.env.VITE_MOCK_SAAS === "true") {
    settings.provider_tokens_set = { github: "github.com" };
  }
  return settings;
};

let freshSaSeedApplied = false;

const MOCK_USER_PREFERENCES: {
  settings: Settings | null;
} = {
  // Seed so mock SaaS/OSS browsers show settings without a prior POST.
  settings: createInitialMockSettings(),
};

function applyFreshSaSettingsSeed(): Settings {
  const settings = structuredClone(MOCK_DEFAULT_USER_SETTINGS);
  settings.provider_tokens_set = {};
  settings.llm_model = "";
  settings.llm_api_key = null;
  settings.llm_api_key_set = false;
  settings.agent_settings = {
    ...(settings.agent_settings ?? {}),
    llm: {
      ...((settings.agent_settings?.llm as Record<string, unknown>) ?? {}),
      model: "",
      api_key: null,
    },
  };
  MOCK_USER_PREFERENCES.settings = settings;
  freshSaSeedApplied = true;
  return settings;
}

export const resetTestHandlersMockSettings = () => {
  MOCK_USER_PREFERENCES.settings = createInitialMockSettings();
  freshSaSeedApplied = false;
};

if (import.meta.env.VITE_MOCK_FRESH_SA === "true") {
  applyFreshSaSettingsSeed();
}

// Mock model data used by both V0 and V1 endpoints
const MOCK_MODELS = [
  "anthropic/claude-3.5",
  "anthropic/claude-sonnet-4-20250514",
  "anthropic/claude-sonnet-4-5-20250929",
  "anthropic/claude-haiku-4-5-20251001",
  "anthropic/claude-opus-4-5-20251101",
  "openai/gpt-3.5-turbo",
  "openai/gpt-4o",
  "openai/gpt-4o-mini",
  "openhands/claude-sonnet-4-20250514",
  "openhands/claude-sonnet-4-5-20250929",
  "openhands/claude-haiku-4-5-20251001",
  "openhands/claude-opus-4-5-20251101",
  "openhands/minimax-m2.7",
  "sambanova/Meta-Llama-3.1-8B-Instruct",
];

const MOCK_VERIFIED_MODELS = new Set([
  "anthropic/claude-opus-4-5-20251101",
  "anthropic/claude-sonnet-4-5-20250929",
  "openhands/claude-opus-4-5-20251101",
  "openhands/claude-sonnet-4-5-20250929",
  "openhands/minimax-m2.7",
]);

const MOCK_VERIFIED_PROVIDERS = [
  "openhands",
  "anthropic",
  "openai",
  "mistral",
  "gemini",
  "deepseek",
  "moonshot",
  "minimax",
];

type MockPersonalLlmProfile = {
  name: string;
  model: string | null;
  base_url: string | null;
  api_key_set: boolean;
};

const personalProfiles = {
  profiles: new Map<string, MockPersonalLlmProfile>([
    [
      "default",
      {
        name: "default",
        model: DEFAULT_MODEL,
        base_url: null,
        api_key_set: true,
      },
    ],
  ]),
  active: "default" as string | null,
};

const mockExperimentalFeatures = [
  {
    key: "conversation_reactions",
    label: "Conversation reactions",
    description:
      "The agent can put an emoji reaction on your messages, and you can react to its messages.",
    enabled: false,
  },
  {
    key: "ask_user",
    label: "Decision cards",
    description:
      "When a choice is yours to make, the agent can ask you one question with a few options.",
    enabled: false,
  },
  {
    key: "message_edits",
    label: "Message edits",
    description:
      "The agent can edit its earlier messages when they became wrong or got answered.",
    enabled: false,
  },
];

export const SETTINGS_HANDLERS = [
  // V0 (legacy) models endpoint – still used for default_model
  http.get("/api/options/models", async () =>
    HttpResponse.json({
      models: MOCK_MODELS,
      verified_models: [
        "claude-opus-4-5-20251101",
        "claude-sonnet-4-5-20250929",
      ],
      verified_providers: MOCK_VERIFIED_PROVIDERS,
      default_model: "openhands/claude-opus-4-5-20251101",
    }),
  ),

  http.get("/api/v1/config/providers/search", async ({ request }) => {
    const url = new URL(request.url);
    const query = url.searchParams.get("query")?.toLowerCase();
    const verifiedEq = url.searchParams.get("verified__eq");

    const seen = new Set<string>();
    let providers: { name: string; verified: boolean }[] = [];
    for (const model of MOCK_MODELS) {
      const [providerName] = model.split("/");
      if (providerName && !seen.has(providerName)) {
        seen.add(providerName);
        providers.push({
          name: providerName,
          verified: MOCK_VERIFIED_PROVIDERS.includes(providerName),
        });
      }
    }

    if (query) {
      providers = providers.filter((p) => p.name.toLowerCase().includes(query));
    }
    if (verifiedEq !== null && verifiedEq !== undefined) {
      const wantVerified = verifiedEq === "true";
      providers = providers.filter((p) => p.verified === wantVerified);
    }

    return HttpResponse.json({ items: providers, next_page_id: null });
  }),

  http.get("/api/v1/config/models/search", async ({ request }) => {
    const url = new URL(request.url);
    const query = url.searchParams.get("query")?.toLowerCase();
    const verifiedEq = url.searchParams.get("verified__eq");
    const providerEq = url.searchParams.get("provider__eq");

    let models = MOCK_MODELS.map((m) => {
      const [provider, ...rest] = m.split("/");
      const name = rest.join("/");
      return {
        provider: provider || null,
        name,
        verified: MOCK_VERIFIED_MODELS.has(m),
      };
    });

    if (providerEq) {
      models = models.filter((m) => m.provider === providerEq);
    }
    if (query) {
      models = models.filter((m) => m.name.toLowerCase().includes(query));
    }
    if (verifiedEq !== null && verifiedEq !== undefined) {
      const wantVerified = verifiedEq === "true";
      models = models.filter((m) => m.verified === wantVerified);
    }

    return HttpResponse.json({ items: models, next_page_id: null });
  }),

  http.get("/api/options/security-analyzers", async () =>
    HttpResponse.json(["llm", "none"]),
  ),

  http.get("/api/v1/web-client/config", () => {
    const mockSaas = import.meta.env.VITE_MOCK_SAAS === "true";

    const config: WebClientConfig = {
      app_mode: mockSaas ? "saas" : "oss",
      posthog_client_key: "fake-posthog-client-key",
      feature_flags: {
        enable_billing: mockSaas,
        hide_llm_settings: false,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: false,
        hide_billing_page: false,
        hide_integrations_page: false,
        enable_automations: true,
        enable_agent_canvas_banner: false,
        enable_byor_export: false,
        enable_super_admin: mockSaas,
        enable_org_mcp_servers:
          import.meta.env.VITE_MOCK_ORG_MCP_SERVERS === "true",
        enable_experimental_settings_page:
          import.meta.env.VITE_MOCK_EXPERIMENTAL_SETTINGS_PAGE === "true",
      },
      providers_configured: [],
      maintenance_start_time: null,
      auth_url: null,
      recaptcha_site_key: null,
      faulty_models: [],
      error_message: null,
      updated_at: new Date().toISOString(),
      github_app_slug: mockSaas ? "openhands" : null,
      gitlab_enabled: mockSaas,
      provider_default_hosts: {
        github: "github.com",
        gitlab: "gitlab.com",
        bitbucket: "bitbucket.org",
        azure_devops: "dev.azure.com",
        forgejo: "codeberg.org",
      },
      slack_enabled: mockSaas,
      email_enabled: mockSaas,
      user_provisioning_enabled: mockSaas,
    };

    return HttpResponse.json(config);
  }),

  http.get("/api/v1/sandbox-specs/search", () =>
    HttpResponse.json({
      items: [
        {
          id: "default-sandbox",
          name: "Default sandbox",
          command: null,
          created_at: "2026-01-01T00:00:00Z",
          initial_env: {},
          working_dir: "/workspace",
        },
      ],
      next_page_id: null,
    }),
  ),

  http.get("/api/v1/settings/conversation-schema", async () => {
    await delay();
    return HttpResponse.json(MOCK_CONVERSATION_SETTINGS_SCHEMA);
  }),

  http.get("/api/v1/settings/experimental", async () => {
    await delay();
    return HttpResponse.json(mockExperimentalFeatures);
  }),

  http.patch(
    "/api/v1/settings/experimental/:key",
    async ({ params, request }) => {
      await delay();
      const { enabled } = (await request.json()) as { enabled: boolean };
      const feature = mockExperimentalFeatures.find(
        (f) => f.key === params.key,
      );
      if (!feature) return new HttpResponse(null, { status: 404 });
      feature.enabled = enabled;
      return HttpResponse.json(feature);
    },
  ),

  http.get("/api/v1/settings", async ({ request }) => {
    await delay();
    if (
      requestWantsFreshSa(request) ||
      import.meta.env.VITE_MOCK_FRESH_SA === "true"
    ) {
      if (!freshSaSeedApplied) {
        applyFreshSaSettingsSeed();
      }
    } else {
      freshSaSeedApplied = false;
    }

    const { settings } = MOCK_USER_PREFERENCES;

    if (!settings) return HttpResponse.json(null, { status: 404 });

    return HttpResponse.json(settings);
  }),

  http.get("/api/v1/settings/agent-schema", async () => {
    await delay();
    return HttpResponse.json(MOCK_AGENT_SETTINGS_SCHEMA);
  }),

  http.post("/api/v1/settings", async ({ request }) => {
    await delay();
    const body = (await request.json()) as Record<string, unknown> | null;

    if (body) {
      const current =
        MOCK_USER_PREFERENCES.settings ||
        structuredClone(MOCK_DEFAULT_USER_SETTINGS);

      if ("agent_settings" in body || "conversation_settings" in body) {
        return HttpResponse.json(
          {
            error: "Use *_diff nested settings payloads instead of legacy keys",
            keys: ["agent_settings", "conversation_settings"].filter(
              (key) => key in body,
            ),
          },
          { status: 422 },
        );
      }

      const nextSettings: Settings = { ...current };

      const agentSettingsPatch = body.agent_settings_diff as
        Record<string, unknown> | undefined;
      if (agentSettingsPatch) {
        const merged = deepMerge(
          (current.agent_settings ?? {}) as Record<string, unknown>,
          agentSettingsPatch,
        );
        // Like the backend, a submitted MCP catalog without null entries
        // replaces the stored one, so renames and deletions drop old keys.
        const mcpConfig = agentSettingsPatch.mcp_config;
        if (
          mcpConfig &&
          typeof mcpConfig === "object" &&
          !Object.values(mcpConfig).includes(null)
        ) {
          merged.mcp_config = mcpConfig;
        }
        nextSettings.agent_settings = merged as Settings["agent_settings"];
      }

      const conversationSettingsPatch = body.conversation_settings_diff as
        Record<string, SettingsValue> | undefined;
      if (conversationSettingsPatch) {
        nextSettings.conversation_settings = {
          ...(current.conversation_settings ?? {}),
          ...conversationSettingsPatch,
        };
      }

      for (const [key, value] of Object.entries(body)) {
        if (
          key !== "agent_settings_diff" &&
          key !== "conversation_settings_diff" &&
          key !== "agent_settings_schema" &&
          key !== "conversation_settings_schema"
        ) {
          (nextSettings as Record<string, unknown>)[key] = value;
        }
      }

      MOCK_USER_PREFERENCES.settings = nextSettings;
      return HttpResponse.json(null, { status: 200 });
    }

    return HttpResponse.json(null, { status: 400 });
  }),

  http.post("/api/add-git-providers", async ({ request }) => {
    const body = await request.json();

    if (typeof body === "object" && body?.provider_tokens) {
      const rawTokens = body.provider_tokens as Record<
        string,
        { token?: string }
      >;

      const providerTokensSet: Partial<Record<Provider, string | null>> =
        Object.fromEntries(
          Object.entries(rawTokens)
            .filter(([, val]) => val?.token)
            .map(([provider]) => [provider as Provider, ""]),
        );

      MOCK_USER_PREFERENCES.settings = {
        ...(MOCK_USER_PREFERENCES.settings || MOCK_DEFAULT_USER_SETTINGS),
        provider_tokens_set: providerTokensSet,
      };

      return HttpResponse.json(true, { status: 200 });
    }

    return HttpResponse.json(null, { status: 400 });
  }),

  http.get("/api/v1/settings/profiles", () =>
    HttpResponse.json({
      profiles: Array.from(personalProfiles.profiles.values()),
      active_profile: personalProfiles.active,
    }),
  ),

  http.post("/api/v1/settings/profiles/:name", async ({ params, request }) => {
    const name = decodeURIComponent(params.name?.toString() ?? "");
    if (!name) {
      return HttpResponse.json(
        { error: "Invalid profile name" },
        { status: 400 },
      );
    }
    const body = (await request.json()) as {
      preserve_existing_api_key?: boolean;
      llm?: {
        model?: string;
        base_url?: string | null;
        api_key?: string | null;
      };
    };
    const existing = personalProfiles.profiles.get(name);
    const apiKeyProvided =
      typeof body.llm?.api_key === "string" && body.llm.api_key.length > 0;
    personalProfiles.profiles.set(name, {
      name,
      model: body.llm?.model ?? existing?.model ?? null,
      base_url:
        body.llm?.base_url !== undefined
          ? body.llm.base_url
          : (existing?.base_url ?? null),
      api_key_set: apiKeyProvided ? true : (existing?.api_key_set ?? false),
    });
    return new HttpResponse(null, { status: 204 });
  }),

  http.delete("/api/v1/settings/profiles/:name", ({ params }) => {
    const name = decodeURIComponent(params.name?.toString() ?? "");
    if (!personalProfiles.profiles.delete(name)) {
      return HttpResponse.json({ error: "Profile not found" }, { status: 404 });
    }
    if (personalProfiles.active === name) {
      personalProfiles.active = null;
    }
    return new HttpResponse(null, { status: 204 });
  }),

  http.post("/api/v1/settings/profiles/:name/activate", ({ params }) => {
    const name = decodeURIComponent(params.name?.toString() ?? "");
    if (!personalProfiles.profiles.has(name)) {
      return HttpResponse.json({ error: "Profile not found" }, { status: 404 });
    }
    personalProfiles.active = name;
    return new HttpResponse(null, { status: 204 });
  }),

  http.post(
    "/api/v1/settings/profiles/:name/rename",
    async ({ params, request }) => {
      const name = decodeURIComponent(params.name?.toString() ?? "");
      const body = (await request.json()) as { new_name?: string };
      const newName = body.new_name?.trim();
      const existing = personalProfiles.profiles.get(name);
      if (!existing || !newName) {
        return HttpResponse.json(
          { error: "Profile not found" },
          { status: 404 },
        );
      }
      personalProfiles.profiles.delete(name);
      personalProfiles.profiles.set(newName, { ...existing, name: newName });
      if (personalProfiles.active === name) {
        personalProfiles.active = newName;
      }
      return new HttpResponse(null, { status: 204 });
    },
  ),
];
