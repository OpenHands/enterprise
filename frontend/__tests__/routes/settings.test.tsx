import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createRoutesStub } from "react-router";
import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import SettingsScreen, { clientLoader } from "#/routes/settings";
import { getFirstAvailablePath } from "#/utils/settings-utils";
import OptionService from "#/api/option-service/option-service.api";
import { OrganizationMember } from "#/types/org";
import { organizationService } from "#/api/organization-service/organization-service.api";
import { adminService } from "#/api/admin-service/admin-service.api";
import {
  MOCK_PERSONAL_ORG,
  MOCK_TEAM_ORG_ACME,
  MOCK_ROLE_PERMISSIONS,
} from "#/mocks/org-handlers";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";
import { WebClientFeatureFlags } from "#/api/option-service/option.types";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";

const { handleLogoutMock, mockQueryClient } = vi.hoisted(() => ({
  handleLogoutMock: vi.fn(),
  mockQueryClient: (() => {
    const { QueryClient } = require("@tanstack/react-query");
    return new QueryClient();
  })(),
}));

vi.mock("#/hooks/use-app-logout", () => ({
  useAppLogout: vi.fn().mockReturnValue({ handleLogout: handleLogoutMock }),
}));

vi.mock("#/query-client-config", () => ({
  queryClient: mockQueryClient,
}));

vi.mock("#/api/admin-service/admin-service.api", () => ({
  adminService: {
    getMySuperAdminStatus: vi.fn().mockResolvedValue(false),
    getAllUsers: vi.fn().mockResolvedValue({
      items: [],
      current_page: 1,
      per_page: 10,
    }),
    getAllUsersCount: vi.fn().mockResolvedValue(0),
  },
}));

vi.mock("react-i18next", async () => {
  const actual =
    await vi.importActual<typeof import("react-i18next")>("react-i18next");
  return {
    ...actual,
    useTranslation: () => ({
      t: (key: string) => {
        const translations: Record<string, string> = {
          SETTINGS$NAV_INTEGRATIONS: "Integrations",
          SETTINGS$NAV_APPLICATION: "Application Settings",
          SETTINGS$NAV_CREDITS: "Billing & Credits",
          SETTINGS$NAV_API_KEYS: "API Keys",
          SETTINGS$NAV_LLM: "LLM",
          SETTINGS$NAV_SECRETS: "Secrets",
          SETTINGS$NAV_MCP: "MCP",
          SETTINGS$NAV_USER: "User Settings",
          SETTINGS$NAV_BILLING: "Billing & Credits",
          SETTINGS$TITLE: "Settings",
          COMMON$LANGUAGE_MODEL_LLM: "LLM",
          SETTINGS$ORG_WIDE_SETTING_BADGE:
            "This setting affects the whole organization",
          SETTINGS$ORG_MANAGED_BY_ADMIN_BADGE:
            "This setting is managed by your organization administrator",
        };
        return translations[key] || key;
      },
      i18n: {
        changeLanguage: vi.fn(),
      },
    }),
  };
});

describe("Settings Screen", () => {
  const createMockUser = (
    overrides: Partial<OrganizationMember> = {},
  ): OrganizationMember => ({
    org_id: "org-1",
    user_id: "user-1",
    email: "test@example.com",
    role: "member",
    llm_api_key: "",
    max_iterations: 100,
    llm_model: "gpt-4",
    llm_base_url: "",
    status: "active",
    permissions: MOCK_ROLE_PERMISSIONS[overrides.role ?? "member"],
    ...overrides,
  });

  const seedActiveUser = (user: Partial<OrganizationMember>) => {
    useSelectedOrganizationStore.setState({ organizationId: "org-1" });
    vi.spyOn(organizationService, "getMe").mockResolvedValue(
      createMockUser(user),
    );
  };

  const RouterStub = createRoutesStub([
    {
      Component: SettingsScreen,
      // @ts-expect-error - custom loader
      loader: clientLoader,
      path: "/settings",
      children: [
        {
          Component: () => <div data-testid="llm-settings-screen" />,
          path: "/settings",
        },
        {
          Component: () => <div data-testid="user-settings-screen" />,
          path: "/settings/user",
        },
        {
          Component: () => <div data-testid="git-settings-screen" />,
          path: "/settings/integrations",
        },
        {
          Component: () => <div data-testid="application-settings-screen" />,
          path: "/settings/app",
        },
        {
          Component: () => <div data-testid="billing-settings-screen" />,
          path: "/settings/billing",
        },
        {
          Component: () => <div data-testid="credits-settings-screen" />,
          path: "/settings/credits",
        },
        {
          Component: () => <div data-testid="api-keys-settings-screen" />,
          path: "/settings/api-keys",
        },
        {
          Component: () => <div data-testid="org-members-settings-screen" />,
          path: "/settings/org-members",
          handle: { hideTitle: true },
        },
        {
          Component: () => <div data-testid="organization-settings-screen" />,
          path: "/settings/org",
        },
        {
          Component: () => <div data-testid="condenser-settings-screen" />,
          path: "/settings/condenser",
        },
        {
          Component: () => <div data-testid="verification-settings-screen" />,
          path: "/settings/verification",
        },
        {
          Component: () => (
            <div data-testid="org-default-llm-settings-screen" />
          ),
          path: "/settings/org-defaults",
        },
        {
          Component: () => (
            <div data-testid="org-default-condenser-settings-screen" />
          ),
          path: "/settings/org-defaults/condenser",
        },
        {
          Component: () => (
            <div data-testid="org-default-verification-settings-screen" />
          ),
          path: "/settings/org-defaults/verification",
        },
        {
          Component: () => <div data-testid="budgets-settings-screen" />,
          path: "/settings/budgets",
        },
      ],
    },
  ]);

  const renderSettingsScreen = (path = "/settings") =>
    render(<RouterStub initialEntries={[path]} />, {
      wrapper: ({ children }) => (
        <QueryClientProvider client={mockQueryClient}>
          {children}
        </QueryClientProvider>
      ),
    });

  it("should render the navbar", async () => {
    const sectionsToInclude = ["llm", "integrations", "secrets"];
    const sectionsToExclude = ["api keys", "credits", "billing"];
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    // @ts-expect-error - only return app mode
    getConfigSpy.mockResolvedValue({
      app_mode: "oss",
    });

    mockQueryClient.clear();

    renderSettingsScreen();

    const navbar = await screen.findByTestId("settings-navbar");
    sectionsToInclude.forEach((section) => {
      const sectionElements = within(navbar).getAllByText(section, {
        exact: false, // case insensitive
      });
      expect(sectionElements.length).toBeGreaterThan(0);
    });
    sectionsToExclude.forEach((section) => {
      const sectionElement = within(navbar).queryByText(section, {
        exact: false, // case insensitive
      });
      expect(sectionElement).not.toBeInTheDocument();
    });
    await userEvent.click(
      within(navbar).getByTestId("settings-nav-user-trigger"),
    );
    expect(
      within(navbar).getByRole("menuitem", { name: "Application Settings" }),
    ).toBeInTheDocument();

    getConfigSpy.mockRestore();
  });

  it("should render the saas navbar", async () => {
    const saasConfig = {
      app_mode: "saas",
      feature_flags: {
        enable_billing: true,
        hide_llm_settings: false,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
      },
    };

    mockQueryClient.clear();
    mockQueryClient.setQueryData(["web-client-config"], saasConfig);
    seedActiveUser({ role: "admin" });

    const sectionsToInclude = [
      "llm", // LLM settings are always shown in SaaS mode
      "integrations",
      "billing", // The nav item shows "Billing" text and routes to /billing
      "secrets",
      "api keys",
    ];
    const sectionsToExclude: string[] = [];

    renderSettingsScreen();

    const navbar = await screen.findByTestId("settings-navbar");
    await waitFor(() => {
      expect(within(navbar).getByText("Billing & Credits")).toBeInTheDocument();
    });
    sectionsToInclude.forEach((section) => {
      const sectionElements = within(navbar).getAllByText(section, {
        exact: false, // case insensitive
      });
      expect(sectionElements.length).toBeGreaterThan(0);
    });
    sectionsToExclude.forEach((section) => {
      const sectionElement = within(navbar).queryByText(section, {
        exact: false, // case insensitive
      });
      expect(sectionElement).not.toBeInTheDocument();
    });
    expect(
      within(navbar).getByRole("link", { name: "User Settings" }),
    ).toBeInTheDocument();
    expect(
      within(navbar).getByRole("link", { name: "Application Settings" }),
    ).toBeInTheDocument();
  });

  it("should not link to the Agent Profiles library in the saas navbar", async () => {
    // Arrange
    mockQueryClient.clear();
    mockQueryClient.setQueryData(["web-client-config"], { app_mode: "saas" });
    seedActiveUser({ role: "member" });

    // Act
    renderSettingsScreen();

    // Assert
    const navbar = await screen.findByTestId("settings-navbar");
    await within(navbar).findByText("SETTINGS$AGENT");
    expect(
      navbar.querySelector('a[href="/canvas/settings/agents"]'),
    ).not.toBeInTheDocument();
  });

  it("should not be able to access saas-only routes in oss mode", async () => {
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    // @ts-expect-error - only return app mode
    getConfigSpy.mockResolvedValue({
      app_mode: "oss",
    });

    mockQueryClient.clear();

    // In OSS mode, accessing restricted routes should redirect to /settings
    // Since createRoutesStub doesn't handle clientLoader redirects properly,
    // we test that the correct navbar is shown (OSS navbar) and that
    // the restricted route components are not rendered when accessing /settings
    renderSettingsScreen("/settings");

    const navbar = await screen.findByTestId("settings-navbar");
    expect(within(navbar).getByText("LLM")).toBeInTheDocument();
    expect(
      within(navbar).queryByText("credits", { exact: false }),
    ).not.toBeInTheDocument();

    expect(screen.getByTestId("llm-settings-screen")).toBeInTheDocument();
    expect(
      screen.queryByTestId("billing-settings-screen"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("api-keys-settings-screen"),
    ).not.toBeInTheDocument();

    getConfigSpy.mockRestore();
  });

  it.each([
    {
      path: "/settings/org-defaults",
      testId: "org-default-llm-settings-screen",
    },
    {
      path: "/settings/org-defaults/condenser",
      testId: "org-default-condenser-settings-screen",
    },
    {
      path: "/settings/org-defaults/verification",
      testId: "org-default-verification-settings-screen",
    },
  ])(
    "should redirect away from $path in OSS mode",
    async ({ path, testId }) => {
      const getConfigSpy = vi.spyOn(OptionService, "getConfig");
      // @ts-expect-error - only return app mode
      getConfigSpy.mockResolvedValue({ app_mode: "oss" });
      mockQueryClient.clear();

      renderSettingsScreen(path);

      await waitFor(() => {
        expect(screen.getByTestId("llm-settings-screen")).toBeInTheDocument();
      });
      expect(screen.queryByTestId(testId)).not.toBeInTheDocument();

      getConfigSpy.mockRestore();
    },
  );

  it.todo("should not be able to access oss-only routes in saas mode");

  describe("Personal org vs team org visibility", () => {
    it("should not show Organization and Organization Members settings items when personal org is selected", async () => {
      vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      vi.spyOn(organizationService, "getMe").mockResolvedValue({
        org_id: "1",
        user_id: "99",
        email: "me@test.com",
        role: "admin",
        permissions: MOCK_ROLE_PERMISSIONS.admin,
        llm_api_key: "**********",
        max_iterations: 20,
        llm_model: "gpt-4",
        llm_base_url: "https://api.openai.com",
        status: "active",
      });

      renderSettingsScreen();

      const navbar = await screen.findByTestId("settings-navbar");

      // Organization and Organization Members should NOT be visible for personal org
      expect(
        within(navbar).queryByText("Organization Members"),
      ).not.toBeInTheDocument();
      expect(
        within(navbar).queryByText("Organization"),
      ).not.toBeInTheDocument();
    });

    it("should not show Billing settings item when team org is selected", async () => {
      // Set up SaaS mode (which has Billing in nav items)
      mockQueryClient.clear();
      mockQueryClient.setQueryData(["web-client-config"], { app_mode: "saas" });
      // Pre-select the team org in the query client and Zustand store
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_TEAM_ORG_ACME],
        currentOrgId: MOCK_TEAM_ORG_ACME.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: "2" });

      vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
        items: [MOCK_TEAM_ORG_ACME],
        currentOrgId: MOCK_TEAM_ORG_ACME.id,
      });
      vi.spyOn(organizationService, "getMe").mockResolvedValue({
        org_id: "2",
        user_id: "99",
        email: "me@test.com",
        role: "admin",
        permissions: MOCK_ROLE_PERMISSIONS.admin,
        llm_api_key: "**********",
        max_iterations: 20,
        llm_model: "gpt-4",
        llm_base_url: "https://api.openai.com",
        status: "active",
      });

      renderSettingsScreen();

      const navbar = await screen.findByTestId("settings-navbar");

      // Wait for orgs to load, then verify Billing is hidden for team orgs
      await waitFor(() => {
        expect(
          within(navbar).queryByText("Billing", { exact: false }),
        ).not.toBeInTheDocument();
      });
    });

    it("should not allow direct URL access to /settings/org when personal org is selected", async () => {
      // Set up orgs in query client so clientLoader can access them
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      // Use Zustand store instead of query client for selected org ID
      // This is the correct pattern - the query client key ["selected_organization"] is never set in production
      useSelectedOrganizationStore.setState({ organizationId: "1" });

      vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      vi.spyOn(organizationService, "getMe").mockResolvedValue({
        org_id: "1",
        user_id: "99",
        email: "me@test.com",
        role: "admin",
        permissions: MOCK_ROLE_PERMISSIONS.admin,
        llm_api_key: "**********",
        max_iterations: 20,
        llm_model: "gpt-4",
        llm_base_url: "https://api.openai.com",
        status: "active",
      });

      renderSettingsScreen("/settings/org");

      // Should redirect away from org settings for personal org
      await waitFor(() => {
        expect(
          screen.queryByTestId("organization-settings-screen"),
        ).not.toBeInTheDocument();
      });
    });

    it("should not allow direct URL access to /settings/org-members when personal org is selected", async () => {
      // Set up config and organizations in query client so clientLoader can access them
      mockQueryClient.setQueryData(["web-client-config"], { app_mode: "saas" });
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      // Use Zustand store for selected org ID
      useSelectedOrganizationStore.setState({ organizationId: "1" });

      // Mock getMe so getActiveOrganizationUser returns admin
      vi.spyOn(organizationService, "getMe").mockResolvedValue(
        createMockUser({ role: "admin", org_id: "1" }),
      );

      // Act: Call clientLoader directly with the REAL route path (as defined in routes.ts)
      const request = new Request("http://localhost/settings/org-members");
      // @ts-expect-error - test only needs request and params, not full loader args
      const result = await clientLoader({ request, params: {} });

      // Assert: Should redirect away from org-members settings for personal org
      expect(result).not.toBeNull();
      expect(result).toBeInstanceOf(Response);
      const response = result as Response;
      expect(response.status).toBe(302);
      expect(response.headers.get("Location")).toBe("/settings");
    });

    it("should allow a super admin direct URL access to /settings/org-members when personal org is selected and enable_integrated_idp is on", async () => {
      // Clear any cached super-admin status from a previous test in this file
      mockQueryClient.clear();
      // Set up config and organizations in query client so clientLoader can access them
      mockQueryClient.setQueryData(["web-client-config"], {
        app_mode: "saas",
        feature_flags: { enable_integrated_idp: true },
      });
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      // Use Zustand store for selected org ID
      useSelectedOrganizationStore.setState({ organizationId: "1" });

      // Mock getMe so getActiveOrganizationUser returns a plain member --
      // the super-admin bypass must grant access regardless of org role.
      vi.spyOn(organizationService, "getMe").mockResolvedValue(
        createMockUser({ role: "member", org_id: "1" }),
      );
      vi.mocked(adminService.getMySuperAdminStatus).mockResolvedValue(true);

      const request = new Request("http://localhost/settings/org-members");
      // @ts-expect-error - test only needs request and params, not full loader args
      const result = await clientLoader({ request, params: {} });

      // Assert: no redirect for a super admin, even on their personal org
      expect(result).not.toBeInstanceOf(Response);
    });

    it("should not allow a super admin direct URL access to /settings/org-members on a personal org when enable_integrated_idp is off", async () => {
      // Clear any cached super-admin status from a previous test in this file
      mockQueryClient.clear();
      // Set up config and organizations in query client so clientLoader can access them
      mockQueryClient.setQueryData(["web-client-config"], { app_mode: "saas" });
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: "1" });

      vi.spyOn(organizationService, "getMe").mockResolvedValue(
        createMockUser({ role: "member", org_id: "1" }),
      );
      vi.mocked(adminService.getMySuperAdminStatus).mockResolvedValue(true);

      const request = new Request("http://localhost/settings/org-members");
      // @ts-expect-error - test only needs request and params, not full loader args
      const result = await clientLoader({ request, params: {} });

      // Assert: without the flag, a super admin gets no new access -- same
      // redirect as any other member on a personal org (see the test above).
      expect(result).not.toBeNull();
      expect(result).toBeInstanceOf(Response);
      const response = result as Response;
      expect(response.status).toBe(302);
      expect(response.headers.get("Location")).toBe("/settings");
    });

    it("should not allow direct URL access to /settings/billing when team org is selected", async () => {
      // Set up orgs in query client so clientLoader can access them
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_TEAM_ORG_ACME],
        currentOrgId: MOCK_TEAM_ORG_ACME.id,
      });
      // Use Zustand store instead of query client for selected org ID
      useSelectedOrganizationStore.setState({ organizationId: "2" });

      vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
        items: [MOCK_TEAM_ORG_ACME],
        currentOrgId: MOCK_TEAM_ORG_ACME.id,
      });
      vi.spyOn(organizationService, "getMe").mockResolvedValue({
        org_id: "1",
        user_id: "99",
        email: "me@test.com",
        role: "admin",
        permissions: MOCK_ROLE_PERMISSIONS.admin,
        llm_api_key: "**********",
        max_iterations: 20,
        llm_model: "gpt-4",
        llm_base_url: "https://api.openai.com",
        status: "active",
      });

      renderSettingsScreen("/settings/billing");

      // Should redirect away from billing settings for team org
      await waitFor(() => {
        expect(
          screen.queryByTestId("billing-settings-screen"),
        ).not.toBeInTheDocument();
      });
    });

    const seedTeamOrgUser = (role: OrganizationMember["role"]) => {
      mockQueryClient.clear();
      mockQueryClient.setQueryData(["web-client-config"], { app_mode: "saas" });
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_TEAM_ORG_ACME],
        currentOrgId: MOCK_TEAM_ORG_ACME.id,
      });
      useSelectedOrganizationStore.setState({
        organizationId: MOCK_TEAM_ORG_ACME.id,
      });
      vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
        items: [MOCK_TEAM_ORG_ACME],
        currentOrgId: MOCK_TEAM_ORG_ACME.id,
      });
      vi.spyOn(organizationService, "getMe").mockResolvedValue(
        createMockUser({ role, org_id: MOCK_TEAM_ORG_ACME.id }),
      );
    };

    it("should show the Account settings header to an admin in a team org and keep User in the rail", async () => {
      // Arrange
      seedTeamOrgUser("admin");

      // Act
      renderSettingsScreen("/settings/user");

      // Assert
      const navbar = await screen.findByTestId("settings-navbar");
      await within(navbar).findByText("USER$ACCOUNT_SETTINGS");
      // User is a rail item, not an account-menu destination.
      expect(
        within(navbar).getByRole("link", { name: "User Settings" }),
      ).toBeInTheDocument();
      await userEvent.click(
        within(navbar).getByTestId("settings-nav-user-trigger"),
      );
      expect(
        within(navbar).queryByRole("menuitem", { name: "User Settings" }),
      ).not.toBeInTheDocument();
    });

    it("should not show the Account settings header to a member of a team org", async () => {
      // Arrange
      seedTeamOrgUser("member");

      // Act
      renderSettingsScreen("/settings/user");

      // Assert
      const navbar = await screen.findByTestId("settings-navbar");
      await within(navbar).findByText("Secrets");
      expect(
        within(navbar).queryByText("USER$ACCOUNT_SETTINGS"),
      ).not.toBeInTheDocument();
    });

    it("should list the org-default and personal pages together under the Settings header for an admin in a team org", async () => {
      // Arrange
      seedTeamOrgUser("admin");
      mockQueryClient.setQueryData(["web-client-config"], {
        app_mode: "saas",
        feature_flags: {
          enable_model_router: true,
          enable_agent_profiles_page: true,
        },
      });

      // Act
      renderSettingsScreen("/settings/user");

      // Assert
      const navbar = await screen.findByTestId("settings-navbar");
      const accountHeader = await within(navbar).findByText(
        "USER$ACCOUNT_SETTINGS",
      );
      const settingsHeader = within(navbar).getByText("Settings");
      const settingsGroup = within(navbar)
        .getAllByRole("link")
        .filter(
          (link) =>
            settingsHeader.compareDocumentPosition(link) &
              Node.DOCUMENT_POSITION_FOLLOWING &&
            link.compareDocumentPosition(accountHeader) &
              Node.DOCUMENT_POSITION_FOLLOWING,
        )
        .map((link) => link.getAttribute("href"));
      expect(settingsGroup).toEqual([
        "/settings/org-defaults",
        "/settings/org-defaults/model-router",
        "/settings/agents",
        "/settings/agent-context",
        "/settings/org-defaults/condenser",
        "/settings/org-defaults/verification",
        "/settings/api-keys",
        "/settings/secrets",
        "/settings/mcp",
        "/settings/skills",
        "/settings/integrations",
      ]);
    });
  });

  describe("enable_billing feature flag", () => {
    it("should show billing navigation item when enable_billing is true", async () => {
      // Arrange
      const getConfigSpy = vi.spyOn(OptionService, "getConfig");
      getConfigSpy.mockResolvedValue(
        createMockWebClientConfig({
          app_mode: "saas",
          feature_flags: {
            enable_billing: true, // When enable_billing is true, billing nav is shown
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

      mockQueryClient.clear();
      // Set up personal org (billing is only shown for personal orgs, not team orgs)
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: "1" });

      vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      vi.spyOn(organizationService, "getMe").mockResolvedValue({
        org_id: "1",
        user_id: "99",
        email: "me@test.com",
        role: "admin",
        permissions: MOCK_ROLE_PERMISSIONS.admin,
        llm_api_key: "**********",
        max_iterations: 20,
        llm_model: "gpt-4",
        llm_base_url: "https://api.openai.com",
        status: "active",
      });

      // Act
      renderSettingsScreen();

      // Assert
      const navbar = await screen.findByTestId("settings-navbar");
      await waitFor(() => {
        expect(
          within(navbar).getByText("Billing & Credits"),
        ).toBeInTheDocument();
      });

      getConfigSpy.mockRestore();
    });

    it("should hide billing navigation item when enable_billing is false", async () => {
      // Arrange
      const getConfigSpy = vi.spyOn(OptionService, "getConfig");
      getConfigSpy.mockResolvedValue(
        createMockWebClientConfig({
          app_mode: "saas",
          feature_flags: {
            enable_billing: false, // When enable_billing is false, billing nav is hidden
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

      mockQueryClient.clear();

      // Act
      renderSettingsScreen();

      // Assert
      const navbar = await screen.findByTestId("settings-navbar");
      expect(
        within(navbar).queryByText("Billing & Credits"),
      ).not.toBeInTheDocument();

      getConfigSpy.mockRestore();
    });
  });

  describe("clientLoader reads org ID from Zustand store", () => {
    beforeEach(() => {
      mockQueryClient.clear();
      useSelectedOrganizationStore.setState({ organizationId: null });
    });

    afterEach(() => {
      vi.restoreAllMocks();
    });

    it("should redirect away from /settings/org when personal org is selected in Zustand store", async () => {
      // Arrange: Set up config and organizations in query client
      mockQueryClient.setQueryData(["web-client-config"], { app_mode: "saas" });
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });

      // Set org ID ONLY in Zustand store (not in query client)
      // This tests that clientLoader reads from the correct source
      useSelectedOrganizationStore.setState({ organizationId: "1" });

      // Mock getMe so getActiveOrganizationUser returns admin
      vi.spyOn(organizationService, "getMe").mockResolvedValue(
        createMockUser({ role: "admin", org_id: "1" }),
      );

      // Act: Call clientLoader directly
      const request = new Request("http://localhost/settings/org");
      // @ts-expect-error - test only needs request and params, not full loader args
      const result = await clientLoader({ request, params: {} });

      // Assert: Should redirect away from org settings for personal org
      expect(result).not.toBeNull();
      // In React Router, redirect returns a Response object
      expect(result).toBeInstanceOf(Response);
      const response = result as Response;
      expect(response.status).toBe(302);
      expect(response.headers.get("Location")).toBe("/settings");
    });

    it("should redirect away from /settings/billing when team org is selected in Zustand store", async () => {
      // Arrange: Set up config and organizations in query client
      mockQueryClient.setQueryData(["web-client-config"], { app_mode: "saas" });
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_TEAM_ORG_ACME],
        currentOrgId: MOCK_TEAM_ORG_ACME.id,
      });

      // Set org ID ONLY in Zustand store (not in query client)
      useSelectedOrganizationStore.setState({ organizationId: "2" });

      // Mock getMe so getActiveOrganizationUser returns admin
      vi.spyOn(organizationService, "getMe").mockResolvedValue(
        createMockUser({ role: "admin", org_id: "2" }),
      );

      // Act: Call clientLoader directly
      const request = new Request("http://localhost/settings/billing");
      // @ts-expect-error - test only needs request and params, not full loader args
      const result = await clientLoader({ request, params: {} });

      // Assert: Should redirect away from billing settings for team org
      expect(result).not.toBeNull();
      expect(result).toBeInstanceOf(Response);
      const response = result as Response;
      expect(response.status).toBe(302);
      expect(response.headers.get("Location")).toBe("/settings/user");
    });
  });

  describe("Your Budget route access", () => {
    beforeEach(() => {
      mockQueryClient.clear();
      useSelectedOrganizationStore.setState({ organizationId: null });
    });

    afterEach(() => {
      vi.restoreAllMocks();
    });

    const selectOrg = (
      org: typeof MOCK_TEAM_ORG_ACME,
      role: OrganizationMember["role"],
    ) => {
      mockQueryClient.setQueryData(["organizations"], {
        items: [org],
        currentOrgId: org.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: org.id });
      vi.spyOn(organizationService, "getMe").mockResolvedValue(
        createMockUser({ role, org_id: org.id }),
      );
    };

    const openYourBudget = () => {
      const request = new Request("http://localhost/settings/your-budget");
      // @ts-expect-error - test only needs request and params, not full loader args
      return clientLoader({ request, params: {} });
    };

    it.each(["member", "admin", "owner"] as const)(
      "should let a %s open Your Budget in a team org",
      async (role) => {
        // Arrange
        mockQueryClient.setQueryData(["web-client-config"], {
          app_mode: "saas",
        });
        selectOrg(MOCK_TEAM_ORG_ACME, role);

        // Act
        const result = await openYourBudget();

        // Assert
        expect(result).not.toBeInstanceOf(Response);
      },
    );

    it("should redirect away from Your Budget in a personal workspace", async () => {
      // Arrange
      mockQueryClient.setQueryData(["web-client-config"], { app_mode: "saas" });
      selectOrg(MOCK_PERSONAL_ORG, "owner");

      // Act
      const result = await openYourBudget();

      // Assert
      expect(result).toBeInstanceOf(Response);
      expect((result as Response).headers.get("Location")).toBe("/settings");
    });

    it("should redirect away from Your Budget in OSS mode", async () => {
      // Arrange
      mockQueryClient.setQueryData(["web-client-config"], { app_mode: "oss" });
      selectOrg(MOCK_TEAM_ORG_ACME, "member");

      // Act
      const result = await openYourBudget();

      // Assert
      expect(result).toBeInstanceOf(Response);
      expect((result as Response).headers.get("Location")).toBe("/settings");
    });
  });

  describe("hide page feature flags", () => {
    beforeEach(() => {
      // Set up as personal org admin so billing is accessible
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: "1" });
      vi.spyOn(organizationService, "getMe").mockResolvedValue({
        org_id: "1",
        user_id: "99",
        email: "me@test.com",
        role: "admin",
        permissions: MOCK_ROLE_PERMISSIONS.admin,
        llm_api_key: "**********",
        max_iterations: 20,
        llm_model: "gpt-4",
        llm_base_url: "https://api.openai.com",
        status: "active",
      });
    });

    it("should hide users page in navbar when hide_users_page is true", async () => {
      const saasConfig = {
        app_mode: "saas",
        feature_flags: {
          enable_billing: true, // Enable billing so it's not hidden by isBillingHidden
          hide_llm_settings: false,
          enable_jira: false,
          enable_jira_dc: false,
          enable_linear: false,
          hide_users_page: true,
          hide_billing_page: false,
          hide_integrations_page: false,
        },
      };

      mockQueryClient.clear();
      mockQueryClient.setQueryData(["web-client-config"], saasConfig);
      // Set up personal org so billing is visible
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: "1" });
      // Pre-populate user data in cache so useMe() returns admin role immediately
      mockQueryClient.setQueryData(
        ["organizations", "1", "me"],
        createMockUser({ role: "admin", org_id: "1" }),
      );

      renderSettingsScreen();

      const navbar = await screen.findByTestId("settings-navbar");
      expect(
        within(navbar).queryByText("User", { exact: false }),
      ).not.toBeInTheDocument();
      // Other pages should still be visible
      expect(
        within(navbar).getByText("Integrations", { exact: false }),
      ).toBeInTheDocument();
      expect(
        within(navbar).getByText("Billing", { exact: false }),
      ).toBeInTheDocument();
    });

    it("should hide billing page in navbar when hide_billing_page is true", async () => {
      const saasConfig = {
        app_mode: "saas",
        feature_flags: {
          enable_billing: true,
          hide_llm_settings: false,
          enable_jira: false,
          enable_jira_dc: false,
          enable_linear: false,
          hide_users_page: false,
          hide_billing_page: true,
          hide_integrations_page: false,
        },
      };

      mockQueryClient.clear();
      mockQueryClient.setQueryData(["web-client-config"], saasConfig);
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: "1" });

      renderSettingsScreen();

      const navbar = await screen.findByTestId("settings-navbar");
      expect(
        within(navbar).queryByText("Billing", { exact: false }),
      ).not.toBeInTheDocument();
      expect(
        within(navbar).getByRole("link", { name: "Integrations" }),
      ).toBeInTheDocument();
      expect(
        within(navbar).getByRole("link", { name: "User Settings" }),
      ).toBeInTheDocument();
    });

    it("should hide integrations page in navbar when hide_integrations_page is true", async () => {
      const saasConfig = {
        app_mode: "saas",
        feature_flags: {
          enable_billing: true,
          hide_llm_settings: false,
          enable_jira: false,
          enable_jira_dc: false,
          enable_linear: false,
          hide_users_page: false,
          hide_billing_page: false,
          hide_integrations_page: true,
        },
      };

      mockQueryClient.clear();
      mockQueryClient.setQueryData(["web-client-config"], saasConfig);
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_PERSONAL_ORG],
        currentOrgId: MOCK_PERSONAL_ORG.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: "1" });
      // Pre-populate user data in cache so useMe() returns admin role immediately
      mockQueryClient.setQueryData(
        ["organizations", "1", "me"],
        createMockUser({ role: "admin", org_id: "1" }),
      );

      renderSettingsScreen();

      const navbar = await screen.findByTestId("settings-navbar");
      expect(
        within(navbar).queryByText("Integrations", { exact: false }),
      ).not.toBeInTheDocument();
      expect(
        within(navbar).getByText("Billing", { exact: false }),
      ).toBeInTheDocument();
      expect(
        within(navbar).getByRole("link", { name: "User Settings" }),
      ).toBeInTheDocument();
    });

    it("should hide multiple pages when multiple flags are true", async () => {
      const saasConfig = {
        app_mode: "saas",
        feature_flags: {
          enable_billing: false,
          hide_llm_settings: false,
          enable_jira: false,
          enable_jira_dc: false,
          enable_linear: false,
          hide_users_page: true,
          hide_billing_page: true,
          hide_integrations_page: true,
        },
      };

      mockQueryClient.clear();
      mockQueryClient.setQueryData(["web-client-config"], saasConfig);

      renderSettingsScreen();

      const navbar = await screen.findByTestId("settings-navbar");
      expect(
        within(navbar).queryByText("User", { exact: false }),
      ).not.toBeInTheDocument();
      expect(
        within(navbar).queryByText("Billing", { exact: false }),
      ).not.toBeInTheDocument();
      expect(
        within(navbar).queryByText("Integrations", { exact: false }),
      ).not.toBeInTheDocument();
      expect(
        within(navbar).getByText("LLM", { exact: false }),
      ).toBeInTheDocument();
      expect(
        within(navbar).getByRole("link", { name: "Application Settings" }),
      ).toBeInTheDocument();
    });

    it("should hide integrations page in OSS mode when hide_integrations_page is true", async () => {
      const ossConfig = {
        app_mode: "oss",
        feature_flags: {
          enable_billing: false,
          hide_llm_settings: false,
          enable_jira: false,
          enable_jira_dc: false,
          enable_linear: false,
          hide_users_page: false,
          hide_billing_page: false,
          hide_integrations_page: true,
        },
      };

      mockQueryClient.clear();
      mockQueryClient.setQueryData(["web-client-config"], ossConfig);

      renderSettingsScreen();

      const navbar = await screen.findByTestId("settings-navbar");
      expect(
        within(navbar).queryByText("Integrations", { exact: false }),
      ).not.toBeInTheDocument();
      // Other OSS pages should still be visible
      expect(
        within(navbar).getByText("LLM", { exact: false }),
      ).toBeInTheDocument();
      await userEvent.click(
        within(navbar).getByTestId("settings-nav-user-trigger"),
      );
      expect(
        within(navbar).getByRole("menuitem", { name: "Application Settings" }),
      ).toBeInTheDocument();
    });
  });

  describe("OrgWideSettingsBadge display", () => {
    const seedSaasOrgContext = (
      org: typeof MOCK_TEAM_ORG_ACME | typeof MOCK_PERSONAL_ORG,
      user: Partial<OrganizationMember>,
    ) => {
      mockQueryClient.clear();
      mockQueryClient.setQueryData(["web-client-config"], {
        app_mode: "saas",
        feature_flags: {
          enable_billing: true,
        },
      });
      mockQueryClient.setQueryData(["organizations"], {
        items: [org],
        currentOrgId: org.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: org.id });
      vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
        items: [org],
        currentOrgId: org.id,
      });
      vi.spyOn(organizationService, "getMe").mockResolvedValue(
        createMockUser({ ...user, org_id: org.id }),
      );
    };

    beforeEach(() => {
      mockQueryClient.clear();
    });

    afterEach(() => {
      vi.restoreAllMocks();
    });

    it.each([
      "/settings/org-defaults",
      "/settings/org-defaults/condenser",
      "/settings/org-defaults/verification",
      "/settings/budgets",
      "/settings/credits",
    ])(
      "renders the org-wide settings bar at the top of %s for an admin in a team org in SaaS mode",
      async (path) => {
        seedSaasOrgContext(MOCK_TEAM_ORG_ACME, { role: "admin" });

        renderSettingsScreen(path);

        const badge = await screen.findByTestId("org-wide-settings-badge");
        expect(badge).toBeInTheDocument();
        // The variant comes from /me permissions, so wait for /me to load.
        await waitFor(() => {
          expect(badge).toHaveTextContent(
            "This setting affects the whole organization",
          );
        });
      },
    );

    it.each([
      "/settings/org-defaults",
      "/settings/org-defaults/condenser",
      "/settings/org-defaults/verification",
    ])(
      "renders the managed-by-admin badge on %s for a member of a team org (read-only view)",
      async (path) => {
        seedSaasOrgContext(MOCK_TEAM_ORG_ACME, { role: "member" });

        renderSettingsScreen(path);

        const badge = await screen.findByTestId("org-wide-settings-badge");
        await waitFor(() => {
          expect(badge).toHaveTextContent(
            "This setting is managed by your organization administrator",
          );
        });
      },
    );

    it("renders the managed-by-admin badge when /me lacks edit_org_settings, whatever the role", async () => {
      seedSaasOrgContext(MOCK_TEAM_ORG_ACME, {
        role: "service_account" as OrganizationMember["role"],
        permissions: ["view_llm_settings"],
      });

      renderSettingsScreen("/settings/org-defaults");

      const badge = await screen.findByTestId("org-wide-settings-badge");
      await waitFor(() => {
        expect(organizationService.getMe).toHaveBeenCalled();
        expect(badge).toHaveTextContent(
          "This setting is managed by your organization administrator",
        );
      });
    });

    it("does not render the badge on /settings/org-defaults when the selected organization is a personal org", async () => {
      seedSaasOrgContext(MOCK_PERSONAL_ORG, { role: "admin" });

      renderSettingsScreen("/settings/org-defaults");

      await screen.findByTestId("org-default-llm-settings-screen");
      expect(
        screen.queryByTestId("org-wide-settings-badge"),
      ).not.toBeInTheDocument();
    });

    it.each(["/settings/condenser", "/settings/verification"])(
      "does not render the badge on %s (personal-workspace-only route)",
      async (path) => {
        seedSaasOrgContext(MOCK_TEAM_ORG_ACME, { role: "admin" });

        renderSettingsScreen(path);

        await screen.findByTestId(
          path === "/settings/condenser"
            ? "condenser-settings-screen"
            : "verification-settings-screen",
        );
        expect(
          screen.queryByTestId("org-wide-settings-badge"),
        ).not.toBeInTheDocument();
      },
    );
  });
});

describe("getFirstAvailablePath", () => {
  const baseFeatureFlags: WebClientFeatureFlags = {
    enable_billing: false,
    hide_llm_settings: false,
    enable_jira: false,
    enable_jira_dc: false,
    enable_linear: false,
    hide_users_page: false,
    hide_billing_page: false,
    hide_integrations_page: false,
  };

  describe("SaaS mode", () => {
    it("should return /settings/user when no pages are hidden", () => {
      const result = getFirstAvailablePath(true, baseFeatureFlags);
      expect(result).toBe("/settings/user");
    });

    it("should return /settings/integrations when users page is hidden", () => {
      const flags = { ...baseFeatureFlags, hide_users_page: true };
      const result = getFirstAvailablePath(true, flags);
      expect(result).toBe("/settings/integrations");
    });

    it("should return /settings/app when users and integrations are hidden", () => {
      const flags = {
        ...baseFeatureFlags,
        hide_users_page: true,
        hide_integrations_page: true,
      };
      const result = getFirstAvailablePath(true, flags);
      expect(result).toBe("/settings/app");
    });

    it("should return /settings/app when users, integrations, and LLM settings are hidden", () => {
      const flags = {
        ...baseFeatureFlags,
        hide_users_page: true,
        hide_integrations_page: true,
        hide_llm_settings: true,
      };
      const result = getFirstAvailablePath(true, flags);
      expect(result).toBe("/settings/app");
    });

    it("should return /settings/app when users, integrations, LLM, and billing are hidden", () => {
      const flags = {
        ...baseFeatureFlags,
        hide_users_page: true,
        hide_integrations_page: true,
        hide_llm_settings: true,
        hide_billing_page: true,
      };
      // /settings/app is never hidden, so it should return that
      const result = getFirstAvailablePath(true, flags);
      expect(result).toBe("/settings/app");
    });

    it("should handle undefined feature flags", () => {
      const result = getFirstAvailablePath(true, undefined);
      expect(result).toBe("/settings/user");
    });
  });

  describe("OSS mode", () => {
    it("should return /settings when no pages are hidden", () => {
      const result = getFirstAvailablePath(false, baseFeatureFlags);
      expect(result).toBe("/settings");
    });

    it("should return /settings/mcp when LLM settings is hidden", () => {
      const flags = { ...baseFeatureFlags, hide_llm_settings: true };
      const result = getFirstAvailablePath(false, flags);
      expect(result).toBe("/settings/mcp");
    });

    it("should return /settings/mcp when LLM settings and integrations are hidden", () => {
      const flags = {
        ...baseFeatureFlags,
        hide_llm_settings: true,
        hide_integrations_page: true,
      };
      const result = getFirstAvailablePath(false, flags);
      expect(result).toBe("/settings/mcp");
    });

    it("should handle undefined feature flags", () => {
      const result = getFirstAvailablePath(false, undefined);
      expect(result).toBe("/settings");
    });
  });
});

describe("clientLoader redirect behavior", () => {
  const createMockRequest = (pathname: string) => ({
    request: new Request(`http://localhost${pathname}`),
  });

  beforeEach(() => {
    mockQueryClient.clear();
  });

  it("should redirect from /settings/user to first available page when hide_users_page is true", async () => {
    const config = {
      app_mode: "saas",
      feature_flags: {
        enable_billing: false,
        hide_llm_settings: false,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: true,
        hide_billing_page: false,
        hide_integrations_page: false,
      },
    };
    mockQueryClient.setQueryData(["web-client-config"], config);

    const result = (await clientLoader(
      createMockRequest("/settings/user") as any,
    )) as Response;

    expect(result).toBeDefined();
    expect(result.status).toBe(302);
    expect(result.headers.get("Location")).toBe("/settings/integrations");
  });

  it("should redirect from /settings/billing to first available page when hide_billing_page is true", async () => {
    const config = {
      app_mode: "saas",
      feature_flags: {
        enable_billing: false,
        hide_llm_settings: false,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: false,
        hide_billing_page: true,
        hide_integrations_page: false,
      },
    };
    mockQueryClient.setQueryData(["web-client-config"], config);

    const result = (await clientLoader(
      createMockRequest("/settings/billing") as any,
    )) as Response;

    expect(result).toBeDefined();
    expect(result.status).toBe(302);
    expect(result.headers.get("Location")).toBe("/settings/user");
  });

  it("should redirect from /settings/integrations to first available page when hide_integrations_page is true", async () => {
    const config = {
      app_mode: "saas",
      feature_flags: {
        enable_billing: false,
        hide_llm_settings: false,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: false,
        hide_billing_page: false,
        hide_integrations_page: true,
      },
    };
    mockQueryClient.setQueryData(["web-client-config"], config);

    const result = (await clientLoader(
      createMockRequest("/settings/integrations") as any,
    )) as Response;

    expect(result).toBeDefined();
    expect(result.status).toBe(302);
    expect(result.headers.get("Location")).toBe("/settings/user");
  });

  it("should redirect from /settings to /settings/app when LLM, users, and integrations are all hidden", async () => {
    const config = {
      app_mode: "saas",
      feature_flags: {
        enable_billing: false,
        hide_llm_settings: true,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: true,
        hide_billing_page: false,
        hide_integrations_page: true,
      },
    };
    mockQueryClient.setQueryData(["web-client-config"], config);

    const result = (await clientLoader(
      createMockRequest("/settings") as any,
    )) as Response;

    expect(result).toBeDefined();
    expect(result.status).toBe(302);
    expect(result.headers.get("Location")).toBe("/settings/app");
  });

  it("should redirect from /settings to /settings/mcp in OSS mode when LLM settings is hidden", async () => {
    const config = {
      app_mode: "oss",
      feature_flags: {
        enable_billing: false,
        hide_llm_settings: true,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: false,
        hide_billing_page: false,
        hide_integrations_page: false,
      },
    };
    mockQueryClient.setQueryData(["web-client-config"], config);

    const result = (await clientLoader(
      createMockRequest("/settings") as any,
    )) as Response;

    expect(result).toBeDefined();
    expect(result.status).toBe(302);
    expect(result.headers.get("Location")).toBe("/settings/mcp");
  });

  it("should redirect non-admins away from /settings/budgets", async () => {
    const config = {
      app_mode: "saas",
      feature_flags: {
        enable_billing: false,
        hide_llm_settings: false,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: false,
        hide_billing_page: false,
        hide_integrations_page: false,
      },
    };
    mockQueryClient.setQueryData(["web-client-config"], config);
    mockQueryClient.setQueryData(["organizations"], {
      items: [MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });
    useSelectedOrganizationStore.setState({ organizationId: "2" });

    vi.spyOn(organizationService, "getMe").mockResolvedValue({
      org_id: "2",
      user_id: "99",
      email: "member@test.com",
      role: "member",
      permissions: MOCK_ROLE_PERMISSIONS.member,
      llm_api_key: "**********",
      max_iterations: 20,
      llm_model: "gpt-4",
      llm_base_url: "https://api.openai.com",
      status: "active",
    });

    const result = (await clientLoader(
      createMockRequest("/settings/budgets") as any,
    )) as Response;

    expect(result).toBeDefined();
    expect(result.status).toBe(302);
    expect(result.headers.get("Location")).toBe("/settings");
  });

  // enterprise#1876 -- the Conversation limits pages are flag-gated, so a URL
  // typed by hand must not reach them while the flag is off.
  it.each([
    "/settings/conversation-limits",
    "/settings/org-defaults/conversation-limits",
  ])(
    "should redirect away from %s when enable_conversation_limits_page is off",
    async (pathname) => {
      mockQueryClient.setQueryData(
        ["web-client-config"],
        createMockWebClientConfig({
          app_mode: "saas",
          feature_flags: {
            enable_billing: false,
            hide_llm_settings: false,
            enable_jira: false,
            enable_jira_dc: false,
            enable_linear: false,
            hide_users_page: false,
            hide_billing_page: false,
            hide_integrations_page: false,
            enable_conversation_limits_page: false,
          },
        }),
      );

      const result = (await clientLoader(
        createMockRequest(pathname) as any,
      )) as Response;

      expect(result).toBeDefined();
      expect(result.status).toBe(302);
      expect(result.headers.get("Location")).toBe("/settings/user");
    },
  );

  it("should not redirect away from the personal page when the flag is on", async () => {
    mockQueryClient.setQueryData(
      ["web-client-config"],
      createMockWebClientConfig({
        app_mode: "saas",
        feature_flags: {
          enable_billing: false,
          hide_llm_settings: false,
          enable_jira: false,
          enable_jira_dc: false,
          enable_linear: false,
          hide_users_page: false,
          hide_billing_page: false,
          hide_integrations_page: false,
          enable_conversation_limits_page: true,
        },
      }),
    );

    const result = await clientLoader(
      createMockRequest("/settings/conversation-limits") as any,
    );

    expect(result).toEqual({});
  });

  describe("permissions from /me", () => {
    // Seeds a SaaS team org and a /me with the given role and permissions.
    const seedTeamOrgMe = (
      role: OrganizationMember["role"],
      permissions?: string[],
    ) => {
      mockQueryClient.setQueryData(
        ["web-client-config"],
        createMockWebClientConfig({ app_mode: "saas" }),
      );
      mockQueryClient.setQueryData(["organizations"], {
        items: [MOCK_TEAM_ORG_ACME],
        currentOrgId: MOCK_TEAM_ORG_ACME.id,
      });
      useSelectedOrganizationStore.setState({ organizationId: "2" });
      vi.spyOn(organizationService, "getMe").mockResolvedValue({
        org_id: "2",
        user_id: "99",
        email: "me@test.com",
        role,
        permissions,
        llm_api_key: "**********",
        max_iterations: 20,
        llm_model: "gpt-4",
        llm_base_url: "https://api.openai.com",
        status: "active",
      });
    };

    it("does not throw for an unknown role", async () => {
      seedTeamOrgMe("service_account" as OrganizationMember["role"], []);

      for (const path of [
        "/settings/billing",
        "/settings/org",
        "/settings/org-members",
        "/settings/budgets",
      ]) {
        const result = (await clientLoader(
          createMockRequest(path) as any,
        )) as Response;
        expect(result.status).toBe(302);
      }
    });

    it("uses permissions, not role, for admin-only pages", async () => {
      // A member whose /me grants view_org_conversations (e.g. a super
      // admin who is an org member) but not edit_org_settings.
      seedTeamOrgMe("member", ["view_org_conversations"]);

      const usage = await clientLoader(
        createMockRequest("/settings/usage-monitoring") as any,
      );
      const budgets = (await clientLoader(
        createMockRequest("/settings/budgets") as any,
      )) as Response;

      expect(usage).toEqual({});
      expect(budgets.status).toBe(302);
      expect(budgets.headers.get("Location")).toBe("/settings");
    });

    it("lets a member whose /me grants invite_user_to_organization open org members", async () => {
      seedTeamOrgMe("member", ["invite_user_to_organization"]);

      const result = await clientLoader(
        createMockRequest("/settings/org-members") as any,
      );

      expect(result).toEqual({});
    });

    // enterprise#1876 -- the org default is an org-admin surface; every
    // member sets the same field for themselves on the personal page.
    const seedConversationLimitsFlag = () =>
      mockQueryClient.setQueryData(
        ["web-client-config"],
        createMockWebClientConfig({
          app_mode: "saas",
          feature_flags: {
            enable_billing: false,
            hide_llm_settings: false,
            enable_jira: false,
            enable_jira_dc: false,
            enable_linear: false,
            hide_users_page: false,
            hide_billing_page: false,
            hide_integrations_page: false,
            enable_conversation_limits_page: true,
          },
        }),
      );

    it("lets an org admin open the org Conversation limits page", async () => {
      seedTeamOrgMe("admin", ["edit_org_settings"]);
      seedConversationLimitsFlag();

      const result = await clientLoader(
        createMockRequest("/settings/org-defaults/conversation-limits") as any,
      );

      expect(result).toEqual({});
    });

    it("sends a member away from the org Conversation limits page", async () => {
      seedTeamOrgMe("member", ["view_llm_settings"]);
      seedConversationLimitsFlag();

      const result = (await clientLoader(
        createMockRequest("/settings/org-defaults/conversation-limits") as any,
      )) as Response;

      expect(result.status).toBe(302);
      expect(result.headers.get("Location")).toBe("/settings");
    });
  });

  it("should not redirect when accessing a non-hidden page", async () => {
    const config = {
      app_mode: "saas",
      feature_flags: {
        enable_billing: false,
        hide_llm_settings: false,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: true,
        hide_billing_page: true,
        hide_integrations_page: true,
      },
    };
    mockQueryClient.setQueryData(["web-client-config"], config);

    // /settings/app is never hidden
    const result = await clientLoader(
      createMockRequest("/settings/app") as any,
    );

    expect(result).toEqual({});
  });

  it("should redirect from /settings/integrations in OSS mode when hide_integrations_page is true", async () => {
    const config = {
      app_mode: "oss",
      feature_flags: {
        enable_billing: false,
        hide_llm_settings: false,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: false,
        hide_billing_page: false,
        hide_integrations_page: true,
      },
    };
    mockQueryClient.setQueryData(["web-client-config"], config);

    const result = (await clientLoader(
      createMockRequest("/settings/integrations") as any,
    )) as Response;

    expect(result).toBeDefined();
    expect(result.status).toBe(302);
    // In OSS mode, first available is /settings (LLM)
    expect(result.headers.get("Location")).toBe("/settings");
  });
});

describe("clientLoader ?org= deep link", () => {
  const seedConfig = (appMode: "saas" | "oss") => {
    mockQueryClient.setQueryData(["web-client-config"], {
      app_mode: appMode,
      feature_flags: {
        enable_billing: false,
        hide_llm_settings: false,
        enable_jira: false,
        enable_jira_dc: false,
        enable_linear: false,
        hide_users_page: false,
        hide_billing_page: false,
        hide_integrations_page: false,
      },
    });
  };

  beforeEach(() => {
    mockQueryClient.clear();
    useSelectedOrganizationStore.setState({ organizationId: null });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("switches to the requested org and redirects to the same page without the param", async () => {
    // Arrange: the cloud's current org is the personal workspace
    seedConfig("saas");
    mockQueryClient.setQueryData(["organizations"], {
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_PERSONAL_ORG.id,
    });
    const switchSpy = vi
      .spyOn(organizationService, "switchOrganization")
      .mockResolvedValue(MOCK_TEAM_ORG_ACME);

    // Act: open settings deep-linked to the team org
    const request = new Request(
      `http://localhost/settings?org=${MOCK_TEAM_ORG_ACME.id}`,
    );
    // @ts-expect-error - test only needs request and params, not full loader args
    const result = (await clientLoader({ request, params: {} })) as Response;

    // Assert: org switched locally and server-side, param stripped
    expect(switchSpy).toHaveBeenCalledWith({ orgId: MOCK_TEAM_ORG_ACME.id });
    expect(useSelectedOrganizationStore.getState().organizationId).toBe(
      MOCK_TEAM_ORG_ACME.id,
    );
    expect(result.status).toBe(302);
    expect(result.headers.get("Location")).toBe("/settings");
  });

  it("replaces the history entry when stripping the param so Back returns to the referrer", async () => {
    // Arrange: the requested org is already current, so only the param is stripped
    seedConfig("saas");
    mockQueryClient.setQueryData(["organizations"], {
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });

    // Act: enter settings from agent-canvas with the org deep link
    const request = new Request(
      `http://localhost/settings?org=${MOCK_TEAM_ORG_ACME.id}`,
    );
    // @ts-expect-error - test only needs request and params, not full loader args
    const result = (await clientLoader({ request, params: {} })) as Response;

    // Assert: a replacing redirect, so the pre-switch URL is not left in history
    expect(result.status).toBe(302);
    expect(result.headers.get("Location")).toBe("/settings");
    expect(result.headers.get("X-Remix-Replace")).toBe("true");
  });

  it("keeps the param and does not redirect when organizations cannot be fetched", async () => {
    // Arrange: e.g. no cloud session yet, so the org list request fails
    seedConfig("saas");
    vi.spyOn(organizationService, "getOrganizations").mockRejectedValue(
      new Error("Unauthorized"),
    );
    const switchSpy = vi.spyOn(organizationService, "switchOrganization");

    // Act
    const request = new Request(
      `http://localhost/settings?org=${MOCK_TEAM_ORG_ACME.id}`,
    );
    // @ts-expect-error - test only needs request and params, not full loader args
    const result = await clientLoader({ request, params: {} });

    // Assert: nothing switched; the page renders so the login redirect can
    // carry the param in returnTo
    expect(switchSpy).not.toHaveBeenCalled();
    expect(result).toEqual({});
  });

  it("ignores the param in OSS mode", async () => {
    // Arrange
    seedConfig("oss");
    const getOrganizationsSpy = vi.spyOn(
      organizationService,
      "getOrganizations",
    );
    const switchSpy = vi.spyOn(organizationService, "switchOrganization");

    // Act
    const request = new Request(
      `http://localhost/settings?org=${MOCK_TEAM_ORG_ACME.id}`,
    );
    // @ts-expect-error - test only needs request and params, not full loader args
    const result = await clientLoader({ request, params: {} });

    // Assert
    expect(getOrganizationsSpy).not.toHaveBeenCalled();
    expect(switchSpy).not.toHaveBeenCalled();
    expect(result).toEqual({});
  });
});
