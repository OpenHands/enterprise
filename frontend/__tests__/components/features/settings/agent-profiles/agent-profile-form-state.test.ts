import { describe, expect, it } from "vitest";
import type { OpenHandsAgentProfile } from "#/api/agent-profiles-service/agent-profiles-service.api";
import {
  AgentProfileFormDeps,
  agentProfileFormStateFromProfile,
  buildAgentProfileSaveInput,
  newAgentProfileFormState,
  secretsModeForSave,
} from "#/components/features/settings/agent-profiles/agent-profile-form-state";

const deps: AgentProfileFormDeps = {
  acpProviders: [],
  defaultLlmProfileRef: "Default",
  schema: null,
};

describe("buildAgentProfileSaveInput MCP server references", () => {
  it("sends no MCP servers for an org profile while org MCP listings are off", () => {
    const orgDeps = { ...deps, profileScope: "org" as const };
    const state = {
      ...newAgentProfileFormState(orgDeps),
      mcpMode: "custom" as const,
      mcpSelected: ["datadog-shared"],
    };

    const input = buildAgentProfileSaveInput(state, orgDeps);

    expect(input.mcp_server_refs).toEqual([]);
  });

  it("sends the chosen organization-managed servers for an org profile when on", () => {
    const orgDeps = {
      ...deps,
      profileScope: "org" as const,
      orgMcpServersEnabled: true,
    };
    const state = {
      ...newAgentProfileFormState(orgDeps),
      mcpMode: "custom" as const,
      mcpSelected: ["datadog-shared"],
    };

    const input = buildAgentProfileSaveInput(state, orgDeps);

    expect(input.mcp_server_refs).toEqual(["datadog-shared"]);
    // Nothing chosen stays an explicit "none", never "all".
    expect(
      buildAgentProfileSaveInput({ ...state, mcpSelected: [] }, orgDeps)
        .mcp_server_refs,
    ).toEqual([]);
  });

  it("keeps the personal semantics: null for all servers, the list when chosen", () => {
    const personalDeps = { ...deps, orgMcpServersEnabled: true };
    const standard = newAgentProfileFormState(personalDeps);

    expect(
      buildAgentProfileSaveInput(standard, personalDeps).mcp_server_refs,
    ).toBeNull();
    expect(
      buildAgentProfileSaveInput(
        { ...standard, mcpMode: "custom", mcpSelected: ["a", "bifrost"] },
        personalDeps,
      ).mcp_server_refs,
    ).toEqual(["a", "bifrost"]);
  });
});

describe("buildAgentProfileSaveInput secret references", () => {
  it("sends null for an org profile with no restriction, the chosen names when narrowed", () => {
    const orgDeps = { ...deps, profileScope: "org" as const };
    const unrestricted = newAgentProfileFormState(orgDeps);

    expect(
      buildAgentProfileSaveInput(unrestricted, orgDeps).secret_refs,
    ).toBeNull();
    expect(
      buildAgentProfileSaveInput(
        {
          ...unrestricted,
          secretsMode: "custom",
          secretsSelected: ["SHARED_DATADOG_KEY"],
        },
        orgDeps,
      ).secret_refs,
    ).toEqual(["SHARED_DATADOG_KEY"]);
  });
});

describe("secretsModeForSave (OHE-3842)", () => {
  it("is omitted (null) for an org-scoped save regardless of form state", () => {
    const state = newAgentProfileFormState(deps);
    expect(secretsModeForSave(state, true)).toBeNull();
    expect(
      secretsModeForSave({ ...state, secretsMode: "custom" }, true),
    ).toBeNull();
  });

  it("a new personal profile defaults to personal_only", () => {
    const state = newAgentProfileFormState(deps);
    expect(secretsModeForSave(state, false)).toBe("personal_only");
  });

  it("follows the personalSecretsMode sub-choice while standard", () => {
    const state = {
      ...newAgentProfileFormState(deps),
      personalSecretsMode: "personal_and_organization" as const,
    };
    expect(secretsModeForSave(state, false)).toBe("personal_and_organization");
  });

  it("sends custom once a name list is chosen, ignoring the sub-choice", () => {
    const state = {
      ...newAgentProfileFormState(deps),
      secretsMode: "custom" as const,
      personalSecretsMode: "personal_and_organization" as const,
    };
    expect(secretsModeForSave(state, false)).toBe("custom");
  });
});

describe("agentProfileFormStateFromProfile secrets mode (OHE-3842)", () => {
  const profile: OpenHandsAgentProfile = {
    schema_version: 1,
    id: "p1",
    name: "mine",
    revision: 0,
    agent_kind: "openhands",
    llm_profile_ref: "Default",
  };

  it("seeds personal_only by default when the server sends no stored mode", () => {
    const state = agentProfileFormStateFromProfile(profile, deps, null);
    expect(state.personalSecretsMode).toBe("personal_only");
  });

  it("seeds personal_and_organization from the server's effective mode", () => {
    const state = agentProfileFormStateFromProfile(
      profile,
      deps,
      "personal_and_organization",
    );
    expect(state.personalSecretsMode).toBe("personal_and_organization");
  });

  it("falls back to personal_only for a custom (name-list) stored mode", () => {
    const state = agentProfileFormStateFromProfile(
      { ...profile, secret_refs: ["DATADOG_API_KEY"] },
      deps,
      "custom",
    );
    expect(state.personalSecretsMode).toBe("personal_only");
    expect(state.secretsMode).toBe("custom");
  });
});
