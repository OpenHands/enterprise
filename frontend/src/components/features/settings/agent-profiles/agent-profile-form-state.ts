import type {
  AgentKind,
  AgentProfile,
  AgentProfileSaveInput,
  AgentProfileScope,
} from "#/api/agent-profiles-service/agent-profiles-service.api";
import type { ACPProviderConfig } from "#/api/option-service/option.types";
import type {
  SandboxGroupingStrategy,
  SettingsFieldSchema,
  SettingsSchema,
} from "#/types/settings";
import { CUSTOM_PRESET, detectPreset } from "#/utils/acp-agent-form";
import {
  coerceFieldValue,
  normalizeFieldValue,
  type SettingsFormValues,
} from "#/utils/sdk-settings-schema";
import { formatCommand, tokenizeCommand } from "#/utils/shell-tokenize";
import {
  DEFAULT_TOOL_TOGGLES,
  buildPinnedTools,
  buildProfileTools,
  isStandardToolList,
  readToolNames,
  readToolToggles,
} from "./agent-profile-tools";
import {
  fromBehaviorFormValues,
  toBehaviorFormValues,
} from "./profile-behavior-form";

/**
 * How the profile shapes the system prompt: the OpenHands default, the
 * default plus appended instructions (``system_message_suffix``), or a
 * custom persona replacing the built-in one (``persona``).
 */
export type SystemPromptMode = "standard" | "append" | "custom";
/** SDK ``OpenHandsAgentProfile.persona`` / ``system_message_suffix`` limit. */
export const SYSTEM_PROMPT_MAX_LENGTH = 65536;

/** Backend rule (SDK ``PROFILE_NAME_PATTERN``): leading alphanumeric, 1–64 chars. */
export const AGENT_PROFILE_NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

/** Picker state for a profile's scope fields: server default, or an explicit list. */
export type ProfileScopeMode = "standard" | "custom";

/**
 * What a personal profile's "standard" MCP or secrets picker covers: the
 * member's own entries, or the organization's as well (OHE-3842).
 */
export type ProfileResourceScope = "personal" | "personal_and_organization";

/**
 * Read a stored ``mcp_server_scope`` / ``secret_scope``. Unset means the
 * member's own entries, so a profile saved before the field existed reads
 * that way too.
 */
function readProfileResourceScope(value: unknown): ProfileResourceScope {
  return value === "personal_and_organization" ? value : "personal";
}

/**
 * Read a stored profile's named scope (MCP servers or secrets) into picker
 * state. Tri-state on the wire: `null`/absent = every entry in the profile's
 * scope, an array = only those names (`[]` = none).
 */
export function readProfileScope(value: unknown): {
  mode: ProfileScopeMode;
  selected: string[];
} {
  if (!Array.isArray(value)) return { mode: "standard", selected: [] };
  return {
    mode: "custom",
    selected: value.filter((name): name is string => typeof name === "string"),
  };
}

export interface AgentProfileFormState {
  agentKind: AgentKind;
  llmProfileRef: string;
  enableSubAgents: boolean;
  enableSwitchLlmTool: boolean;
  /** The standard tool set (shaped by the two toggles above), or a hand-picked list. */
  toolsMode: ProfileScopeMode;
  /** Canonical tool names of the hand-picked list (``toolsMode === "custom"``). */
  toolsSelected: string[];
  /** ``SchemaField`` value for ``tool_concurrency_limit`` ("" when unknown). */
  toolConcurrency: string | boolean;
  systemPromptMode: SystemPromptMode;
  systemPromptText: string;
  /** ``SchemaField`` values of the profile's condenser section, by field key. */
  condenser: SettingsFormValues;
  /** ``SchemaField`` values of the profile's verification section, by field key. */
  verification: SettingsFormValues;
  mcpMode: ProfileScopeMode;
  mcpSelected: string[];
  /** What ``mcpMode === "standard"`` covers on a personal profile. */
  mcpScope: ProfileResourceScope;
  secretsMode: ProfileScopeMode;
  secretsSelected: string[];
  /** What ``secretsMode === "standard"`` covers on a personal profile. */
  secretsScope: ProfileResourceScope;
  /** Skill names this profile keeps the agent from loading (``disabled_skills``). */
  disabledSkills: string[];
  /** Shell string shown in the ACP command textarea. */
  acpCommandText: string;
  acpModel: string;
  /** ``sandbox.spec_id``; ``null`` = the deployment default image. */
  sandboxSpecId: string | null;
  /** ``sandbox_grouping_strategy``, as one of the two options offered. */
  sandboxGroupingStrategy: SandboxOption;
  /** ``sandbox_permission_level``; ``null`` = full access. */
  sandboxPermissionLevel: string | null;
}

/** A stored level of ``full_access`` means the same as none. */
export function permissionLevelFromStored(
  level: string | null | undefined,
): string | null {
  return level && level !== "full_access" ? level : null;
}

/**
 * The two sandbox options a profile offers: a new sandbox (the default), or a
 * new workspace in an existing sandbox.
 */
export type SandboxOption = Extract<
  SandboxGroupingStrategy,
  "NO_GROUPING" | "GROUP_BY_NEWEST"
>;

/**
 * The option a stored strategy means. A profile that has not chosen starts a
 * new sandbox; any strategy that shared sandboxes is the sharing option.
 */
export function sandboxOptionFromStrategy(
  strategy: SandboxGroupingStrategy | null | undefined,
): SandboxOption {
  return strategy && strategy !== "NO_GROUPING"
    ? "GROUP_BY_NEWEST"
    : "NO_GROUPING";
}

export interface AgentProfileFormDeps {
  acpProviders: ACPProviderConfig[];
  toolConcurrencyField?: SettingsFieldSchema;
  /** The agent-settings schema; its condenser / verification sections are edited per profile. */
  schema?: SettingsSchema | null;
  defaultLlmProfileRef: string;
  /**
   * The collection being edited. An org profile is shared configuration, so
   * its save body never references a member's MCP servers (OHE-3088); its
   * secrets are the organization's shared ones, with ``null`` meaning all of
   * them (OHE-3935). Defaults to ``personal``.
   */
  profileScope?: AgentProfileScope;
  /**
   * ``feature_flags.enable_org_mcp_servers`` (OHE-3091): an org profile may
   * then name the organization-managed MCP server listings it uses. Off, an
   * org save keeps sending ``mcp_server_refs: []``.
   */
  orgMcpServersEnabled?: boolean;
}

export function newAgentProfileFormState(
  deps: AgentProfileFormDeps,
): AgentProfileFormState {
  // A new personal profile starts with no MCP server and no secret selected,
  // so each one it uses is a deliberate choice (OHE-3842). An org profile
  // keeps its default of every organization-shared secret.
  const scopeMode: ProfileScopeMode =
    deps.profileScope === "org" ? "standard" : "custom";
  return {
    agentKind: "openhands",
    llmProfileRef: deps.defaultLlmProfileRef,
    enableSubAgents: DEFAULT_TOOL_TOGGLES.enableSubAgents,
    enableSwitchLlmTool: DEFAULT_TOOL_TOGGLES.enableSwitchLlmTool,
    toolsMode: "standard",
    toolsSelected: [],
    toolConcurrency: deps.toolConcurrencyField
      ? normalizeFieldValue(deps.toolConcurrencyField, undefined)
      : "",
    systemPromptMode: "standard",
    systemPromptText: "",
    condenser: toBehaviorFormValues(deps.schema, "condenser", undefined),
    verification: toBehaviorFormValues(deps.schema, "verification", undefined),
    mcpMode: scopeMode,
    mcpSelected: [],
    mcpScope: "personal",
    secretsMode: scopeMode,
    secretsSelected: [],
    secretsScope: "personal",
    disabledSkills: [],
    acpCommandText: "",
    acpModel: "",
    sandboxSpecId: null,
    sandboxGroupingStrategy: "NO_GROUPING",
    sandboxPermissionLevel: null,
  };
}

/** The wire value of a picker: ``null`` (everything in its scope) or the chosen names. */
function scopeRefs(
  mode: ProfileScopeMode,
  selected: string[],
): string[] | null {
  return mode === "custom" ? selected : null;
}

/**
 * The wire value of a picker's scope: set only when a "standard" picker also
 * takes the organization's entries. Unset is the member's own, and a list
 * names its entries outright.
 */
function scopeValue(
  mode: ProfileScopeMode,
  scope: ProfileResourceScope,
): string | null {
  return mode === "standard" && scope === "personal_and_organization"
    ? scope
    : null;
}

/** A persona replaces the default prompt; a suffix extends it. */
function systemPromptModeFor(
  persona: string,
  suffix: string,
): SystemPromptMode {
  if (persona) return "custom";
  if (suffix) return "append";
  return "standard";
}

/** Seed the editor from a stored profile (the inverse of the builder below). */
export function agentProfileFormStateFromProfile(
  profile: AgentProfile,
  deps: AgentProfileFormDeps,
): AgentProfileFormState {
  const base = newAgentProfileFormState(deps);
  const mcp = readProfileScope(profile.mcp_server_refs);
  const secrets = readProfileScope(profile.secret_refs);
  const scoped = {
    mcpMode: mcp.mode,
    mcpSelected: mcp.selected,
    mcpScope: readProfileResourceScope(profile.mcp_server_scope),
    secretsMode: secrets.mode,
    secretsSelected: secrets.selected,
    secretsScope: readProfileResourceScope(profile.secret_scope),
    sandboxSpecId: profile.sandbox?.spec_id ?? null,
    sandboxGroupingStrategy: sandboxOptionFromStrategy(
      profile.sandbox_grouping_strategy,
    ),
    sandboxPermissionLevel: permissionLevelFromStored(
      profile.sandbox_permission_level,
    ),
  };

  if (profile.agent_kind === "acp") {
    const provider = deps.acpProviders.find(
      ({ key }) => key === profile.acp_server,
    );
    // The profile splits the launch into ``acp_command`` (shell string) and
    // ``acp_args``; the textarea shows them as one command line. A preset's
    // default command stays implicit (so the preset is recognised); its
    // extra ``acp_args`` are kept by the save instead.
    const tokens = profile.acp_command
      ? [...tokenizeCommand(profile.acp_command), ...(profile.acp_args ?? [])]
      : (provider?.default_command ?? []);
    return {
      ...base,
      ...scoped,
      agentKind: "acp",
      acpCommandText: formatCommand(tokens),
      // ``null`` means "the provider's current default"; don't pin it.
      acpModel: profile.acp_model ?? "",
    };
  }

  const toggles = readToolToggles(profile.tools);
  // A list the toggles could not have produced opens in the tools picker.
  const toolsMode: ProfileScopeMode = isStandardToolList(profile.tools)
    ? "standard"
    : "custom";
  const persona = profile.persona ?? "";
  const suffix = profile.system_message_suffix ?? "";
  return {
    ...base,
    ...scoped,
    agentKind: "openhands",
    llmProfileRef: profile.llm_profile_ref,
    enableSubAgents: toggles.enableSubAgents,
    enableSwitchLlmTool: toggles.enableSwitchLlmTool,
    toolsMode,
    toolsSelected: toolsMode === "custom" ? readToolNames(profile.tools) : [],
    disabledSkills: profile.disabled_skills ?? [],
    toolConcurrency: deps.toolConcurrencyField
      ? normalizeFieldValue(
          deps.toolConcurrencyField,
          profile.tool_concurrency_limit,
        )
      : "",
    systemPromptMode: systemPromptModeFor(persona, suffix),
    systemPromptText: persona || suffix,
    condenser: toBehaviorFormValues(
      deps.schema,
      "condenser",
      profile.condenser,
    ),
    verification: toBehaviorFormValues(
      deps.schema,
      "verification",
      profile.verification,
    ),
  };
}

/** A non-default system prompt mode needs text to save. */
export function isSystemPromptMissing(state: AgentProfileFormState): boolean {
  return (
    state.agentKind === "openhands" &&
    state.systemPromptMode !== "standard" &&
    state.systemPromptText.trim().length === 0
  );
}

/** A hand-picked tool list needs at least one tool to save. */
export function isToolSelectionMissing(state: AgentProfileFormState): boolean {
  return (
    state.agentKind === "openhands" &&
    state.toolsMode === "custom" &&
    state.toolsSelected.length === 0
  );
}

export function isAgentProfileFormValid(state: AgentProfileFormState): boolean {
  if (state.agentKind === "acp") {
    return tokenizeCommand(state.acpCommandText).length > 0;
  }
  return (
    state.llmProfileRef.trim().length > 0 &&
    !isSystemPromptMissing(state) &&
    !isToolSelectionMissing(state)
  );
}

/**
 * Turn editor state into the variant-specific save body. Throws a
 * user-facing ``Error`` when the parallel-tool-calls value fails the
 * schema's coercion/min/max rules (``coerceFieldValue``). ``stored`` is the
 * profile being edited, so a pinned tool entry keeps its ``params``, the two
 * tool toggles only add or remove their own entries and a preset's extra
 * ``acp_args`` survive the save.
 */
export function buildAgentProfileSaveInput(
  state: AgentProfileFormState,
  deps: AgentProfileFormDeps,
  stored?: AgentProfile | null,
): AgentProfileSaveInput {
  const isOrg = deps.profileScope === "org";
  // An org profile names the organization-managed servers it uses, or none;
  // never "all", which would mean every launching member's own servers.
  let mcpServerRefs: string[] | null;
  if (!isOrg) {
    mcpServerRefs = scopeRefs(state.mcpMode, state.mcpSelected);
  } else if (deps.orgMcpServersEnabled) {
    mcpServerRefs = state.mcpSelected;
  } else {
    mcpServerRefs = [];
  }
  const secretRefs = scopeRefs(state.secretsMode, state.secretsSelected);
  const mcpServerScope = scopeValue(state.mcpMode, state.mcpScope);
  const secretScope = scopeValue(state.secretsMode, state.secretsScope);
  const sandbox = state.sandboxSpecId ? { spec_id: state.sandboxSpecId } : null;

  if (state.agentKind === "acp") {
    const tokens = tokenizeCommand(state.acpCommandText);
    const preset = detectPreset(state.acpCommandText, deps.acpProviders);
    return {
      agent_kind: "acp",
      acp_server: preset,
      // A preset's default command is implied by ``acp_server``; only a
      // hand-written command is stored, as one shell string.
      acp_command: preset === CUSTOM_PRESET ? formatCommand(tokens) : null,
      // A preset keeps the extra args the stored profile launched with; a
      // hand-written command carries everything itself.
      acp_args:
        preset !== CUSTOM_PRESET &&
        stored?.agent_kind === "acp" &&
        stored.acp_server === preset
          ? (stored.acp_args ?? null)
          : null,
      acp_model: state.acpModel.trim() || null,
      mcp_server_refs: mcpServerRefs,
      mcp_server_scope: mcpServerScope,
      secret_refs: secretRefs,
      secret_scope: secretScope,
      sandbox,
      sandbox_grouping_strategy: state.sandboxGroupingStrategy,
      sandbox_permission_level: state.sandboxPermissionLevel,
    };
  }

  const storedTools =
    stored?.agent_kind === "openhands" ? stored.tools : undefined;
  const input: AgentProfileSaveInput = {
    agent_kind: "openhands",
    llm_profile_ref: state.llmProfileRef,
    // "Standard set" rebuilds from the toggles unless the stored list already
    // is the standard set (then its entries, params included, are kept).
    tools:
      state.toolsMode === "custom"
        ? buildPinnedTools(state.toolsSelected, storedTools)
        : buildProfileTools(
            {
              enableSubAgents: state.enableSubAgents,
              enableSwitchLlmTool: state.enableSwitchLlmTool,
            },
            isStandardToolList(storedTools) ? storedTools : undefined,
          ),
    mcp_server_refs: mcpServerRefs,
    mcp_server_scope: mcpServerScope,
    secret_refs: secretRefs,
    secret_scope: secretScope,
    sandbox,
    sandbox_grouping_strategy: state.sandboxGroupingStrategy,
    sandbox_permission_level: state.sandboxPermissionLevel,
    // One of the two carries the text; the other is cleared so a mode
    // switch never leaves both set.
    system_message_suffix:
      state.systemPromptMode === "append" && state.systemPromptText.trim()
        ? state.systemPromptText
        : null,
    persona:
      state.systemPromptMode === "custom" && state.systemPromptText.trim()
        ? state.systemPromptText
        : null,
    disabled_skills: state.disabledSkills,
  };
  // Only sections the schema exposes are rewritten; otherwise the stored
  // objects ride along through the whole-profile merge untouched.
  if (Object.keys(state.condenser).length > 0) {
    input.condenser = fromBehaviorFormValues(
      deps.schema,
      "condenser",
      state.condenser,
    );
  }
  if (Object.keys(state.verification).length > 0) {
    input.verification = fromBehaviorFormValues(
      deps.schema,
      "verification",
      state.verification,
    );
  }
  if (deps.toolConcurrencyField) {
    const coerced = coerceFieldValue(
      deps.toolConcurrencyField,
      state.toolConcurrency,
    );
    // Non-nullable int (default 1); skip an empty input rather than send the
    // ``null`` the backend would reject.
    if (typeof coerced === "number") {
      input.tool_concurrency_limit = coerced;
    }
  }
  return input;
}
