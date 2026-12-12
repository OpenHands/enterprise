import { isValidElement, type ComponentProps, type ReactElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import OptionService from "#/api/option-service/option-service.api";
import { organizationService } from "#/api/organization-service/organization-service.api";
import SettingsService from "#/api/settings-service/settings-service.api";
import CondenserSettingsScreen from "#/routes/condenser-settings";
import { MOCK_DEFAULT_USER_SETTINGS } from "#/mocks/handlers";
import VerificationSettingsScreen, {
  clientLoader,
} from "#/routes/verification-settings";
import OrgDefaultVerificationSettingsScreen from "#/routes/org-default-verification-settings";
import { queryClient } from "#/query-client-config";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";
import { Settings } from "#/types/settings";

const mockUseConfig = vi.fn();
const mockHasPermission = vi.fn();

vi.mock("#/hooks/query/use-config", () => ({
  useConfig: () => mockUseConfig(),
}));

vi.mock("#/hooks/query/use-is-authed", () => ({
  useIsAuthed: () => ({ data: true }),
}));

vi.mock("#/hooks/organizations/use-permissions", () => ({
  usePermission: () => ({ hasPermission: mockHasPermission }),
}));

function buildSettings(overrides: Partial<Settings> = {}): Settings {
  return {
    ...MOCK_DEFAULT_USER_SETTINGS,
    ...overrides,
    agent_settings: {
      ...MOCK_DEFAULT_USER_SETTINGS.agent_settings,
      ...overrides.agent_settings,
    },
    conversation_settings: {
      ...MOCK_DEFAULT_USER_SETTINGS.conversation_settings,
      ...overrides.conversation_settings,
    },
    agent_settings_schema:
      overrides.agent_settings_schema ??
      MOCK_DEFAULT_USER_SETTINGS.agent_settings_schema,
    conversation_settings_schema:
      overrides.conversation_settings_schema ??
      MOCK_DEFAULT_USER_SETTINGS.conversation_settings_schema,
  };
}

function renderVerificationSettingsScreen(
  pageOrProps:
    ReactElement | ComponentProps<typeof VerificationSettingsScreen> = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });

  const page = isValidElement(pageOrProps) ? (
    pageOrProps
  ) : (
    <VerificationSettingsScreen {...pageOrProps} />
  );
  return render(page, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });
}

beforeEach(() => {
  vi.restoreAllMocks();
  mockUseConfig.mockReturnValue({
    data: { app_mode: "oss" },
    isLoading: false,
  });
  mockHasPermission.mockReturnValue(false);
  useSelectedOrganizationStore.setState({ organizationId: null });
});

describe("VerificationSettingsScreen", () => {
  it("saves the changed critic setting without pinning the unchanged conversation setting", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(
      buildSettings({ member_settings_revision: "displayed-revision" }),
    );
    const save = vi
      .spyOn(SettingsService, "saveSettings")
      .mockResolvedValue(true);
    renderVerificationSettingsScreen();
    const confirmation = await screen.findByTestId(
      "sdk-settings-confirmation_mode",
    );
    await userEvent.click(confirmation);
    await userEvent.click(confirmation);
    expect(screen.getByTestId("save-button")).toBeDisabled();
    await userEvent.click(
      await screen.findByTestId("sdk-settings-verification.critic_enabled"),
    );
    await userEvent.click(screen.getByTestId("save-button"));
    expect(save).toHaveBeenCalledWith({
      member_settings_revision: "displayed-revision",
      settings_edits: [
        {
          path: ["agent_settings", "verification", "critic_enabled"],
          op: "set",
          value: true,
        },
      ],
    });
  });

  it("renders critic controls alongside existing confirmation settings", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(
      buildSettings({
        agent_settings: {
          ...MOCK_DEFAULT_USER_SETTINGS.agent_settings,
          verification: {
            critic_enabled: true,
            enable_iterative_refinement: false,
          },
        },
      }),
    );

    renderVerificationSettingsScreen();

    await screen.findByTestId("verification-settings-screen");

    expect(
      screen.getByTestId("sdk-settings-verification.critic_enabled"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId(
        "sdk-settings-verification.enable_iterative_refinement",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("sdk-settings-confirmation_mode"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("sdk-settings-verification.critic_mode"),
    ).not.toBeInTheDocument();
    // Security analyzer is hidden when confirmation mode is off
    expect(
      screen.queryByTestId("sdk-settings-security_analyzer"),
    ).not.toBeInTheDocument();
  });

  it("keeps security analyzer in the existing advanced view", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(
      buildSettings({
        conversation_settings: {
          ...MOCK_DEFAULT_USER_SETTINGS.conversation_settings,
          confirmation_mode: true,
          security_analyzer: "llm",
        },
        agent_settings: {
          ...MOCK_DEFAULT_USER_SETTINGS.agent_settings,
          verification: {
            critic_enabled: true,
            enable_iterative_refinement: false,
          },
        },
      }),
    );

    renderVerificationSettingsScreen();

    await screen.findByTestId("verification-settings-screen");

    expect(
      screen.queryByTestId("sdk-settings-security_analyzer"),
    ).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId("sdk-section-advanced-toggle"));

    expect(
      await screen.findByTestId("sdk-settings-security_analyzer"),
    ).toBeInTheDocument();
    expect(
      await screen.findByTestId("sdk-settings-verification.critic_mode"),
    ).toBeInTheDocument();
  });

  it("hides the view toggle while confirmation mode and the critic are off", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(buildSettings());

    renderVerificationSettingsScreen();
    await screen.findByTestId("verification-settings-screen");

    expect(
      screen.getByTestId("sdk-settings-confirmation_mode"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("sdk-settings-verification.critic_enabled"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("sdk-section-basic-toggle"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("sdk-section-advanced-toggle"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("sdk-section-all-toggle"),
    ).not.toBeInTheDocument();
  });

  it("offers the Advanced tab once confirmation mode is switched on", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(buildSettings());
    renderVerificationSettingsScreen();
    await screen.findByTestId("verification-settings-screen");

    await userEvent.click(screen.getByTestId("sdk-settings-confirmation_mode"));

    expect(
      await screen.findByTestId("sdk-section-advanced-toggle"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("sdk-section-all-toggle"),
    ).not.toBeInTheDocument();
  });

  it("offers the All tab once the critic is enabled", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(buildSettings());
    renderVerificationSettingsScreen();
    await screen.findByTestId("verification-settings-screen");

    await userEvent.click(
      screen.getByTestId("sdk-settings-verification.critic_enabled"),
    );

    expect(
      await screen.findByTestId("sdk-section-all-toggle"),
    ).toBeInTheDocument();
  });
});

describe("organization Require confirmation", () => {
  const requiredSettings = () =>
    buildSettings({
      conversation_settings: {
        ...MOCK_DEFAULT_USER_SETTINGS.conversation_settings,
        confirmation_mode: true,
        security_analyzer: "llm",
      },
      org_verification_requirement: {
        confirmation_mode: true,
        security_analyzer: "llm",
      },
    });

  it("leaves personal confirmation editable when the org requires nothing", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(buildSettings());
    renderVerificationSettingsScreen();
    await screen.findByTestId("verification-settings-screen");

    expect(
      screen.queryByTestId("verification-required-by-organization"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("org-require-verification-confirmation"),
    ).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId("sdk-settings-confirmation_mode"));
    expect(screen.getByTestId("save-button")).not.toBeDisabled();
  });

  // Personal Verification is a fallback surface in SaaS: the route loader
  // sends anyone with an active org to Organization Defaults (covered below).
  // It renders only when that redirect fails open (config or org lookup
  // failed); the selected org is still set, so the settings query runs.
  it("keeps locked fields out of a personal save when the org-defaults redirect fails open", async () => {
    mockUseConfig.mockReturnValue({
      data: { app_mode: "saas" },
      isLoading: false,
    });
    useSelectedOrganizationStore.setState({ organizationId: "1" });
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(
      requiredSettings(),
    );
    const saveSpy = vi
      .spyOn(SettingsService, "saveSettings")
      .mockResolvedValue(true);

    renderVerificationSettingsScreen();
    await screen.findByTestId("verification-settings-screen");

    expect(
      screen.getByTestId("verification-required-by-organization"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("sdk-settings-confirmation_mode")).toBeDisabled();

    // Change something unlocked and save from the Basic view, where the
    // security analyzer would otherwise be reset to its default.
    await userEvent.click(
      screen.getByTestId("sdk-settings-verification.critic_enabled"),
    );
    await userEvent.click(screen.getByTestId("save-button"));

    await waitFor(() => expect(saveSpy).toHaveBeenCalled());
    const payload = saveSpy.mock.calls[0][0] as Record<string, unknown>;
    const conversationDiff = (payload.conversation_settings_diff ??
      {}) as Record<string, unknown>;
    expect(conversationDiff).not.toHaveProperty("confirmation_mode");
    expect(conversationDiff).not.toHaveProperty("security_analyzer");
  });

  it("lets an org admin turn on Require confirmation from Organization Defaults", async () => {
    mockUseConfig.mockReturnValue({
      data: { app_mode: "saas" },
      isLoading: false,
    });
    mockHasPermission.mockReturnValue(true);
    useSelectedOrganizationStore.setState({ organizationId: "1" });
    vi.spyOn(organizationService, "getOrganizationSettings").mockResolvedValue(
      buildSettings({
        conversation_settings: {
          ...MOCK_DEFAULT_USER_SETTINGS.conversation_settings,
          confirmation_mode: true,
          security_analyzer: "llm",
        },
        require_verification_confirmation: false,
      }),
    );
    const saveSpy = vi
      .spyOn(organizationService, "saveOrganizationSettings")
      .mockResolvedValue(buildSettings());

    renderVerificationSettingsScreen({
      scope: "org",
      testId: "org-default-verification-settings-screen",
    });
    await screen.findByTestId("org-default-verification-settings-screen");

    expect(screen.getByTestId("save-button")).toBeDisabled();
    await userEvent.click(
      screen.getByTestId("org-require-verification-confirmation"),
    );
    await userEvent.click(screen.getByTestId("save-button"));

    await waitFor(() => expect(saveSpy).toHaveBeenCalled());
    expect(saveSpy.mock.calls[0][0]).toMatchObject({
      orgId: "1",
      settings: { require_verification_confirmation: true },
    });
  });

  it("blocks saving Require confirmation while org confirmation mode is off", async () => {
    mockUseConfig.mockReturnValue({
      data: { app_mode: "saas" },
      isLoading: false,
    });
    mockHasPermission.mockReturnValue(true);
    useSelectedOrganizationStore.setState({ organizationId: "1" });
    vi.spyOn(organizationService, "getOrganizationSettings").mockResolvedValue(
      buildSettings({ require_verification_confirmation: false }),
    );

    renderVerificationSettingsScreen({
      scope: "org",
      testId: "org-default-verification-settings-screen",
    });
    await screen.findByTestId("org-default-verification-settings-screen");

    await userEvent.click(
      screen.getByTestId("org-require-verification-confirmation"),
    );
    expect(
      screen.getByTestId("org-require-verification-confirmation-needs-mode"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("save-button")).toBeDisabled();
  });
});

describe("organization Require confirmation on the read-only org page", () => {
  const renderReadOnlyOrgPage = async (confirmationMode: boolean) => {
    mockUseConfig.mockReturnValue({
      data: { app_mode: "saas" },
      isLoading: false,
    });
    useSelectedOrganizationStore.setState({ organizationId: "1" });
    vi.spyOn(organizationService, "getOrganizationSettings").mockResolvedValue(
      buildSettings({
        conversation_settings: {
          ...MOCK_DEFAULT_USER_SETTINGS.conversation_settings,
          confirmation_mode: confirmationMode,
          security_analyzer: "llm",
        },
        require_verification_confirmation: true,
      }),
    );
    renderVerificationSettingsScreen({
      scope: "org",
      testId: "org-default-verification-settings-screen",
    });
    await screen.findByTestId("org-default-verification-settings-screen");
  };

  it("shows members the notice when the org imposes a floor", async () => {
    await renderReadOnlyOrgPage(true);
    expect(
      screen.getByTestId("verification-required-by-organization"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("org-require-verification-confirmation"),
    ).not.toBeInTheDocument();
  });

  it("shows no notice for an inconsistent row that imposes nothing", async () => {
    await renderReadOnlyOrgPage(false);
    expect(
      screen.queryByTestId("verification-required-by-organization"),
    ).not.toBeInTheDocument();
  });
});

// The surface a locked SaaS member actually reaches: personal Verification
// redirects to Organization Defaults > Verification, which members can view
// but not edit.
describe("Require confirmation for a SaaS member (actual entry point)", () => {
  it("sends a SaaS user with an active org from personal Verification to Organization Defaults", async () => {
    vi.spyOn(queryClient, "fetchQuery").mockImplementation((async (opts: {
      queryFn: () => unknown;
    }) => opts.queryFn()) as unknown as typeof queryClient.fetchQuery);
    vi.spyOn(OptionService, "getConfig").mockResolvedValue({
      app_mode: "saas",
    } as Awaited<ReturnType<typeof OptionService.getConfig>>);
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [{ id: "1", name: "Acme", is_personal: false }],
      currentOrgId: "1",
    } as unknown as Awaited<
      ReturnType<typeof organizationService.getOrganizations>
    >);
    useSelectedOrganizationStore.setState({ organizationId: "1" });

    const result = await clientLoader({
      request: new Request("http://localhost/settings/verification"),
    });

    expect(result).toBeInstanceOf(Response);
    expect((result as Response).headers.get("Location")).toBe(
      "/settings/org-defaults/verification",
    );
  });

  it("shows the member Required by your organization and offers no write to the locked fields", async () => {
    mockUseConfig.mockReturnValue({
      data: { app_mode: "saas" },
      isLoading: false,
    });
    mockHasPermission.mockReturnValue(false);
    useSelectedOrganizationStore.setState({ organizationId: "1" });
    const getOrgSpy = vi
      .spyOn(organizationService, "getOrganizationSettings")
      .mockResolvedValue(
        buildSettings({
          conversation_settings: {
            ...MOCK_DEFAULT_USER_SETTINGS.conversation_settings,
            confirmation_mode: true,
            security_analyzer: "llm",
          },
          require_verification_confirmation: true,
        }),
      );
    const orgSaveSpy = vi.spyOn(
      organizationService,
      "saveOrganizationSettings",
    );
    const personalSaveSpy = vi.spyOn(SettingsService, "saveSettings");

    const queryClientForTest = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(<OrgDefaultVerificationSettingsScreen />, {
      wrapper: ({ children }) => (
        <QueryClientProvider client={queryClientForTest}>
          {children}
        </QueryClientProvider>
      ),
    });
    await screen.findByTestId("org-default-verification-settings-screen");

    expect(getOrgSpy).toHaveBeenCalledWith({ orgId: "1" });
    expect(
      screen.getByTestId("verification-required-by-organization"),
    ).toBeInTheDocument();
    // Members cannot toggle the switch itself.
    expect(
      screen.queryByTestId("org-require-verification-confirmation"),
    ).not.toBeInTheDocument();

    const confirmation = screen.getByTestId("sdk-settings-confirmation_mode");
    expect(confirmation).toBeDisabled();
    await userEvent.click(confirmation);
    expect(confirmation).toBeDisabled();
    expect(screen.queryByTestId("save-button")).not.toBeInTheDocument();
    expect(orgSaveSpy).not.toHaveBeenCalled();
    expect(personalSaveSpy).not.toHaveBeenCalled();
  });
});

describe("clientLoader permission checks", () => {
  it("should export a clientLoader for route protection", () => {
    expect(clientLoader).toBeDefined();
    expect(typeof clientLoader).toBe("function");
  });
});

it("updates the existing organization verification form with a scoped edit", async () => {
  useSelectedOrganizationStore.setState({ organizationId: "org-1" });
  try {
    vi.spyOn(organizationService, "getOrganizationSettings").mockResolvedValue(
      buildSettings({ org_settings_revision: "org-revision" }),
    );
    const save = vi
      .spyOn(organizationService, "saveOrganizationSettings")
      .mockResolvedValue(buildSettings());
    renderVerificationSettingsScreen(<OrgDefaultVerificationSettingsScreen />);
    await userEvent.click(
      await screen.findByTestId("sdk-settings-confirmation_mode"),
    );
    await userEvent.click(screen.getByTestId("save-button"));
    expect(save).toHaveBeenCalledWith({
      orgId: "org-1",
      settings: {
        org_settings_revision: "org-revision",
        settings_edits: [
          {
            path: ["conversation_settings", "confirmation_mode"],
            op: "set",
            value: true,
          },
        ],
      },
    });
  } finally {
    useSelectedOrganizationStore.setState({ organizationId: null });
  }
});

describe("CondenserSettingsScreen", () => {
  it("sends a revisioned set for changed condenser settings", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(
      buildSettings({
        member_settings_revision: "loaded-revision",
        agent_settings_schema: {
          model_name: "AgentSettings",
          sections: [
            {
              key: "condenser",
              label: "Condenser",
              fields: [
                {
                  key: "condenser.enabled",
                  label: "Enable condensation",
                  section: "condenser",
                  section_label: "Condenser",
                  value_type: "boolean",
                  default: true,
                  choices: [],
                  depends_on: [],
                  prominence: "critical",
                  secret: false,
                  required: false,
                },
              ],
            },
          ],
        },
      }),
    );
    const save = vi
      .spyOn(SettingsService, "saveSettings")
      .mockResolvedValue(true);
    renderVerificationSettingsScreen(<CondenserSettingsScreen />);
    await userEvent.click(
      await screen.findByTestId("sdk-settings-condenser.enabled"),
    );
    await userEvent.click(screen.getByTestId("save-button"));
    expect(save).toHaveBeenCalledWith({
      member_settings_revision: "loaded-revision",
      settings_edits: [
        {
          path: ["agent_settings", "condenser", "enabled"],
          op: "set",
          value: false,
        },
      ],
    });
  });
});
