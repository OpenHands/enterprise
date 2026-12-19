import type { ReactElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { organizationService } from "#/api/organization-service/organization-service.api";
import SettingsService from "#/api/settings-service/settings-service.api";
import { MOCK_DEFAULT_USER_SETTINGS } from "#/mocks/handlers";
import ConversationLimitsSettingsScreen from "#/routes/conversation-limits-settings";
import OrgDefaultConversationLimitsSettingsScreen from "#/routes/org-default-conversation-limits-settings";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";
import type { Settings } from "#/types/settings";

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

const buildSettings = (overrides: Partial<Settings> = {}): Settings => ({
  ...MOCK_DEFAULT_USER_SETTINGS,
  ...overrides,
  conversation_settings: {
    ...MOCK_DEFAULT_USER_SETTINGS.conversation_settings,
    ...overrides.conversation_settings,
  },
  conversation_settings_schema:
    overrides.conversation_settings_schema ??
    MOCK_DEFAULT_USER_SETTINGS.conversation_settings_schema,
});

function renderScreen(node: ReactElement) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  return render(node, {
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
  mockHasPermission.mockReturnValue(true);
  useSelectedOrganizationStore.setState({ organizationId: "1" });
});

describe("ConversationLimitsSettingsScreen", () => {
  it("shows the two default limits and nothing from the other sections", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(buildSettings());

    renderScreen(<ConversationLimitsSettingsScreen />);

    await screen.findByTestId("conversation-limits-settings-screen");

    // Both fields are major-prominence, so the page must open on the tier that
    // holds them rather than on an empty basic form.
    expect(
      screen.getByTestId("sdk-settings-max_iterations"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("sdk-settings-max_budget_per_run"),
    ).toBeInTheDocument();
    // Verification and Runtime have their own pages.
    expect(
      screen.queryByTestId("sdk-settings-confirmation_mode"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("sdk-settings-default_runtime"),
    ).not.toBeInTheDocument();
  });

  it("saves a default budget per conversation as a conversation settings diff", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(buildSettings());
    const saveSpy = vi
      .spyOn(SettingsService, "saveSettings")
      .mockResolvedValue(true);

    renderScreen(<ConversationLimitsSettingsScreen />);
    await screen.findByTestId("conversation-limits-settings-screen");

    const budget = screen.getByTestId("sdk-settings-max_budget_per_run");
    await userEvent.type(budget, "0.2");
    await userEvent.click(screen.getByTestId("save-button"));

    await waitFor(() => expect(saveSpy).toHaveBeenCalled());
    expect(saveSpy.mock.calls[0][0]).toMatchObject({
      conversation_settings_diff: { max_budget_per_run: 0.2 },
    });
  });

  it("saves no limit when the budget field is cleared", async () => {
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(
      buildSettings({
        conversation_settings: {
          ...MOCK_DEFAULT_USER_SETTINGS.conversation_settings,
          max_budget_per_run: 5,
        },
      }),
    );
    const saveSpy = vi
      .spyOn(SettingsService, "saveSettings")
      .mockResolvedValue(true);

    renderScreen(<ConversationLimitsSettingsScreen />);
    await screen.findByTestId("conversation-limits-settings-screen");

    await userEvent.clear(
      screen.getByTestId("sdk-settings-max_budget_per_run"),
    );
    await userEvent.click(screen.getByTestId("save-button"));

    await waitFor(() => expect(saveSpy).toHaveBeenCalled());
    expect(saveSpy.mock.calls[0][0]).toMatchObject({
      conversation_settings_diff: { max_budget_per_run: null },
    });
  });
});

describe("OrgDefaultConversationLimitsSettingsScreen", () => {
  beforeEach(() => {
    mockUseConfig.mockReturnValue({
      data: { app_mode: "saas" },
      isLoading: false,
    });
  });

  it("renders the org defaults banner above the limits", async () => {
    vi.spyOn(organizationService, "getOrganizationSettings").mockResolvedValue(
      buildSettings(),
    );

    renderScreen(<OrgDefaultConversationLimitsSettingsScreen />);

    await screen.findByTestId(
      "org-default-conversation-limits-settings-screen",
    );

    expect(screen.getByText("SETTINGS$ORG_DEFAULTS_INFO")).toBeInTheDocument();
    expect(
      screen.getByTestId("sdk-settings-max_budget_per_run"),
    ).toBeInTheDocument();
  });

  it("saves the org default budget through the organization endpoint", async () => {
    vi.spyOn(organizationService, "getOrganizationSettings").mockResolvedValue(
      buildSettings(),
    );
    const saveSpy = vi
      .spyOn(organizationService, "saveOrganizationSettings")
      .mockResolvedValue(buildSettings());

    renderScreen(<OrgDefaultConversationLimitsSettingsScreen />);
    await screen.findByTestId(
      "org-default-conversation-limits-settings-screen",
    );

    const budget = screen.getByTestId("sdk-settings-max_budget_per_run");
    await userEvent.type(budget, "2.5");
    await userEvent.click(screen.getByTestId("save-button"));

    await waitFor(() => expect(saveSpy).toHaveBeenCalled());
    expect(saveSpy.mock.calls[0][0]).toMatchObject({
      orgId: "1",
      settings: {
        conversation_settings_diff: { max_budget_per_run: 2.5 },
      },
    });
  });

  it("is read-only for a member without edit_llm_settings", async () => {
    mockHasPermission.mockReturnValue(false);
    vi.spyOn(organizationService, "getOrganizationSettings").mockResolvedValue(
      buildSettings(),
    );

    renderScreen(<OrgDefaultConversationLimitsSettingsScreen />);
    await screen.findByTestId(
      "org-default-conversation-limits-settings-screen",
    );

    expect(
      screen.getByTestId("sdk-settings-max_budget_per_run"),
    ).toBeDisabled();
    expect(screen.queryByTestId("save-button")).not.toBeInTheDocument();
  });
});
