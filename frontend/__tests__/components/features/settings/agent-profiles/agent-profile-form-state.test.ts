import { describe, expect, it } from "vitest";
import {
  AgentProfileFormDeps,
  agentProfileFormStateFromProfile,
  buildAgentProfileSaveInput,
  newAgentProfileFormState,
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

  it("keeps the personal semantics: null for a whole scope, the list when chosen", () => {
    const personalDeps = { ...deps, orgMcpServersEnabled: true };
    const standard = {
      ...newAgentProfileFormState(personalDeps),
      mcpMode: "standard" as const,
    };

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

describe("personal profile MCP server and secret scopes", () => {
  it("starts a new personal profile with no MCP server and no secret selected", () => {
    // Arrange
    const state = newAgentProfileFormState(deps);

    // Act
    const input = buildAgentProfileSaveInput(state, deps);

    // Assert
    expect(input.mcp_server_refs).toEqual([]);
    expect(input.secret_refs).toEqual([]);
  });

  it.each([
    { mode: "standard", scope: "personal", refs: null, sent: null },
    {
      mode: "standard",
      scope: "personal_and_organization",
      refs: null,
      sent: "personal_and_organization",
    },
    {
      mode: "custom",
      scope: "personal_and_organization",
      refs: [],
      sent: null,
    },
  ] as const)(
    "saves a $mode picker on $scope with scope $sent",
    ({ mode, scope, refs, sent }) => {
      // Arrange
      const state = {
        ...newAgentProfileFormState(deps),
        mcpMode: mode,
        mcpScope: scope,
        secretsMode: mode,
        secretsScope: scope,
      };

      // Act
      const input = buildAgentProfileSaveInput(state, deps);

      // Assert
      expect(input.mcp_server_refs).toEqual(refs);
      expect(input.mcp_server_scope).toBe(sent);
      expect(input.secret_refs).toEqual(refs);
      expect(input.secret_scope).toBe(sent);
    },
  );

  it.each([
    { stored: undefined, scope: "personal" },
    {
      stored: "personal_and_organization",
      scope: "personal_and_organization",
    },
  ])(
    "edits an unrestricted profile stored with scope $stored as $scope",
    ({ stored, scope }) => {
      // Arrange: a profile saved before the scope existed has neither field.
      const profile = {
        agent_kind: "openhands" as const,
        id: "p1",
        name: "reviewer",
        revision: 1,
        llm_profile_ref: "Default",
        mcp_server_refs: null,
        mcp_server_scope: stored,
        secret_refs: null,
        secret_scope: stored,
      };

      // Act
      const state = agentProfileFormStateFromProfile(profile, deps);

      // Assert
      expect(state.mcpMode).toBe("standard");
      expect(state.mcpScope).toBe(scope);
      expect(state.secretsMode).toBe("standard");
      expect(state.secretsScope).toBe(scope);
    },
  );
});
