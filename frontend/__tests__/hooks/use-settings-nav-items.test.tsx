import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { SAAS_NAV_ITEMS, OSS_NAV_ITEMS } from "#/constants/settings-nav";
import OptionService from "#/api/option-service/option-service.api";
import {
  useSettingsNavItems,
  SettingsNavRenderedItem,
  filterSettingsNavForSidebar,
  getSettingsUserMenuItems,
} from "#/hooks/use-settings-nav-items";
import { WebClientFeatureFlags } from "#/api/option-service/option.types";
import { externalAgentsService } from "#/api/organization-service/external-agents.api";
import { organizationService } from "#/api/organization-service/organization-service.api";
import { I18nKey } from "#/i18n/declaration";
import { MOCK_ROLE_PERMISSIONS } from "#/mocks/org-handlers";
import { OrganizationUserRole } from "#/types/org";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";

const findItemByPath = (
  items: SettingsNavRenderedItem[],
  path: string,
): SettingsNavRenderedItem | undefined =>
  items.find((item) => item.type === "item" && item.item.to === path);

const getNavItems = (items: SettingsNavRenderedItem[]) =>
  items.filter((item) => item.type === "item");

const mockOrgTypeAndAccess = vi.hoisted(() => ({
  isPersonalOrg: false,
  isTeamOrg: false,
  organizationId: null as string | null,
  selectedOrg: null,
  canViewOrgRoutes: false,
}));

vi.mock("#/hooks/use-org-type-and-access", () => ({
  useOrgTypeAndAccess: () => mockOrgTypeAndAccess,
}));

const mockMe = vi.hoisted(() => ({
  data: null as
    | {
        role: string;
        permissions?: string[];
      }
    | null
    | undefined,
}));

vi.mock("#/hooks/query/use-me", () => ({
  useMe: () => mockMe,
}));

const mockIsSuperAdmin = vi.hoisted(() => ({
  data: false as boolean | undefined,
}));

vi.mock("#/hooks/query/use-is-super-admin", () => ({
  useIsSuperAdmin: () => mockIsSuperAdmin,
}));

const mockQuotaStatus = vi.hoisted(() => ({
  data: { daily_limit: 100 } as { daily_limit: number | null } | undefined,
}));

vi.mock("#/hooks/query/use-quota-status", () => ({
  useQuotaStatus: () => mockQuotaStatus,
}));

const queryClient = new QueryClient();
const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);

const mockConfig = (
  appMode: "saas" | "oss",
  hideLlmSettings = false,
  enableBilling = true,
) => {
  vi.spyOn(OptionService, "getConfig").mockResolvedValue({
    app_mode: appMode,
    feature_flags: {
      hide_llm_settings: hideLlmSettings,
      enable_billing: enableBilling,
      enable_jira: false,
      enable_jira_dc: false,
      enable_linear: false,
    },
  } as Awaited<ReturnType<typeof OptionService.getConfig>>);
};

vi.mock("react-router", () => ({
  useRevalidator: () => ({ revalidate: vi.fn() }),
}));

const mockConfigWithFeatureFlags = (
  appMode: "saas" | "oss",
  featureFlags: Partial<WebClientFeatureFlags>,
) => {
  vi.spyOn(OptionService, "getConfig").mockResolvedValue({
    app_mode: appMode,
    feature_flags: {
      enable_billing: true, // Enable billing by default so it's not hidden
      hide_llm_settings: false,
      enable_jira: false,
      enable_jira_dc: false,
      enable_linear: false,
      hide_users_page: false,
      hide_billing_page: false,
      hide_integrations_page: false,
      ...featureFlags,
    },
  } as Awaited<ReturnType<typeof OptionService.getConfig>>);
};

describe("useSettingsNavItems", () => {
  beforeEach(() => {
    queryClient.clear();
    vi.restoreAllMocks();
    mockOrgTypeAndAccess.isPersonalOrg = false;
    mockOrgTypeAndAccess.isTeamOrg = false;
    mockOrgTypeAndAccess.organizationId = null;
    mockOrgTypeAndAccess.selectedOrg = null;
    mockOrgTypeAndAccess.canViewOrgRoutes = false;
    useSelectedOrganizationStore.setState({ organizationId: null });
    mockMe.data = null;
    mockIsSuperAdmin.data = false;
    mockQuotaStatus.data = { daily_limit: 100 };
  });

  it("should show quota route when a daily limit is configured", async () => {
    mockConfig("saas");
    mockMe.data = { role: "member", permissions: MOCK_ROLE_PERMISSIONS.member };
    mockQuotaStatus.data = { daily_limit: 100 };

    const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

    await waitFor(() => {
      expect(findItemByPath(result.current, "/settings/quota")).toBeDefined();
    });
  });

  it("should hide quota route when the daily limit is unlimited", async () => {
    mockConfig("saas");
    mockMe.data = { role: "member", permissions: MOCK_ROLE_PERMISSIONS.member };
    mockQuotaStatus.data = { daily_limit: null };

    const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

    await waitFor(() => {
      expect(findItemByPath(result.current, "/settings/quota")).toBeUndefined();
    });
  });

  it("should return SAAS_NAV_ITEMS minus billing/org/org-members when userRole is 'member'", async () => {
    mockConfig("saas");
    mockMe.data = { role: "member", permissions: MOCK_ROLE_PERMISSIONS.member };
    mockOrgTypeAndAccess.organizationId = "org-1";

    const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

    await waitFor(() => {
      // Members should not see billing, credits, org, or org-members routes
      expect(
        findItemByPath(result.current, "/settings/billing"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/credits"),
      ).toBeUndefined();
      expect(findItemByPath(result.current, "/settings/org")).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeUndefined();
      // Personal LLM/Condenser/Verification routes are hidden in SaaS;
      // members see the org-defaults equivalents (read-only on the page itself).
      expect(findItemByPath(result.current, "/settings")).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/org-defaults"),
      ).toBeDefined();
      expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
    });
  });

  it("does not put Super Admin pages in Settings nav", async () => {
    mockConfig("saas");
    mockOrgTypeAndAccess.isTeamOrg = true;
    mockOrgTypeAndAccess.organizationId = "org-123";
    mockMe.data = {
      role: "owner",
      permissions: [
        ...MOCK_ROLE_PERMISSIONS.owner,
        "create_organization",
        "provision_user",
        "manage_super_admins",
      ],
    };

    const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

    await waitFor(() => {
      expect(findItemByPath(result.current, "/settings/org")).toBeDefined();
    });

    expect(findItemByPath(result.current, "/super-admin")).toBeUndefined();
    expect(
      result.current.some(
        (item) =>
          item.type === "item" && item.item.to.startsWith("/super-admin"),
      ),
    ).toBe(false);
    expect(
      result.current.some(
        (item) =>
          item.type === "header" && String(item.text).includes("SUPER_ADMIN"),
      ),
    ).toBe(false);
  });

  it("should return OSS_NAV_ITEMS when app_mode is 'oss'", async () => {
    mockConfig("oss");
    mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };
    const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

    await waitFor(() => {
      // OSS mode should return items matching OSS_NAV_ITEMS paths,
      // minus any items hidden behind a feature flag that's off by default.
      const navItems = getNavItems(result.current);
      const ossPaths = OSS_NAV_ITEMS.map((item) => item.to);
      const resultPaths = navItems.map((item) =>
        item.type === "item" ? item.item.to : null,
      );
      expect(resultPaths).toEqual(ossPaths);
    });
  });

  it("should filter out '/settings' item when hide_llm_settings feature flag is enabled", async () => {
    mockConfig("saas", true);
    mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };
    mockOrgTypeAndAccess.organizationId = "org-1";
    const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

    await waitFor(() => {
      expect(findItemByPath(result.current, "/settings")).toBeUndefined();
    });
  });

  describe("org-type and role-based filtering", () => {
    it("should include org routes by default for team org admin", async () => {
      mockConfigWithFeatureFlags("saas", { enable_service_accounts: true });
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      // Wait for config to load (check that any SAAS item is present)
      await waitFor(() => {
        expect(result.current.length).toBeGreaterThan(0);
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      // Org routes should be included for team org admin
      expect(findItemByPath(result.current, "/settings/org")).toBeDefined();
      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeDefined();
      expect(findItemByPath(result.current, "/settings/credits")).toBeDefined();
      expect(
        findItemByPath(result.current, "/settings/usage-monitoring"),
      ).toBeDefined();
      expect(findItemByPath(result.current, "/settings/budgets")).toBeDefined();

      const orgItems = result.current
        .filter(
          (item): item is Extract<SettingsNavRenderedItem, { type: "item" }> =>
            item.type === "item" && item.item.section === "org",
        )
        .map((item) => ({ to: item.item.to, text: item.item.text }));
      expect(orgItems).toEqual([
        {
          to: "/settings/usage-monitoring",
          text: "SETTINGS$NAV_ADMIN_DASHBOARD",
        },
        { to: "/settings/org", text: "SETTINGS$NAV_ORGANIZATION" },
        { to: "/settings/org-members", text: "SETTINGS$NAV_ORG_MEMBERS" },
        {
          to: "/settings/service-accounts",
          text: "SETTINGS$NAV_SERVICE_ACCOUNTS",
        },
        { to: "/settings/budgets", text: "SETTINGS$NAV_BUDGETS" },
        { to: "/settings/credits", text: "SETTINGS$NAV_CREDITS" },
      ]);
    });

    it("should hide org routes when isPersonalOrg is true", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isPersonalOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      // Wait for config to load (check that any SAAS item is present)
      await waitFor(() => {
        expect(result.current.length).toBeGreaterThan(0);
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      // Org routes should be filtered out for personal orgs
      expect(findItemByPath(result.current, "/settings/org")).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/usage-monitoring"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/budgets"),
      ).toBeUndefined();
    });

    it("hides service accounts while enable_service_accounts is off", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "owner", permissions: MOCK_ROLE_PERMISSIONS.owner };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/org-members"),
        ).toBeDefined();
      });
      expect(
        findItemByPath(result.current, "/settings/service-accounts"),
      ).toBeUndefined();
    });

    it("shows service accounts only with manage_service_accounts in a team org", async () => {
      mockConfigWithFeatureFlags("saas", { enable_service_accounts: true });
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "owner", permissions: MOCK_ROLE_PERMISSIONS.owner };

      const { result, rerender } = renderHook(() => useSettingsNavItems(), {
        wrapper,
      });

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/service-accounts"),
        ).toBeDefined();
      });

      mockMe.data = {
        role: "owner",
        permissions: MOCK_ROLE_PERMISSIONS.owner.filter(
          (permission) => permission !== "manage_service_accounts",
        ),
      };
      rerender();

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/service-accounts"),
        ).toBeUndefined();
      });
      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeDefined();
    });

    it("shows sandbox access only with edit_org_settings in a team org", async () => {
      mockConfigWithFeatureFlags("saas", { enable_org_sandbox_specs: true });
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };

      const { result, rerender } = renderHook(() => useSettingsNavItems(), {
        wrapper,
      });

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/sandbox-access"),
        ).toBeDefined();
      });

      mockMe.data = {
        role: "member",
        permissions: MOCK_ROLE_PERMISSIONS.member,
      };
      rerender();

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/sandbox-access"),
        ).toBeUndefined();
      });
    });

    it.each([
      { flag: true, role: "admin", org: "team", expected: true },
      { flag: false, role: "admin", org: "team", expected: false },
      { flag: true, role: "member", org: "team", expected: false },
      { flag: true, role: "admin", org: "personal", expected: false },
    ])(
      "shows External Agents (flag $flag, $role, $org org): $expected",
      async ({ flag, role, org, expected }) => {
        mockConfigWithFeatureFlags("saas", { enable_external_mcp: flag });
        mockOrgTypeAndAccess.isTeamOrg = org === "team";
        mockOrgTypeAndAccess.isPersonalOrg = org === "personal";
        mockOrgTypeAndAccess.organizationId = "org-123";
        mockMe.data = {
          role,
          permissions:
            MOCK_ROLE_PERMISSIONS[role as keyof typeof MOCK_ROLE_PERMISSIONS],
        };
        vi.spyOn(externalAgentsService, "get").mockResolvedValue({
          enabled: true,
          clients: ["codex"],
          mcp_url: "https://app.example.com/external-mcp/mcp",
        });

        const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

        await waitFor(() => {
          expect(
            findItemByPath(result.current, "/settings/external-agents") !==
              undefined,
          ).toBe(expected);
        });
      },
    );

    it.each([
      { enabled: true, shown: true },
      { enabled: false, shown: false },
    ])(
      "shows Connect agents only when the org allows it ($enabled)",
      async ({ enabled, shown }) => {
        mockConfigWithFeatureFlags("saas", { enable_external_mcp: true });
        mockOrgTypeAndAccess.isTeamOrg = true;
        mockOrgTypeAndAccess.organizationId = "org-123";
        useSelectedOrganizationStore.setState({ organizationId: "org-123" });
        mockMe.data = {
          role: "member",
          permissions: MOCK_ROLE_PERMISSIONS.member,
        };
        vi.spyOn(externalAgentsService, "get").mockResolvedValue({
          enabled,
          clients: ["codex"],
          mcp_url: "https://app.example.com/external-mcp/mcp",
        });

        const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

        await waitFor(() => {
          expect(
            findItemByPath(result.current, "/settings/connect-agents") !==
              undefined,
          ).toBe(shown);
        });
        expect(
          findItemByPath(result.current, "/settings/external-agents"),
        ).toBeUndefined();
      },
    );

    it("never asks about external agents while the instance switch is off", async () => {
      mockConfigWithFeatureFlags("saas", { enable_external_mcp: false });
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      useSelectedOrganizationStore.setState({ organizationId: "org-123" });
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };
      const get = vi.spyOn(externalAgentsService, "get");

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() =>
        expect(
          findItemByPath(result.current, "/settings/sandbox-access") ??
            getNavItems(result.current)[0],
        ).toBeDefined(),
      );
      expect(get).not.toHaveBeenCalled();
      expect(
        findItemByPath(result.current, "/settings/connect-agents"),
      ).toBeUndefined();
    });

    it("should still show org-members for a super admin when isPersonalOrg is true and enable_integrated_idp is on", async () => {
      mockConfigWithFeatureFlags("saas", { enable_integrated_idp: true });
      mockOrgTypeAndAccess.isPersonalOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };
      mockIsSuperAdmin.data = true;

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(result.current.length).toBeGreaterThan(0);
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      // A super admin keeps org-members even on a personal workspace...
      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeDefined();
      // ...but other org-only routes are still hidden for a personal org.
      expect(findItemByPath(result.current, "/settings/org")).toBeUndefined();
    });

    it("should hide org-members for a super admin on a personal org when enable_integrated_idp is off", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isPersonalOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };
      mockIsSuperAdmin.data = true;

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(result.current.length).toBeGreaterThan(0);
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      // Without the flag, a super admin gets no new nav options -- same as
      // on main, org-members is hidden for a personal org.
      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeUndefined();
    });

    it("should hide org routes when user role is member", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = {
        role: "member",
        permissions: MOCK_ROLE_PERMISSIONS.member,
      };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(result.current.length).toBeGreaterThan(0);
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      // Org routes should be hidden for members
      expect(findItemByPath(result.current, "/settings/org")).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/usage-monitoring"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/budgets"),
      ).toBeUndefined();
    });

    it("uses /me permissions, not role, for org routes", async () => {
      // A member whose /me grants super-role permissions (a super admin who
      // is an org member), but none of the org admin permissions.
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = {
        role: "member",
        permissions: ["invite_user_to_organization", "view_org_conversations"],
      };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeDefined();
      expect(
        findItemByPath(result.current, "/settings/usage-monitoring"),
      ).toBeDefined();
      expect(
        findItemByPath(result.current, "/settings/budgets"),
      ).toBeUndefined();
      expect(findItemByPath(result.current, "/settings/org")).toBeUndefined();
      expect(result.current.some((item) => item.type === "header")).toBe(false);
    });

    it("does not throw for an unknown role and hides org routes", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "service_account", permissions: [] };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/usage-monitoring"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/budgets"),
      ).toBeUndefined();
      expect(result.current.some((item) => item.type === "header")).toBe(false);
    });

    it("should hide org routes when no organization is selected", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = false;
      mockOrgTypeAndAccess.isPersonalOrg = false;
      mockOrgTypeAndAccess.organizationId = null;
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(result.current.length).toBeGreaterThan(0);
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      // Org routes should be hidden when no org is selected
      expect(findItemByPath(result.current, "/settings/org")).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/org-members"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/usage-monitoring"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/budgets"),
      ).toBeUndefined();
    });

    it("should hide billing route when isTeamOrg is true", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(result.current.length).toBeGreaterThan(0);
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      // Billing should be hidden for team orgs
      expect(
        findItemByPath(result.current, "/settings/billing"),
      ).toBeUndefined();
      // Credits replaces billing for team orgs
      expect(findItemByPath(result.current, "/settings/credits")).toBeDefined();
    });

    it("should show billing route for personal org", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isPersonalOrg = true;
      mockOrgTypeAndAccess.isTeamOrg = false;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(result.current.length).toBeGreaterThan(0);
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });

      // Billing should be visible for personal orgs
      expect(findItemByPath(result.current, "/settings/billing")).toBeDefined();
      expect(
        findItemByPath(result.current, "/settings/credits"),
      ).toBeUndefined();
    });
  });

  describe("hide page feature flags", () => {
    beforeEach(() => {
      // Set up user as admin with org context so billing is accessible
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };
      mockOrgTypeAndAccess.isPersonalOrg = true; // Personal org shows billing
      mockOrgTypeAndAccess.isTeamOrg = false;
      mockOrgTypeAndAccess.organizationId = "org-1";
    });

    it("should filter out '/settings/user' when hide_users_page is true", async () => {
      mockConfigWithFeatureFlags("saas", { hide_users_page: true });
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/user"),
        ).toBeUndefined();
        // Other pages should still be present
        expect(
          findItemByPath(result.current, "/settings/integrations"),
        ).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/billing"),
        ).toBeDefined();
      });
    });

    it("should filter out '/settings/billing' when hide_billing_page is true", async () => {
      mockConfigWithFeatureFlags("saas", { hide_billing_page: true });
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/billing"),
        ).toBeUndefined();
        // Other pages should still be present
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/integrations"),
        ).toBeDefined();
      });
    });

    it("should filter out '/settings/integrations' when hide_integrations_page is true", async () => {
      mockConfigWithFeatureFlags("saas", { hide_integrations_page: true });
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/integrations"),
        ).toBeUndefined();
        // Other pages should still be present
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/billing"),
        ).toBeDefined();
      });
    });

    it("should filter out multiple pages when multiple flags are true", async () => {
      mockConfigWithFeatureFlags("saas", {
        hide_users_page: true,
        hide_billing_page: true,
        hide_integrations_page: true,
      });
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/user"),
        ).toBeUndefined();
        expect(
          findItemByPath(result.current, "/settings/billing"),
        ).toBeUndefined();
        expect(
          findItemByPath(result.current, "/settings/integrations"),
        ).toBeUndefined();
        // Personal LLM is hidden in SaaS; the org-defaults equivalent
        // shows up instead (an org is selected in this test's setup).
        expect(findItemByPath(result.current, "/settings")).toBeUndefined();
        expect(
          findItemByPath(result.current, "/settings/org-defaults"),
        ).toBeDefined();
        expect(findItemByPath(result.current, "/settings/app")).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/secrets"),
        ).toBeDefined();
        expect(findItemByPath(result.current, "/settings/mcp")).toBeDefined();
      });
    });

    it("should keep all pages visible when no hide flags are set", async () => {
      mockConfigWithFeatureFlags("saas", {});
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        // All SAAS pages should be present
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/billing"),
        ).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/integrations"),
        ).toBeDefined();
        // Personal LLM is hidden in SaaS; users see /settings/org-defaults instead.
        expect(findItemByPath(result.current, "/settings")).toBeUndefined();
        expect(
          findItemByPath(result.current, "/settings/org-defaults"),
        ).toBeDefined();
        expect(findItemByPath(result.current, "/settings/app")).toBeDefined();
      });
    });

    it("should filter out '/settings/integrations' in OSS mode when hide_integrations_page is true", async () => {
      mockConfigWithFeatureFlags("oss", { hide_integrations_page: true });
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/integrations"),
        ).toBeUndefined();
        // Other OSS pages should still be present
        expect(findItemByPath(result.current, "/settings")).toBeDefined();
        expect(findItemByPath(result.current, "/settings/mcp")).toBeDefined();
        expect(findItemByPath(result.current, "/settings/app")).toBeDefined();
      });
    });

    it("hides personal LLM/Condenser/Verification when org-defaults versions are visible (team-org admin)", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.isPersonalOrg = false;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(
          findItemByPath(result.current, "/settings/org-defaults"),
        ).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/org-defaults/condenser"),
        ).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/org-defaults/verification"),
        ).toBeDefined();

        expect(findItemByPath(result.current, "/settings")).toBeUndefined();
        expect(
          findItemByPath(result.current, "/settings/condenser"),
        ).toBeUndefined();
        expect(
          findItemByPath(result.current, "/settings/verification"),
        ).toBeUndefined();
      });
    });

    it("adds a This org chip on the settings header for team-org admins", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.isPersonalOrg = false;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        const settingsHeader = result.current.find(
          (item) => item.type === "header" && item.text === "SETTINGS$TITLE",
        );
        expect(settingsHeader).toEqual({
          type: "header",
          text: "SETTINGS$TITLE",
          chip: "SETTINGS$THIS_ORG_CHIP",
        });
      });
    });

    it("hides personal LLM/Condenser/Verification for any user in a non-personal org (team-org member)", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.isPersonalOrg = false;
      mockOrgTypeAndAccess.organizationId = "org-123";
      mockMe.data = {
        role: "member",
        permissions: MOCK_ROLE_PERMISSIONS.member,
      };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
        expect(findItemByPath(result.current, "/settings")).toBeUndefined();
        expect(
          findItemByPath(result.current, "/settings/condenser"),
        ).toBeUndefined();
        expect(
          findItemByPath(result.current, "/settings/verification"),
        ).toBeUndefined();
      });
    });

    it("keeps personal LLM/Condenser/Verification visible in the personal workspace", async () => {
      mockConfig("saas");
      mockOrgTypeAndAccess.isTeamOrg = false;
      mockOrgTypeAndAccess.isPersonalOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-personal";
      mockMe.data = { role: "admin", permissions: MOCK_ROLE_PERMISSIONS.admin };

      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(findItemByPath(result.current, "/settings")).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/condenser"),
        ).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/verification"),
        ).toBeDefined();
      });
    });

    it("should filter out both LLM and integrations when both flags are true in OSS mode", async () => {
      mockConfigWithFeatureFlags("oss", {
        hide_llm_settings: true,
        hide_integrations_page: true,
      });
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      await waitFor(() => {
        expect(findItemByPath(result.current, "/settings")).toBeUndefined();
        expect(
          findItemByPath(result.current, "/settings/integrations"),
        ).toBeUndefined();
        // Other OSS pages should still be present
        expect(findItemByPath(result.current, "/settings/mcp")).toBeDefined();
        expect(findItemByPath(result.current, "/settings/app")).toBeDefined();
        expect(
          findItemByPath(result.current, "/settings/secrets"),
        ).toBeDefined();
      });
    });
  });

  describe("Your Budget visibility", () => {
    const selectTeamOrg = (role: OrganizationUserRole) => {
      mockConfig("saas");
      mockMe.data = { role, permissions: MOCK_ROLE_PERMISSIONS[role] };
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-1";
    };

    it.each(["member", "admin", "owner"] as const)(
      "should show Your Budget to a %s in a team org without asking whether budgets are enabled",
      async (role) => {
        // Arrange
        selectTeamOrg(role);
        const getMyBudgetSpy = vi.spyOn(organizationService, "getMyBudget");

        // Act
        const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

        // Assert
        await waitFor(() => {
          expect(
            findItemByPath(result.current, "/settings/your-budget"),
          ).toBeDefined();
        });
        expect(getMyBudgetSpy).not.toHaveBeenCalled();
      },
    );

    it("should hide Your Budget in a personal workspace", async () => {
      // Arrange
      selectTeamOrg("owner");
      mockOrgTypeAndAccess.isTeamOrg = false;
      mockOrgTypeAndAccess.isPersonalOrg = true;

      // Act
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      // Assert
      await waitFor(() => {
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });
      expect(
        findItemByPath(result.current, "/settings/your-budget"),
      ).toBeUndefined();
    });

    it("should hide Your Budget and Budgets when enable_litellm is false", async () => {
      // Arrange
      selectTeamOrg("owner");
      mockConfigWithFeatureFlags("saas", { enable_litellm: false });

      // Act
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      // Assert
      await waitFor(() => {
        expect(findItemByPath(result.current, "/settings/user")).toBeDefined();
      });
      expect(
        findItemByPath(result.current, "/settings/your-budget"),
      ).toBeUndefined();
      expect(
        findItemByPath(result.current, "/settings/budgets"),
      ).toBeUndefined();
    });
  });

  describe("Account settings section in the sidebar", () => {
    const accountSettingsHeader = expect.objectContaining({
      type: "header",
      text: I18nKey.USER$ACCOUNT_SETTINGS,
    });

    // Matches the docker compose stack: LiteLLM is off, so Your Budget is
    // never added and only Quota can join User and Application.
    const selectTeamOwnerWithoutLiteLlm = (dailyLimit: number | null) => {
      mockConfigWithFeatureFlags("saas", { enable_litellm: false });
      mockMe.data = { role: "owner", permissions: MOCK_ROLE_PERMISSIONS.owner };
      mockOrgTypeAndAccess.isTeamOrg = true;
      mockOrgTypeAndAccess.organizationId = "org-1";
      mockQuotaStatus.data = { daily_limit: dailyLimit };
    };

    it("drops the header when every item in the section is menu-only", () => {
      // Arrange
      const rendered: SettingsNavRenderedItem[] = [
        { type: "item", item: SAAS_NAV_ITEMS[0] },
        { type: "divider" },
        { type: "header", text: I18nKey.USER$ACCOUNT_SETTINGS },
        {
          type: "item",
          item: OSS_NAV_ITEMS.find((item) => item.to === "/settings/app")!,
        },
      ];

      // Act
      const sidebar = filterSettingsNavForSidebar(rendered);

      // Assert
      expect(sidebar).not.toContainEqual(accountSettingsHeader);
      expect(sidebar[sidebar.length - 1].type).toBe("item");
    });

    it("keeps the header when the section still has a sidebar item", async () => {
      // Arrange
      selectTeamOwnerWithoutLiteLlm(20);

      // Act
      const { result } = renderHook(() => useSettingsNavItems(), { wrapper });

      // Assert
      await waitFor(() => {
        expect(findItemByPath(result.current, "/settings/quota")).toBeDefined();
      });
      const sidebar = filterSettingsNavForSidebar(result.current);
      const headerIndex = sidebar.findIndex(
        (item) =>
          item.type === "header" && item.text === I18nKey.USER$ACCOUNT_SETTINGS,
      );
      expect(headerIndex).toBeGreaterThan(-1);
      expect(sidebar[headerIndex + 1]).toEqual({
        type: "item",
        item: expect.objectContaining({ to: "/settings/user" }),
      });
    });
  });
});

describe("disabledByAcp flags (ACP-incompatible settings surfaces)", () => {
  // The ACP sub-agent owns its own LLM and condenser, so those pages stay
  // greyed-out/redirected under ACP. MCP is intentionally NOT gated: servers
  // configured on the MCP page are forwarded to the ACP subprocess at session
  // creation, so the page is meaningful for ACP agents too.
  it.each([
    ["SAAS_NAV_ITEMS", SAAS_NAV_ITEMS],
    ["OSS_NAV_ITEMS", OSS_NAV_ITEMS],
  ])("does not gate the MCP page for ACP in %s", (_name, items) => {
    const mcp = items.find((item) => item.to === "/settings/mcp");
    expect(mcp).toBeDefined();
    expect(mcp?.disabledByAcp ?? false).toBe(false);
  });

  it.each([
    ["SAAS_NAV_ITEMS", SAAS_NAV_ITEMS],
    ["OSS_NAV_ITEMS", OSS_NAV_ITEMS],
  ])("still gates LLM and condenser for ACP in %s", (_name, items) => {
    expect(items.find((item) => item.to === "/settings")?.disabledByAcp).toBe(
      true,
    );
    expect(
      items.find((item) => item.to === "/settings/condenser")?.disabledByAcp,
    ).toBe(true);
  });
});

describe("account-menu settings items", () => {
  it("keeps User and Application as rail items in SaaS nav", () => {
    expect(
      SAAS_NAV_ITEMS.find((item) => item.to === "/settings/user")?.menuOnly,
    ).toBeFalsy();
    expect(
      SAAS_NAV_ITEMS.find((item) => item.to === "/settings/app")?.menuOnly,
    ).toBeFalsy();
  });

  it("marks Application as menu-only in OSS nav", () => {
    expect(
      OSS_NAV_ITEMS.find((item) => item.to === "/settings/app")?.menuOnly,
    ).toBe(true);
  });

  it("keeps menu-only items out of the sidebar and in the account menu", () => {
    const rendered: SettingsNavRenderedItem[] = [
      { type: "item", item: SAAS_NAV_ITEMS[0] },
      { type: "divider" },
      {
        type: "item",
        item: OSS_NAV_ITEMS.find((item) => item.to === "/settings/app")!,
      },
    ];

    expect(filterSettingsNavForSidebar(rendered)).toEqual([
      { type: "item", item: SAAS_NAV_ITEMS[0] },
    ]);
    expect(getSettingsUserMenuItems(rendered).map((item) => item.to)).toEqual([
      "/settings/app",
    ]);
  });
});
