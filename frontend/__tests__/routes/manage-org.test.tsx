import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { createRoutesStub } from "react-router";
import { selectOrganization } from "test-utils";
import ManageOrg from "#/routes/manage-org";
import { organizationService } from "#/api/organization-service/organization-service.api";
import { SandboxService } from "#/api/sandbox-service/sandbox-service.api";
import SettingsScreen, { clientLoader } from "#/routes/settings";
import {
  resetOrgMockData,
  MOCK_TEAM_ORG_ACME,
  INITIAL_MOCK_ORGS,
  MOCK_ROLE_PERMISSIONS,
} from "#/mocks/org-handlers";
import OptionService from "#/api/option-service/option-service.api";
import { OrganizationMember } from "#/types/org";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";

const mockQueryClient = vi.hoisted(() => {
  const { QueryClient } = require("@tanstack/react-query");
  return new QueryClient();
});

vi.mock("#/query-client-config", () => ({
  queryClient: mockQueryClient,
}));

function ManageOrgWithPortalRoot() {
  return (
    <div>
      <ManageOrg />
      <div data-testid="portal-root" id="portal-root" />
    </div>
  );
}

const RouteStub = createRoutesStub([
  {
    Component: () => <div data-testid="home-screen" />,
    path: "/",
  },
  {
    // @ts-expect-error - type mismatch
    loader: clientLoader,
    Component: SettingsScreen,
    path: "/settings",
    HydrateFallback: () => <div>Loading...</div>,
    children: [
      {
        Component: ManageOrgWithPortalRoot,
        path: "/settings/org",
      },
    ],
  },
]);

let queryClient: QueryClient;

const renderManageOrg = () =>
  render(<RouteStub initialEntries={["/settings/org"]} />, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });

const { navigateMock } = vi.hoisted(() => ({
  navigateMock: vi.fn(),
}));

vi.mock("react-i18next", async () => {
  const actual =
    await vi.importActual<typeof import("react-i18next")>("react-i18next");
  return {
    ...actual,
    useTranslation: () => ({
      t: (key: string) => {
        const translations: Record<string, string> = {
          ORG$SELECT_ORGANIZATION_PLACEHOLDER: "Please select an organization",
          ORG$PERSONAL_WORKSPACE: "Personal Workspace",
        };
        return translations[key] || key;
      },
      i18n: {
        changeLanguage: vi.fn(),
      },
    }),
  };
});

vi.mock("react-router", async () => ({
  ...(await vi.importActual("react-router")),
  useNavigate: () => navigateMock,
}));

vi.mock("#/hooks/query/use-is-authed", () => ({
  useIsAuthed: () => ({ data: true }),
}));

describe("Manage Org Route", () => {
  const getMeSpy = vi.spyOn(organizationService, "getMe");

  const TEST_USERS: Record<"OWNER" | "ADMIN", OrganizationMember> = {
    OWNER: {
      org_id: "1",
      user_id: "1",
      email: "test@example.com",
      role: "owner",
      permissions: MOCK_ROLE_PERMISSIONS.owner,
      llm_api_key: "**********",
      max_iterations: 20,
      llm_model: "gpt-4",
      llm_base_url: "https://api.openai.com",
      status: "active",
    },
    ADMIN: {
      org_id: "1",
      user_id: "1",
      email: "test@example.com",
      role: "admin",
      permissions: MOCK_ROLE_PERMISSIONS.admin,
      llm_api_key: "**********",
      max_iterations: 20,
      llm_model: "gpt-4",
      llm_base_url: "https://api.openai.com",
      status: "active",
    },
  };

  const setupUserMock = (userData: {
    org_id: string;
    user_id: string;
    email: string;
    role: "owner" | "admin" | "member";
    permissions?: string[];
    llm_api_key: string;
    max_iterations: number;
    llm_model: string;
    llm_base_url: string;
    status: "active" | "invited" | "inactive";
  }) => {
    getMeSpy.mockResolvedValue(userData);
  };

  beforeEach(() => {
    // Set Zustand store to a team org so clientLoader's org route protection allows access
    useSelectedOrganizationStore.setState({
      organizationId: MOCK_TEAM_ORG_ACME.id,
    });
    // Seed organizations into the module-level queryClient used by clientLoader
    mockQueryClient.setQueryData(["organizations"], {
      items: [MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });

    queryClient = new QueryClient();
    // Pre-seed organizations so org selector renders immediately (avoids flaky race with API fetch)
    queryClient.setQueryData(["organizations"], {
      items: INITIAL_MOCK_ORGS,
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });

    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    getConfigSpy.mockResolvedValue(
      createMockWebClientConfig({
        app_mode: "saas",
        feature_flags: {
          enable_billing: true, // Enable billing by default so billing UI is shown
          hide_llm_settings: false,
          enable_jira: false,
          enable_jira_dc: false,
          enable_linear: false,
          hide_users_page: false,
          hide_billing_page: false,
          hide_integrations_page: false,
        },
      }),
    );

    // Set default mock for user (owner role has all permissions)
    setupUserMock(TEST_USERS.OWNER);
  });

  afterEach(() => {
    vi.clearAllMocks();
    resetOrgMockData();
    useSelectedOrganizationStore.setState({ organizationId: null });
    mockQueryClient.clear();
    queryClient?.clear();
  });

  it("should render account details", async () => {
    renderManageOrg();
    await screen.findByTestId("manage-org-screen");

    await selectOrganization({ orgIndex: 0 });

    await waitFor(() => {
      const orgName = screen.getByTestId("org-name");
      expect(orgName).toHaveTextContent("Personal Workspace");
    });
  });

  describe("actions", () => {
    it("should be able to update the organization name", async () => {
      const updateOrgNameSpy = vi.spyOn(
        organizationService,
        "updateOrganization",
      );
      const getConfigSpy = vi.spyOn(OptionService, "getConfig");

      getConfigSpy.mockResolvedValue(
        createMockWebClientConfig({
          app_mode: "saas", // required to enable getMe
        }),
      );

      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      await selectOrganization({ orgIndex: 0 });

      const orgName = screen.getByTestId("org-name");
      await waitFor(() =>
        expect(orgName).toHaveTextContent("Personal Workspace"),
      );

      expect(
        screen.queryByTestId("update-org-name-form"),
      ).not.toBeInTheDocument();

      const changeOrgNameButton = within(orgName).getByRole("button", {
        name: /change/i,
      });
      await userEvent.click(changeOrgNameButton);

      const orgNameForm = screen.getByTestId("update-org-name-form");
      const orgNameInput = within(orgNameForm).getByRole("textbox");
      const saveButton = within(orgNameForm).getByRole("button", {
        name: /save/i,
      });

      await userEvent.type(orgNameInput, "New Org Name");
      await userEvent.click(saveButton);

      expect(updateOrgNameSpy).toHaveBeenCalledWith({
        orgId: "1",
        name: "New Org Name",
      });

      await waitFor(() => {
        expect(
          screen.queryByTestId("update-org-name-form"),
        ).not.toBeInTheDocument();
        expect(orgName).toHaveTextContent("New Org Name");
      });
    });

    it("should NOT allow roles other than owners to change org name", async () => {
      setupUserMock(TEST_USERS.ADMIN);

      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      await selectOrganization({ orgIndex: 3 }); // user is admin in org 4 (All Hands AI)

      const orgName = screen.getByTestId("org-name");
      const changeOrgNameButton = within(orgName).queryByRole("button", {
        name: /change/i,
      });
      expect(changeOrgNameButton).not.toBeInTheDocument();
    });

    it("should NOT allow roles other than owners to delete an organization", async () => {
      setupUserMock(TEST_USERS.ADMIN);

      const getConfigSpy = vi.spyOn(OptionService, "getConfig");
      getConfigSpy.mockResolvedValue(
        createMockWebClientConfig({
          app_mode: "saas", // required to enable getMe
        }),
      );

      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      await selectOrganization({ orgIndex: 3 }); // user is admin in org 4 (All Hands AI)

      const deleteOrgButton = screen.queryByRole("button", {
        name: /ORG\$DELETE_ORGANIZATION/i,
      });
      expect(deleteOrgButton).not.toBeInTheDocument();
    });

    it("should be able to delete an organization", async () => {
      const deleteOrgSpy = vi.spyOn(organizationService, "deleteOrganization");

      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      await selectOrganization({ orgIndex: 0 });

      expect(
        screen.queryByTestId("delete-org-confirmation"),
      ).not.toBeInTheDocument();

      const deleteOrgButton = await waitFor(() =>
        screen.getByRole("button", {
          name: /ORG\$DELETE_ORGANIZATION/i,
        }),
      );
      await userEvent.click(deleteOrgButton);

      const deleteConfirmation = screen.getByTestId("delete-org-confirmation");
      const confirmButton = within(deleteConfirmation).getByRole("button", {
        name: /BUTTON\$CONFIRM/i,
      });

      await userEvent.click(confirmButton);

      expect(deleteOrgSpy).toHaveBeenCalledWith({ orgId: "1" });
      expect(
        screen.queryByTestId("delete-org-confirmation"),
      ).not.toBeInTheDocument();

      await screen.findByTestId("home-screen");
    });

    it("should let an org admin turn off shared conversation discovery", async () => {
      // Arrange
      setupUserMock(TEST_USERS.ADMIN);
      const updateOrganizationSpy = vi
        .spyOn(organizationService, "updateOrganization")
        .mockResolvedValue({
          ...INITIAL_MOCK_ORGS[3],
          enable_shared_conversation_discovery: false,
        });
      renderManageOrg();
      await screen.findByTestId("manage-org-screen");
      await selectOrganization({ orgIndex: 3 }); // user is admin in org 4 (All Hands AI)

      // Act
      await userEvent.click(
        await screen.findByText("ORG$DISCOVER_SHARED_CONVERSATIONS"),
      );

      // Assert
      expect(updateOrganizationSpy).toHaveBeenCalledWith({
        orgId: "4",
        enable_shared_conversation_discovery: false,
      });
    });

    describe("default sandbox", () => {
      const enableSandboxSelector = (
        enabled: boolean,
        sandboxAccessPage = false,
      ) => {
        vi.spyOn(OptionService, "getConfig").mockResolvedValue(
          createMockWebClientConfig({
            app_mode: "saas",
            feature_flags: {
              enable_billing: true,
              hide_llm_settings: false,
              enable_jira: false,
              enable_jira_dc: false,
              enable_linear: false,
              hide_users_page: false,
              hide_billing_page: false,
              hide_integrations_page: false,
              enable_sandbox_selector: enabled,
              enable_org_sandbox_specs: sandboxAccessPage,
            },
          }),
        );
      };

      beforeEach(() => {
        vi.spyOn(SandboxService, "searchSandboxSpecs").mockResolvedValue({
          items: [
            {
              id: "small",
              name: "small",
              command: null,
              created_at: "2026-01-01T00:00:00Z",
              initial_env: {},
              working_dir: "/workspace",
            },
            {
              id: "large",
              name: "large",
              command: null,
              created_at: "2026-01-01T00:00:00Z",
              initial_env: {},
              working_dir: "/workspace",
            },
          ],
          next_page_id: null,
        });
      });

      it("should let an org admin pick the default sandbox from the available ones", async () => {
        // Arrange
        enableSandboxSelector(true);
        setupUserMock(TEST_USERS.ADMIN);
        const updateOrganizationSpy = vi
          .spyOn(organizationService, "updateOrganization")
          .mockResolvedValue({
            ...INITIAL_MOCK_ORGS[3],
            default_sandbox_spec_name: "large",
          });
        renderManageOrg();
        await screen.findByTestId("manage-org-screen");
        await selectOrganization({ orgIndex: 3 });

        // Act
        await userEvent.click(
          await screen.findByTestId("org-default-sandbox-spec-input"),
        );
        await userEvent.click(await screen.findByText("large"));

        // Assert
        await waitFor(() =>
          expect(updateOrganizationSpy).toHaveBeenCalledWith({
            orgId: "4",
            default_sandbox_spec_name: "large",
          }),
        );
      });

      it("should leave the default sandbox to the Sandbox Access page while it is on", async () => {
        // Arrange: OHE-4441 sets the default with the allowed specs there.
        enableSandboxSelector(true, true);
        setupUserMock(TEST_USERS.ADMIN);
        renderManageOrg();
        await screen.findByTestId("manage-org-screen");

        // Act
        await selectOrganization({ orgIndex: 3 });

        // Assert
        await screen.findByTestId("discover-shared-conversations-switch");
        expect(
          screen.queryByTestId("org-default-sandbox-spec-input"),
        ).not.toBeInTheDocument();
      });

      it("should not offer the default sandbox while the sandbox selector is off", async () => {
        // Arrange
        enableSandboxSelector(false);
        setupUserMock(TEST_USERS.ADMIN);
        renderManageOrg();
        await screen.findByTestId("manage-org-screen");

        // Act
        await selectOrganization({ orgIndex: 3 });

        // Assert
        await screen.findByTestId("discover-shared-conversations-switch");
        expect(
          screen.queryByTestId("org-default-sandbox-spec-input"),
        ).not.toBeInTheDocument();
      });
    });

    describe("All Hands Mode", () => {
      // What the Super Admin turned on for the instance. Both on by default.
      const mockInstanceFlags = ({
        serviceAccounts = true,
        allHandsMode = true,
      }: { serviceAccounts?: boolean; allHandsMode?: boolean } = {}) => {
        vi.spyOn(OptionService, "getConfig").mockResolvedValue(
          createMockWebClientConfig({
            app_mode: "saas",
            feature_flags: {
              enable_billing: true,
              hide_llm_settings: false,
              enable_jira: false,
              enable_jira_dc: false,
              enable_linear: false,
              hide_users_page: false,
              hide_billing_page: false,
              hide_integrations_page: false,
              enable_service_accounts: serviceAccounts,
              enable_all_hands_mode: allHandsMode,
            },
          }),
        );
      };

      it("should let an org admin turn on All Hands Mode, which starts off", async () => {
        // Arrange
        mockInstanceFlags();
        setupUserMock(TEST_USERS.ADMIN);
        const updateOrganizationSpy = vi
          .spyOn(organizationService, "updateOrganization")
          .mockResolvedValue({
            ...INITIAL_MOCK_ORGS[3],
            enable_all_hands_mode: true,
          });
        renderManageOrg();
        await screen.findByTestId("manage-org-screen");
        await selectOrganization({ orgIndex: 3 }); // user is admin in org 4 (All Hands AI)

        // Act
        await userEvent.click(await screen.findByText("ORG$ALL_HANDS_MODE"));

        // Assert
        expect(updateOrganizationSpy).toHaveBeenCalledWith({
          orgId: "4",
          enable_all_hands_mode: true,
        });
      });

      it("should not offer All Hands Mode while the Super Admin flag is off", async () => {
        // Arrange
        mockInstanceFlags({ allHandsMode: false });
        setupUserMock(TEST_USERS.ADMIN);
        renderManageOrg();
        await screen.findByTestId("manage-org-screen");

        // Act
        await selectOrganization({ orgIndex: 3 });

        // Assert
        await screen.findByTestId("discover-shared-conversations-switch");
        expect(
          screen.queryByTestId("all-hands-mode-switch"),
        ).not.toBeInTheDocument();
      });

      it("should not offer All Hands Mode while service accounts are off", async () => {
        // Arrange
        mockInstanceFlags({ serviceAccounts: false });
        setupUserMock(TEST_USERS.ADMIN);
        renderManageOrg();
        await screen.findByTestId("manage-org-screen");

        // Act
        await selectOrganization({ orgIndex: 3 });

        // Assert
        await screen.findByTestId("discover-shared-conversations-switch");
        expect(
          screen.queryByTestId("all-hands-mode-switch"),
        ).not.toBeInTheDocument();
      });

      it("should not offer All Hands Mode in a personal workspace", async () => {
        // Arrange
        mockInstanceFlags();
        renderManageOrg();
        await screen.findByTestId("manage-org-screen");

        // Act
        await selectOrganization({ orgIndex: 0 });

        // Assert
        await screen.findByTestId("delete-org-bar");
        expect(
          screen.queryByTestId("all-hands-mode-switch"),
        ).not.toBeInTheDocument();
      });
    });

    it("should not offer shared conversation discovery in a personal workspace", async () => {
      // Arrange
      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      // Act
      await selectOrganization({ orgIndex: 0 });

      // Assert
      await screen.findByTestId("delete-org-bar");
      expect(
        screen.queryByTestId("discover-shared-conversations-switch"),
      ).not.toBeInTheDocument();
    });

    it.todo("should be able to update the organization billing info");
  });

  describe("Role-based delete organization permission behavior", () => {
    it("should show delete organization button when user has canDeleteOrganization permission (Owner role)", async () => {
      setupUserMock(TEST_USERS.OWNER);

      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      await selectOrganization({ orgIndex: 0 });

      const deleteButton = await screen.findByRole("button", {
        name: /ORG\$DELETE_ORGANIZATION/i,
      });

      expect(deleteButton).toBeInTheDocument();
      expect(deleteButton).not.toBeDisabled();
      const deleteBar = screen.getByTestId("delete-org-bar");
      expect(deleteBar).toContainElement(deleteButton);
      expect(deleteBar).toHaveTextContent("ORG$DANGER_ZONE");
      expect(deleteBar).toHaveTextContent("ORG$DANGER_ZONE_DELETE_BAR");
    });

    it("should not show delete organization button when user lacks canDeleteOrganization permission ('Admin' role)", async () => {
      setupUserMock({
        org_id: "1",
        user_id: "1",
        email: "test@example.com",
        role: "admin",
        permissions: MOCK_ROLE_PERMISSIONS.admin,
        llm_api_key: "**********",
        max_iterations: 20,
        llm_model: "gpt-4",
        llm_base_url: "https://api.openai.com",
        status: "active",
      });

      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      await selectOrganization({ orgIndex: 0 });

      const deleteButton = screen.queryByRole("button", {
        name: /ORG\$DELETE_ORGANIZATION/i,
      });

      expect(deleteButton).not.toBeInTheDocument();
      expect(screen.queryByTestId("delete-org-bar")).not.toBeInTheDocument();
    });

    it("should not show delete organization button when user lacks canDeleteOrganization permission ('Member' role)", async () => {
      setupUserMock({
        org_id: "1",
        user_id: "1",
        email: "test@example.com",
        role: "member",
        permissions: MOCK_ROLE_PERMISSIONS.member,
        llm_api_key: "**********",
        max_iterations: 20,
        llm_model: "gpt-4",
        llm_base_url: "https://api.openai.com",
        status: "active",
      });

      // Members lack view_billing permission, so the clientLoader redirects away from /settings/org
      renderManageOrg();

      // The manage-org screen should NOT be accessible — clientLoader redirects
      await waitFor(() => {
        expect(
          screen.queryByTestId("manage-org-screen"),
        ).not.toBeInTheDocument();
      });
    });

    it("should open delete confirmation modal when delete button is clicked (with permission)", async () => {
      setupUserMock(TEST_USERS.OWNER);

      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      await selectOrganization({ orgIndex: 0 });

      expect(
        screen.queryByTestId("delete-org-confirmation"),
      ).not.toBeInTheDocument();

      const deleteButton = await screen.findByRole("button", {
        name: /ORG\$DELETE_ORGANIZATION/i,
      });
      await userEvent.click(deleteButton);

      expect(screen.getByTestId("delete-org-confirmation")).toBeInTheDocument();
    });
  });

  describe("enable_billing feature flag", () => {
    it("should show organization name section when enable_billing is true", async () => {
      // Arrange
      const getConfigSpy = vi.spyOn(OptionService, "getConfig");
      getConfigSpy.mockResolvedValue(
        createMockWebClientConfig({
          app_mode: "saas",
          feature_flags: {
            enable_billing: true,
            hide_llm_settings: false,
            enable_jira: false,
            enable_jira_dc: false,
            enable_linear: false,
            hide_users_page: false,
            hide_billing_page: false,
            hide_integrations_page: false,
          },
        }),
      );

      // Act
      renderManageOrg();
      await screen.findByTestId("manage-org-screen");
      await selectOrganization({ orgIndex: 0 });

      // Assert
      await waitFor(() => {
        expect(screen.getByTestId("org-name")).toBeInTheDocument();
      });

      getConfigSpy.mockRestore();
    });
  });

  describe("Git conversation routing visibility", () => {
    it("should show the section by default for owners", async () => {
      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      await waitFor(() => {
        expect(
          screen.getByTestId("git-conversation-routing"),
        ).toBeInTheDocument();
      });

      const screenRoot = screen.getByTestId("manage-org-screen");
      const gitSection = screen.getByTestId("git-conversation-routing");
      const deleteBar = await screen.findByTestId("delete-org-bar");
      expect(
        screenRoot.compareDocumentPosition(gitSection) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(
        gitSection.compareDocumentPosition(deleteBar) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    });

    // An org-only install (personal workspaces hidden) where the user
    // belongs to a single team org.
    const seedOrgOnlyInstall = (defaultOrgFallbackActive: boolean) => {
      vi.spyOn(OptionService, "getConfig").mockResolvedValue(
        createMockWebClientConfig({
          app_mode: "saas",
          feature_flags: {
            enable_billing: true,
            hide_llm_settings: false,
            enable_jira: false,
            enable_jira_dc: false,
            enable_linear: false,
            hide_users_page: false,
            hide_billing_page: false,
            hide_integrations_page: false,
            hide_personal_workspaces: true,
          },
        }),
      );
      queryClient.setQueryData(["organizations"], {
        items: [MOCK_TEAM_ORG_ACME],
        currentOrgId: MOCK_TEAM_ORG_ACME.id,
        defaultOrgFallbackActive,
      });
    };

    it("should hide the section in org-only installs while unclaimed Git events fall back to the default org", async () => {
      // Arrange
      seedOrgOnlyInstall(true);

      // Act
      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      // Assert
      await waitFor(() => {
        expect(screen.getByTestId("org-name")).toBeInTheDocument();
      });
      expect(
        screen.queryByTestId("git-conversation-routing"),
      ).not.toBeInTheDocument();
    });

    it("should show the section in org-only installs once the default-org fallback is off", async () => {
      // Arrange
      seedOrgOnlyInstall(false);

      // Act
      renderManageOrg();

      // Assert
      expect(
        await screen.findByTestId("git-conversation-routing"),
      ).toBeInTheDocument();
    });

    const seedSelfHostedInstall = () =>
      vi.spyOn(OptionService, "getConfig").mockResolvedValue(
        createMockWebClientConfig({
          app_mode: "saas",
          feature_flags: {
            ...createMockWebClientConfig().feature_flags,
            deployment_mode: "self_hosted",
          },
        }),
      );

    it("should hide the section on a self-hosted install, where a claim is optional, when the org holds none", async () => {
      // Arrange
      seedSelfHostedInstall();
      const getGitClaimsSpy = vi
        .spyOn(organizationService, "getGitClaims")
        .mockResolvedValue([]);

      // Act
      renderManageOrg();
      await screen.findByTestId("manage-org-screen");

      // Assert
      await screen.findByTestId("delete-org-bar");
      await waitFor(() => expect(getGitClaimsSpy).toHaveBeenCalled());
      expect(
        screen.queryByTestId("git-conversation-routing"),
      ).not.toBeInTheDocument();
    });

    it("should show a self-hosted org the claims it already holds, to disconnect them", async () => {
      // Arrange
      seedSelfHostedInstall();
      vi.spyOn(organizationService, "getGitClaims").mockResolvedValue([
        {
          id: "claim-1",
          org_id: "1",
          provider: "github",
          git_organization: "acme",
          claimed_by: "1",
          claimed_at: "2026-01-01T00:00:00",
        },
      ]);

      // Act
      renderManageOrg();

      // Assert
      const section = await screen.findByTestId("git-conversation-routing");
      expect(
        await within(section).findByTestId("org-row-github:acme"),
      ).toBeInTheDocument();
      // Nothing new can be claimed: only the held claim is listed.
      expect(within(section).getAllByTestId(/^org-row-/)).toHaveLength(1);
    });
  });
});
