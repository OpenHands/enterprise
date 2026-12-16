import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { JiraDcIntegrationPanel } from "#/components/features/settings/project-management/jira-dc-integration-panel";
import OptionService from "#/api/option-service/option-service.api";
import { organizationService } from "#/api/organization-service/organization-service.api";
import { openHands } from "#/api/open-hands-axios";
import { QUERY_KEYS } from "#/hooks/query/query-keys";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";
import { MOCK_TEAM_ORG_ACME } from "#/mocks/org-handlers";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";

const JIRA_HOST = "jira.example.com";

/** The user's link, as GET /integration/jira-dc/workspaces/link returns it. */
const createLink = ({
  editable = false,
  workspaceStatus = "active",
  oauthConnectRequired = false,
} = {}) => ({
  id: 1,
  keycloak_user_id: "user-1",
  jira_dc_workspace_id: 7,
  status: "active",
  workspace: {
    id: 7,
    name: JIRA_HOST,
    status: workspaceStatus,
    editable,
    events_url:
      "https://app.example.com/integration/jira-dc/connections/7/events",
    svc_acc_email: "svc@example.com",
  },
  oauth_connect_required: oauthConnectRequired,
});

/** Render the panel for a user holding `link` on an install that links by OAuth. */
const renderOAuthPanel = (link: ReturnType<typeof createLink>) => {
  const config = createMockWebClientConfig({
    app_mode: "saas",
    jira_dc_oauth_host: JIRA_HOST,
  });
  vi.spyOn(OptionService, "getConfig").mockResolvedValue(config);
  vi.spyOn(openHands, "get").mockImplementation(async (url: string) => ({
    data: url === "/integration/jira-dc/workspaces/link" ? link : null,
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // The config is known from the first render, so the link decides what shows.
  queryClient.setQueryData(QUERY_KEYS.WEB_CLIENT_CONFIG, config);

  return render(<JiraDcIntegrationPanel />, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });
};

describe("JiraDcIntegrationPanel", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    useSelectedOrganizationStore.setState({ organizationId: null });
  });

  it("marks Jira Data Center as organization-scoped in a team org", async () => {
    // Arrange
    const org = MOCK_TEAM_ORG_ACME;
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    queryClient.setQueryData(["organizations"], {
      items: [org],
      currentOrgId: org.id,
    });
    useSelectedOrganizationStore.setState({ organizationId: org.id });
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [org],
      currentOrgId: org.id,
    });
    vi.spyOn(organizationService, "getMe").mockResolvedValue({
      org_id: org.id,
      user_id: "user-1",
      email: "admin@example.com",
      role: "admin",
      llm_api_key: "",
      max_iterations: 100,
      llm_model: "gpt-4",
      llm_base_url: "",
      status: "active",
    });
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      createMockWebClientConfig({ app_mode: "saas" }),
    );
    // No Jira DC workspace is linked yet.
    vi.spyOn(openHands, "get").mockResolvedValue({ data: null });

    // Act
    render(<JiraDcIntegrationPanel />, {
      wrapper: ({ children }) => (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      ),
    });

    // Assert
    const panel = await screen.findByTestId("jira-dc-panel");
    expect(within(panel).getByTestId("org-scope-badge")).toHaveTextContent(
      "COMMON$ORGANIZATION",
    );
  });

  describe("a link made by email match on an install that now links by OAuth", () => {
    it("asks a member to connect and sends them to the Jira sign-in", async () => {
      // Arrange
      const user = userEvent.setup();
      vi.stubGlobal("location", { href: "" });
      const authorizationUrl = `https://${JIRA_HOST}/rest/oauth2/latest/authorize?state=abc`;
      const post = vi.spyOn(openHands, "post").mockResolvedValue({
        data: { success: true, redirect: true, authorizationUrl },
      });
      renderOAuthPanel(createLink({ oauthConnectRequired: true }));

      // Act
      await screen.findByText(
        "PROJECT_MANAGEMENT$JIRA_DC_STATUS_NOT_CONNECTED",
      );
      await user.click(screen.getByTestId("jira-dc-connect-button"));

      // Assert
      expect(
        screen.getByText("PROJECT_MANAGEMENT$JIRA_DC_OAUTH_CONNECT_PROMPT"),
      ).toBeInTheDocument();
      expect(
        screen.getByTestId("jira-dc-disconnect-button"),
      ).toBeInTheDocument();
      expect(post).toHaveBeenCalledWith(
        "/integration/jira-dc/workspaces/link",
        { workspace_name: JIRA_HOST },
      );
      await waitFor(() => expect(window.location.href).toBe(authorizationUrl));
    });

    it("offers the integration owner Connect next to Disable", async () => {
      // Arrange & Act
      renderOAuthPanel(
        createLink({ editable: true, oauthConnectRequired: true }),
      );

      // Assert
      await screen.findByText(
        "PROJECT_MANAGEMENT$JIRA_DC_STATUS_NOT_CONNECTED",
      );
      expect(screen.getByTestId("jira-dc-connect-button")).toBeInTheDocument();
      expect(
        screen.getByTestId("remove-integration-button"),
      ).toBeInTheDocument();
    });

    it("does not offer Connect while the connection is paused", async () => {
      // Arrange & Act
      renderOAuthPanel(
        createLink({ workspaceStatus: "inactive", oauthConnectRequired: true }),
      );

      // Assert
      await screen.findByText("PROJECT_MANAGEMENT$JIRA_DC_STATUS_INACTIVE");
      expect(
        screen.queryByTestId("jira-dc-connect-button"),
      ).not.toBeInTheDocument();
    });
  });

  it("shows a link that holds a Jira user as active, with no Connect", async () => {
    // Arrange & Act
    renderOAuthPanel(createLink());

    // Assert
    await screen.findByText("PROJECT_MANAGEMENT$ACTIVE_TOGGLE_LABEL");
    expect(
      screen.getByText("PROJECT_MANAGEMENT$JIRA_DC_PANEL_SUBTITLE"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("jira-dc-connect-button"),
    ).not.toBeInTheDocument();
  });
});
