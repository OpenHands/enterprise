import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { AgentProfileSummary } from "#/api/agent-profiles-service/agent-profiles-service.api";
import { AgentProfileForm } from "#/components/features/settings/agent-profiles/agent-profile-form";
import { AgentProfileRow } from "#/components/features/settings/agent-profiles/agent-profile-row";
import {
  AgentProfileFormDeps,
  agentProfileFormStateFromProfile,
  buildAgentProfileSaveInput,
  newAgentProfileFormState,
  type SandboxOption,
} from "#/components/features/settings/agent-profiles/agent-profile-form-state";
import type { AcpCredentialForm } from "#/hooks/use-acp-credential-form";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, options?: Record<string, unknown>) =>
      options?.image ? `${key}:${options.image}` : key,
  }),
}));

const IMAGE = "registry.example/agent-server:data-science";

const deps: AgentProfileFormDeps = {
  acpProviders: [],
  defaultLlmProfileRef: "Default",
  schema: null,
};

describe("Agent Profile sandbox image", () => {
  it("round-trips the stored image and clears it to the deployment default", () => {
    const state = agentProfileFormStateFromProfile(
      {
        agent_kind: "openhands",
        id: "p1",
        name: "data-science",
        revision: 1,
        llm_profile_ref: "Default",
        sandbox: { spec_id: IMAGE },
      },
      deps,
    );

    expect(state.sandboxSpecId).toBe(IMAGE);
    expect(buildAgentProfileSaveInput(state, deps).sandbox).toEqual({
      spec_id: IMAGE,
    });
    expect(
      buildAgentProfileSaveInput({ ...state, sandboxSpecId: null }, deps)
        .sandbox,
    ).toBeNull();
  });

  it("starts a new profile on the deployment default", () => {
    const state = newAgentProfileFormState(deps);

    expect(state.sandboxSpecId).toBeNull();
    expect(buildAgentProfileSaveInput(state, deps).sandbox).toBeNull();
  });

  it("explains that an unset image falls back to the deployment default", () => {
    const credentialForm: AcpCredentialForm = {
      fields: [],
      values: {},
      setValue: () => {},
      secretExists: () => false,
      hasValueFor: () => false,
      conflicts: [],
      isDirty: false,
      save: async () => true,
      reset: () => {},
      isSaving: false,
    };
    render(
      <AgentProfileForm
        state={{ ...newAgentProfileFormState(deps), sandboxSpecId: IMAGE }}
        onChange={vi.fn()}
        isDisabled={false}
        isAcpEnabled={false}
        acpProviders={[]}
        llmProfiles={[]}
        schema={null}
        tools={[]}
        mcpServers={[]}
        secrets={[]}
        skills={[]}
        credentialForm={credentialForm}
        sandboxSpecIds={["registry.example/agent-server:default"]}
      />,
    );

    expect(screen.getByTestId("agent-profile-sandbox-image")).toBeVisible();
    expect(
      screen.getByTestId("agent-profile-sandbox-image-hint"),
    ).toHaveTextContent("SETTINGS$AGENT_PROFILE_SANDBOX_IMAGE_HINT");
  });

  describe("sandbox spec dropdown", () => {
    const credentialForm: AcpCredentialForm = {
      fields: [],
      values: {},
      setValue: () => {},
      secretExists: () => false,
      hasValueFor: () => false,
      conflicts: [],
      isDirty: false,
      save: async () => true,
      reset: () => {},
      isSaving: false,
    };

    function renderForm(sandboxSpecId: string | null, onChange = vi.fn()) {
      render(
        <AgentProfileForm
          state={{ ...newAgentProfileFormState(deps), sandboxSpecId }}
          onChange={onChange}
          isDisabled={false}
          isAcpEnabled={false}
          acpProviders={[]}
          llmProfiles={[]}
          schema={null}
          tools={[]}
          mcpServers={[]}
          secrets={[]}
          skills={[]}
          credentialForm={credentialForm}
          sandboxSpecIds={[IMAGE]}
        />,
      );
      return onChange;
    }

    async function openDropdown() {
      const user = userEvent.setup();
      await user.click(screen.getByTestId("agent-profile-sandbox-image"));
      return { user, options: await screen.findAllByRole("option") };
    }

    it("offers a deployment-default option that resets the spec", async () => {
      const onChange = renderForm(IMAGE);

      const { user, options } = await openDropdown();
      expect(options[0]).toHaveTextContent(
        "SETTINGS$AGENT_PROFILE_SANDBOX_IMAGE_PLACEHOLDER",
      );
      await user.click(options[0]);

      expect(onChange).toHaveBeenCalledWith({ sandboxSpecId: null });
    });

    it("keeps a spec the deployment no longer offers listed and flagged", async () => {
      renderForm("registry.example/gone:1");

      const { options } = await openDropdown();

      expect(options.map((o) => o.textContent)).toContain(
        "SETTINGS$AGENT_PROFILE_SANDBOX_IMAGE_UNAVAILABLE:registry.example/gone:1",
      );
    });
  });
});

describe("Agent Profile sandbox grouping strategy", () => {
  const credentialForm: AcpCredentialForm = {
    fields: [],
    values: {},
    setValue: () => {},
    secretExists: () => false,
    hasValueFor: () => false,
    conflicts: [],
    isDirty: false,
    save: async () => true,
    reset: () => {},
    isSaving: false,
  };

  function renderForm(sandboxGroupingStrategy: SandboxOption) {
    const onChange = vi.fn();
    render(
      <AgentProfileForm
        state={{ ...newAgentProfileFormState(deps), sandboxGroupingStrategy }}
        onChange={onChange}
        isDisabled={false}
        isAcpEnabled={false}
        acpProviders={[]}
        llmProfiles={[]}
        schema={null}
        tools={[]}
        mcpServers={[]}
        secrets={[]}
        skills={[]}
        credentialForm={credentialForm}
      />,
    );
    return onChange;
  }

  async function openDropdown() {
    const user = userEvent.setup();
    await user.click(
      screen.getByTestId("agent-profile-sandbox-grouping-strategy"),
    );
    return user;
  }

  it.each([
    { stored: undefined, option: "NO_GROUPING" },
    { stored: "FEWEST_CONVERSATIONS" as const, option: "GROUP_BY_NEWEST" },
  ])(
    "edits a profile stored with $stored as $option and saves that option",
    ({ stored, option }) => {
      // Arrange: a profile that has not chosen starts a new sandbox; one that
      // chose an earlier way of sharing sandboxes still shares them.
      const profile = {
        agent_kind: "openhands" as const,
        id: "p1",
        name: "reviewer",
        revision: 1,
        llm_profile_ref: "Default",
        sandbox_grouping_strategy: stored,
      };

      // Act
      const state = agentProfileFormStateFromProfile(profile, deps);

      // Assert
      expect(state.sandboxGroupingStrategy).toBe(option);
      expect(
        buildAgentProfileSaveInput(state, deps).sandbox_grouping_strategy,
      ).toBe(option);
    },
  );

  it("sets the option picked from the dropdown", async () => {
    // Arrange
    const onChange = renderForm("NO_GROUPING");

    // Act
    const user = await openDropdown();
    await user.click(
      await screen.findByRole("option", {
        name: "SETTINGS$SANDBOX_GROUPING_GROUP_BY_NEWEST",
      }),
    );

    // Assert
    expect(onChange).toHaveBeenCalledWith({
      sandboxGroupingStrategy: "GROUP_BY_NEWEST",
    });
  });

  it("offers the two sandbox options, each with a description", async () => {
    // Arrange
    renderForm("NO_GROUPING");

    // Act
    await openDropdown();

    // Assert
    expect(screen.getAllByRole("option")).toHaveLength(2);
    ["NO_GROUPING", "GROUP_BY_NEWEST"].forEach((key) => {
      expect(
        screen.getByRole("option", {
          name: `SETTINGS$SANDBOX_GROUPING_${key}`,
        }),
      ).toHaveAccessibleDescription(
        `SETTINGS$SANDBOX_GROUPING_${key}_DESCRIPTION`,
      );
    });
  });
});

function orgProfile(
  overrides: Partial<AgentProfileSummary> = {},
): AgentProfileSummary {
  return {
    id: "org-1",
    name: "team",
    agent_kind: "openhands",
    revision: 1,
    llm_profile_ref: "Default",
    mcp_server_refs: [],
    scope: "org",
    ...overrides,
  };
}

function renderRow(
  profile: AgentProfileSummary,
  { canManageOrg = true, isOrgDefault = false } = {},
) {
  const onToggleOrgDefault = vi.fn();
  render(
    <AgentProfileRow
      profile={profile}
      isActive={false}
      isOrgDefault={isOrgDefault}
      onActivate={vi.fn()}
      onDeactivate={vi.fn()}
      onEdit={vi.fn()}
      onDelete={vi.fn()}
      onToggleOrgDefault={onToggleOrgDefault}
      isActivating={false}
      canManageOrg={canManageOrg}
    />,
  );
  fireEvent.click(screen.getByTestId("agent-profile-menu-trigger"));
  return onToggleOrgDefault;
}

describe("Organization default agent profile", () => {
  it("lets an admin set an organization profile as the default", () => {
    const onToggle = renderRow(orgProfile());

    fireEvent.click(screen.getByTestId("profile-set-org-default"));

    expect(onToggle).toHaveBeenCalledWith(orgProfile());
  });

  it("badges the default and offers to clear it", () => {
    renderRow(orgProfile(), { isOrgDefault: true });

    expect(
      screen.getByTestId("agent-profile-org-default-badge"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("profile-clear-org-default")).toBeInTheDocument();
  });

  it.each([
    ["a member", orgProfile(), { canManageOrg: false }],
    ["a personal profile", orgProfile({ scope: "personal" }), {}],
    ["a legacy ACP org profile", orgProfile({ agent_kind: "acp" }), {}],
  ])("offers no default action for %s", (_label, profile, options) => {
    renderRow(profile, options);

    expect(
      screen.queryByTestId("profile-set-org-default"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("profile-set-active")).toBeInTheDocument();
  });
});
