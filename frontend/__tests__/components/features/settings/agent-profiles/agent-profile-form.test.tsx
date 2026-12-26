import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ACPProviderConfig } from "#/api/option-service/option.types";
import { AgentProfileForm } from "#/components/features/settings/agent-profiles/agent-profile-form";
import {
  AgentProfileFormDeps,
  AgentProfileFormState,
  newAgentProfileFormState,
} from "#/components/features/settings/agent-profiles/agent-profile-form-state";
import type { ProfileScopeItem } from "#/components/features/settings/agent-profiles/profile-scope-list";
import type { AcpCredentialForm } from "#/hooks/use-acp-credential-form";
import translations from "#/i18n/translation.json";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, options?: Record<string, unknown>) =>
      options?.names ? `${key}:${options.names}` : key,
  }),
}));

const deps: AgentProfileFormDeps = {
  acpProviders: [],
  defaultLlmProfileRef: "Default",
  schema: null,
};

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

const ORG_MCP_ITEMS: ProfileScopeItem[] = [
  {
    name: "datadog-shared",
    description: "https://dd.example/mcp",
    scope: "organization",
  },
];

const ORG_SECRET_ITEMS: ProfileScopeItem[] = [
  {
    name: "SHARED_DATADOG_KEY",
    description: "Datadog API key",
    scope: "organization",
  },
];

const ACP_PROVIDERS: ACPProviderConfig[] = [
  {
    key: "alpha",
    display_name: "Alpha",
    default_command: ["npx", "-y", "alpha-acp"],
    api_key_env_var: "ALPHA_API_KEY",
  },
  {
    key: "beta",
    display_name: "Beta",
    default_command: ["npx", "-y", "beta-acp"],
    api_key_env_var: "BETA_API_KEY",
  },
];

function renderForm({
  state,
  scope,
  mcpServers,
  secrets = [],
  orgMcpServersEnabled,
  acpProviders = [],
  onChange = vi.fn(),
}: {
  state: AgentProfileFormState;
  scope: "personal" | "org";
  mcpServers: ProfileScopeItem[];
  secrets?: ProfileScopeItem[];
  orgMcpServersEnabled?: boolean;
  acpProviders?: ACPProviderConfig[];
  onChange?: (patch: Partial<AgentProfileFormState>) => void;
}) {
  render(
    <AgentProfileForm
      state={state}
      onChange={onChange}
      isDisabled={false}
      isAcpEnabled={acpProviders.length > 0}
      acpProviders={acpProviders}
      llmProfiles={[]}
      schema={null}
      tools={[]}
      mcpServers={mcpServers}
      secrets={secrets}
      skills={[]}
      credentialForm={credentialForm}
      profileScope={scope}
      orgMcpServersEnabled={orgMcpServersEnabled}
    />,
  );
  return onChange;
}

async function openDropdown(testId: string) {
  const user = userEvent.setup();
  await user.click(screen.getByTestId(testId));
  return user;
}

describe("AgentProfileForm MCP servers", () => {
  it("still leaves the MCP section out of an org profile while the flag is off", () => {
    renderForm({
      state: newAgentProfileFormState({ ...deps, profileScope: "org" }),
      scope: "org",
      mcpServers: ORG_MCP_ITEMS,
    });

    expect(
      screen.queryByTestId("agent-profile-mcp-list"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("agent-profile-mcp-mode"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("agent-profile-mcp-hint"),
    ).not.toBeInTheDocument();
  });

  it("lets an org profile toggle the organization-managed servers, with no 'all' mode", () => {
    const onChange = renderForm({
      state: {
        ...newAgentProfileFormState({ ...deps, profileScope: "org" }),
        mcpMode: "custom",
        mcpSelected: [],
      },
      scope: "org",
      mcpServers: ORG_MCP_ITEMS,
      orgMcpServersEnabled: true,
    });

    expect(
      screen.queryByTestId("agent-profile-mcp-mode"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("agent-profile-mcp-hint")).toHaveTextContent(
      "SETTINGS$AGENT_PROFILE_ORG_MCP_HINT",
    );
    const toggle = screen.getByTestId("agent-profile-mcp-datadog-shared");
    expect(toggle).not.toBeChecked();
    expect(toggle).not.toBeDisabled();

    fireEvent.click(toggle);

    expect(onChange).toHaveBeenCalledWith({ mcpSelected: ["datadog-shared"] });
  });

  it("tells an org admin when there is nothing to pick yet", () => {
    renderForm({
      state: {
        ...newAgentProfileFormState({ ...deps, profileScope: "org" }),
        mcpMode: "custom",
      },
      scope: "org",
      mcpServers: [],
      orgMcpServersEnabled: true,
    });

    expect(screen.getByTestId("agent-profile-mcp-none")).toHaveTextContent(
      "SETTINGS$AGENT_PROFILE_ORG_MCP_NONE",
    );
  });

  it("explains to an org admin why user-managed servers are not offered", () => {
    const hint = translations.SETTINGS$AGENT_PROFILE_ORG_MCP_HINT.en;

    expect(hint).toContain("User-managed servers");
    expect(hint).toContain("an organization profile cannot use them");
  });

  it("names the credential source that makes a server selectable, in every language", () => {
    const copy = translations as Record<string, Record<string, string>>;
    const emptyState = copy.SETTINGS$AGENT_PROFILE_ORG_MCP_NONE;
    const sharedCredential = copy.SETTINGS$MCP_ORG_MANAGED_BY_ORG;

    for (const [language, text] of Object.entries(emptyState)) {
      expect(text).toContain(sharedCredential[language]);
    }
  });

  it("flags an org profile's reference to a listing that no longer exists", () => {
    renderForm({
      state: {
        ...newAgentProfileFormState({ ...deps, profileScope: "org" }),
        mcpMode: "custom",
        mcpSelected: ["gone"],
      },
      scope: "org",
      mcpServers: ORG_MCP_ITEMS,
      orgMcpServersEnabled: true,
    });

    expect(screen.getByTestId("agent-profile-mcp-dangling")).toHaveTextContent(
      "SETTINGS$AGENT_PROFILE_MCP_DANGLING:gone",
    );
  });

  it("badges the organization's listings in a personal profile's picker", () => {
    renderForm({
      state: {
        ...newAgentProfileFormState(deps),
        mcpMode: "custom",
        mcpSelected: ["mine"],
      },
      scope: "personal",
      mcpServers: [{ name: "mine", description: null }, ...ORG_MCP_ITEMS],
      orgMcpServersEnabled: true,
    });

    expect(screen.getByTestId("agent-profile-mcp-mode")).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-profile-mcp-datadog-shared-org-badge"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("agent-profile-mcp-mine-org-badge"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("agent-profile-mcp-hint")).toHaveTextContent(
      "SETTINGS$AGENT_PROFILE_MCP_CHOOSE_HINT",
    );
  });

  it("offers a personal profile to choose servers, or to take its own or the organization's too", async () => {
    // Arrange
    renderForm({
      state: newAgentProfileFormState(deps),
      scope: "personal",
      mcpServers: [],
    });

    // Act
    await openDropdown("agent-profile-mcp-mode");

    // Assert
    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(3);
    expect(options[0]).toHaveAccessibleName(
      "SETTINGS$AGENT_PROFILE_MCP_CHOOSE",
    );
    expect(options[1]).toHaveAccessibleName(
      "SETTINGS$AGENT_PROFILE_MCP_PERSONAL_ONLY",
    );
    expect(options[2]).toHaveAccessibleName(
      "SETTINGS$AGENT_PROFILE_MCP_PERSONAL_AND_ORGANIZATION",
    );
  });

  it.each([
    { label: "SETTINGS$AGENT_PROFILE_MCP_PERSONAL_ONLY", scope: "personal" },
    {
      label: "SETTINGS$AGENT_PROFILE_MCP_PERSONAL_AND_ORGANIZATION",
      scope: "personal_and_organization",
    },
  ])(
    "sets the $scope scope picked from the MCP dropdown",
    async ({ label, scope }) => {
      // Arrange
      const onChange = renderForm({
        state: newAgentProfileFormState(deps),
        scope: "personal",
        mcpServers: [],
      });

      // Act
      const user = await openDropdown("agent-profile-mcp-mode");
      await user.click(await screen.findByRole("option", { name: label }));

      // Assert
      expect(onChange).toHaveBeenCalledWith({
        mcpMode: "standard",
        mcpScope: scope,
      });
    },
  );

  it("leaves every server off when a personal profile switches to choosing", async () => {
    // Arrange
    const onChange = renderForm({
      state: { ...newAgentProfileFormState(deps), mcpMode: "standard" },
      scope: "personal",
      mcpServers: [{ name: "mine", description: null }, ...ORG_MCP_ITEMS],
      orgMcpServersEnabled: true,
    });

    // Act
    const user = await openDropdown("agent-profile-mcp-mode");
    await user.click(
      await screen.findByRole("option", {
        name: "SETTINGS$AGENT_PROFILE_MCP_CHOOSE",
      }),
    );

    // Assert
    expect(onChange).toHaveBeenCalledWith({ mcpMode: "custom" });
  });

  it.each([
    {
      scope: "personal",
      orgListingOn: false,
      hint: "SETTINGS$AGENT_PROFILE_MCP_PERSONAL_ONLY_HINT",
    },
    {
      scope: "personal_and_organization",
      orgListingOn: true,
      hint: "SETTINGS$AGENT_PROFILE_MCP_ALL_HINT",
    },
  ] as const)(
    "locks a personal profile on the $scope scope to the servers in it",
    ({ scope, orgListingOn, hint }) => {
      // Arrange
      const state = {
        ...newAgentProfileFormState(deps),
        mcpMode: "standard" as const,
        mcpScope: scope,
      };

      // Act
      renderForm({
        state,
        scope: "personal",
        mcpServers: [{ name: "mine", description: null }, ...ORG_MCP_ITEMS],
        orgMcpServersEnabled: true,
      });

      // Assert
      const own = screen.getByTestId<HTMLInputElement>(
        "agent-profile-mcp-mine",
      );
      const shared = screen.getByTestId<HTMLInputElement>(
        "agent-profile-mcp-datadog-shared",
      );
      expect(own).toBeChecked();
      expect(own).toBeDisabled();
      expect(shared.checked).toBe(orgListingOn);
      expect(shared).toBeDisabled();
      expect(screen.getByTestId("agent-profile-mcp-hint")).toHaveTextContent(
        hint,
      );
    },
  );
});

describe("AgentProfileForm secrets", () => {
  it("offers an org profile the no-restriction mode, with every org-shared secret locked on", () => {
    renderForm({
      state: newAgentProfileFormState({ ...deps, profileScope: "org" }),
      scope: "org",
      mcpServers: [],
      secrets: ORG_SECRET_ITEMS,
    });

    expect(
      screen.getByTestId("agent-profile-secrets-mode"),
    ).toBeInTheDocument();
    const toggle = screen.getByTestId(
      "agent-profile-secret-SHARED_DATADOG_KEY",
    );
    expect(toggle).toBeChecked();
    expect(toggle).toBeDisabled();
    expect(
      screen.getByText("SETTINGS$AGENT_PROFILE_ORG_SECRETS_ALL_HINT"),
    ).toBeInTheDocument();
  });

  it("lets an org profile narrow to chosen org-shared secrets", () => {
    const onChange = renderForm({
      state: {
        ...newAgentProfileFormState({ ...deps, profileScope: "org" }),
        secretsMode: "custom",
        secretsSelected: [],
      },
      scope: "org",
      mcpServers: [],
      secrets: ORG_SECRET_ITEMS,
    });

    const toggle = screen.getByTestId(
      "agent-profile-secret-SHARED_DATADOG_KEY",
    );
    expect(toggle).not.toBeChecked();
    expect(toggle).not.toBeDisabled();
    expect(
      screen.getByText("SETTINGS$AGENT_PROFILE_ORG_SECRETS_HINT"),
    ).toBeInTheDocument();

    fireEvent.click(toggle);

    expect(onChange).toHaveBeenCalledWith({
      secretsSelected: ["SHARED_DATADOG_KEY"],
    });
  });

  it("marks the secrets that are delivered through the secret proxy", () => {
    // Arrange
    const secrets: ProfileScopeItem[] = [
      { name: "PROXIED_TOKEN", scope: "personal", delivery: "proxy" },
      { name: "DIRECT_TOKEN", scope: "personal", delivery: "direct" },
    ];

    // Act
    renderForm({
      state: {
        ...newAgentProfileFormState(deps),
        secretsMode: "custom",
        secretsSelected: [],
      },
      scope: "personal",
      mcpServers: [],
      secrets,
    });

    // Assert
    expect(
      screen.getByTestId("agent-profile-secret-PROXIED_TOKEN-proxy-badge"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("agent-profile-secret-DIRECT_TOKEN-proxy-badge"),
    ).not.toBeInTheDocument();
  });

  it("offers a personal profile to choose secrets, or to take its own or the organization's too", async () => {
    // Arrange
    renderForm({
      state: newAgentProfileFormState(deps),
      scope: "personal",
      mcpServers: [],
    });

    // Act
    await openDropdown("agent-profile-secrets-mode");

    // Assert
    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(3);
    expect(options[0]).toHaveAccessibleName(
      "SETTINGS$AGENT_PROFILE_SECRETS_CHOOSE",
    );
    expect(options[1]).toHaveAccessibleName(
      "SETTINGS$AGENT_PROFILE_SECRETS_PERSONAL_ONLY",
    );
    expect(options[2]).toHaveAccessibleName(
      "SETTINGS$AGENT_PROFILE_SECRETS_PERSONAL_AND_ORGANIZATION",
    );
  });

  it.each([
    {
      label: "SETTINGS$AGENT_PROFILE_SECRETS_PERSONAL_ONLY",
      scope: "personal",
    },
    {
      label: "SETTINGS$AGENT_PROFILE_SECRETS_PERSONAL_AND_ORGANIZATION",
      scope: "personal_and_organization",
    },
  ])(
    "sets the $scope scope picked from the secrets dropdown",
    async ({ label, scope }) => {
      // Arrange
      const onChange = renderForm({
        state: newAgentProfileFormState(deps),
        scope: "personal",
        mcpServers: [],
      });

      // Act
      const user = await openDropdown("agent-profile-secrets-mode");
      await user.click(await screen.findByRole("option", { name: label }));

      // Assert
      expect(onChange).toHaveBeenCalledWith({
        secretsMode: "standard",
        secretsScope: scope,
      });
    },
  );

  it.each([
    {
      scope: "personal",
      orgSecretOn: false,
      hint: "SETTINGS$AGENT_PROFILE_SECRETS_PERSONAL_ONLY_HINT",
    },
    {
      scope: "personal_and_organization",
      orgSecretOn: true,
      hint: "SETTINGS$AGENT_PROFILE_SECRETS_ALL_HINT",
    },
  ] as const)(
    "locks a personal profile on the $scope scope to the secrets in it",
    ({ scope, orgSecretOn, hint }) => {
      // Arrange
      const state = {
        ...newAgentProfileFormState(deps),
        secretsMode: "standard" as const,
        secretsScope: scope,
      };

      // Act
      renderForm({
        state,
        scope: "personal",
        mcpServers: [],
        secrets: [{ name: "MY_TOKEN", scope: "personal" }, ...ORG_SECRET_ITEMS],
      });

      // Assert
      const own = screen.getByTestId<HTMLInputElement>(
        "agent-profile-secret-MY_TOKEN",
      );
      const shared = screen.getByTestId<HTMLInputElement>(
        "agent-profile-secret-SHARED_DATADOG_KEY",
      );
      expect(own).toBeChecked();
      expect(own).toBeDisabled();
      expect(shared.checked).toBe(orgSecretOn);
      expect(shared).toBeDisabled();
      expect(screen.getByText(hint)).toBeInTheDocument();
    },
  );
});

describe("AgentProfileForm external agent credentials", () => {
  it("selects the provider's credential when a profile that picks its secrets becomes an external agent", async () => {
    // Arrange
    const onChange = renderForm({
      state: newAgentProfileFormState(deps),
      scope: "personal",
      mcpServers: [],
      acpProviders: ACP_PROVIDERS,
    });

    // Act
    const user = await openDropdown("agent-profile-type-selector");
    await user.click(
      await screen.findByRole("option", { name: "SETTINGS$AGENT_TYPE_ACP" }),
    );

    // Assert
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        agentKind: "acp",
        secretsSelected: ["ALPHA_API_KEY"],
      }),
    );
  });

  it("adds the new provider's credential when an external agent changes preset", async () => {
    // Arrange
    const onChange = renderForm({
      state: {
        ...newAgentProfileFormState(deps),
        agentKind: "acp",
        acpCommandText: "npx -y alpha-acp",
        secretsSelected: ["ALPHA_API_KEY"],
      },
      scope: "personal",
      mcpServers: [],
      acpProviders: ACP_PROVIDERS,
    });

    // Act
    const user = await openDropdown("agent-profile-preset-selector");
    await user.click(await screen.findByRole("option", { name: "Beta" }));

    // Assert
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        acpCommandText: "npx -y beta-acp",
        secretsSelected: ["ALPHA_API_KEY", "BETA_API_KEY"],
      }),
    );
  });
});
