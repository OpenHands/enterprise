import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createRoutesStub } from "react-router";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AuditEvent } from "#/api/organization-service/audit-events.api";
import { organizationService } from "#/api/organization-service/organization-service.api";
import OptionService from "#/api/option-service/option-service.api";
import {
  superAdminService,
  type SuperAdminApiOrg,
} from "#/api/super-admin-service/super-admin-service.api";
import { SuperAdminAuditLog } from "#/components/features/super-admin/super-admin-audit-log";
import { SuperAdminLayout } from "#/components/features/super-admin/super-admin-layout";
import { SUPER_ADMIN_PATHS } from "#/constants/super-admin-nav";
import { MOCK_TEAM_ORG_ACME } from "#/mocks/org-handlers";
import { server } from "#/mocks/node";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";

const EVENTS_URL = "/api/admin/audit-events";

const organization = (id: string, name: string): SuperAdminApiOrg => ({
  id,
  name,
  contact_email: null,
  contact_name: null,
  member_count: 1,
  is_personal: false,
  status: "active",
});

const ACME = organization("2", "Acme Corp");
const BETA = organization("3", "Beta LLC");

const auditEvent = (overrides: Partial<AuditEvent> = {}): AuditEvent => ({
  org_id: ACME.id,
  org_name: ACME.name,
  event_id: "event-1",
  occurred_at: "2026-12-01T20:41:00+00:00",
  action: "org.secret.created",
  category: "secret",
  outcome: "success",
  actor_type: "user",
  actor_user_id: "1",
  actor_email: "alice@acme.org",
  actor_role: "admin",
  auth_method: "session",
  target_type: "org_secret",
  target_id: "STRIPE_KEY",
  target_name: "STRIPE_KEY",
  changes: [],
  metadata: {},
  ip: "203.0.113.9",
  user_agent: "Mozilla/5.0",
  request_id: "4f2a91c0d7e84b1f9a3c5e6b7d8f0a12",
  source: "app",
  ...overrides,
});

const INSTANCE_EVENT = auditEvent({
  org_id: null,
  org_name: null,
  event_id: "event-2",
  action: "instance.audit_log_retention.updated",
  actor_email: "root@acme.org",
  actor_role: "superadmin",
  target_name: "Audit log retention",
});

/** Serves `items` for every request and returns the filters of each one. */
function serveEvents(items: AuditEvent[]) {
  const requestedFilters: Record<string, string>[] = [];
  server.use(
    http.get(EVENTS_URL, ({ request }) => {
      const { limit, ...filters } = Object.fromEntries(
        new URL(request.url).searchParams,
      );
      requestedFilters.push(filters);
      return HttpResponse.json({ items, next_page_id: null });
    }),
  );
  return requestedFilters;
}

/** Signs a Super Admin in, with the audit log turned on or off. */
function signInAsSuperAdmin({ auditLogEnabled }: { auditLogEnabled: boolean }) {
  const config = createMockWebClientConfig({ app_mode: "saas" });
  config.feature_flags.enable_super_admin = true;
  config.feature_flags.enable_audit_log = auditLogEnabled;
  vi.spyOn(OptionService, "getConfig").mockResolvedValue(config);
  vi.spyOn(organizationService, "getMe").mockResolvedValue({
    org_id: MOCK_TEAM_ORG_ACME.id,
    user_id: "1",
    email: "root@acme.org",
    role: "member",
    permissions: ["manage_super_admins"],
    llm_api_key: "**********",
    max_iterations: 20,
    llm_model: "gpt-4",
    llm_base_url: "https://api.openai.com",
    status: "active",
  });
}

function renderPage(url: string = SUPER_ADMIN_PATHS.auditLog) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const RouterStub = createRoutesStub([
    {
      path: "/super-admin",
      Component: SuperAdminLayout,
      children: [
        {
          index: true,
          Component: () => <div data-testid="super-admin-dashboard-stub" />,
        },
        { path: "audit-log", Component: SuperAdminAuditLog },
      ],
    },
  ]);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterStub initialEntries={[url]} />
    </QueryClientProvider>,
  );
}

const auditLogLinks = () =>
  screen
    .queryAllByRole("link")
    .filter((link) => link.getAttribute("href") === SUPER_ADMIN_PATHS.auditLog);

const quickView = (id: string) =>
  screen.findByTestId(`super-admin-audit-log-view-${id}`);

const organizationFilter = async () =>
  within(
    await screen.findByTestId("super-admin-audit-log-organization"),
  ).getByRole("combobox");

async function pickOrganization(
  user: ReturnType<typeof userEvent.setup>,
  name: string,
) {
  await user.click(await organizationFilter());
  await user.click(await screen.findByRole("option", { name }));
}

async function pickFilter(
  user: ReturnType<typeof userEvent.setup>,
  name: string,
  option: string,
) {
  await user.click(
    within(await screen.findByTestId(`audit-log-filter-${name}`)).getByRole(
      "combobox",
    ),
  );
  await user.click(await screen.findByRole("option", { name: option }));
}

describe("Super Admin Audit Log page", () => {
  beforeEach(() => {
    useSelectedOrganizationStore.setState({
      organizationId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(superAdminService, "listOrganizations").mockResolvedValue({
      items: [ACME, BETA],
      total: 2,
      current_page: 1,
      per_page: 100,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shows the organization of each event, and Instance for an event with none", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    serveEvents([auditEvent(), INSTANCE_EVENT]);

    // Act
    renderPage();

    // Assert
    const [orgEvent, instanceEvent] =
      await screen.findAllByTestId("audit-event-row");
    expect(
      screen.getByRole("columnheader", {
        name: "AUDIT_LOG$COLUMN_ORGANIZATION",
      }),
    ).toBeInTheDocument();
    expect(within(orgEvent).getByText("Acme Corp")).toBeInTheDocument();
    expect(
      within(instanceEvent).getByText("AUDIT_LOG$INSTANCE"),
    ).toBeInTheDocument();
  });

  it("still names an organization that no longer exists", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    serveEvents([
      auditEvent({
        org_id: "9",
        org_name: "Initech Sandbox",
        action: "org.deleted",
      }),
    ]);

    // Act
    renderPage();

    // Assert
    const row = within(await screen.findByTestId("audit-event-row"));
    expect(row.getByText("Initech Sandbox")).toBeInTheDocument();
  });

  it("is linked from the Super Admin nav", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    serveEvents([auditEvent()]);

    // Act
    renderPage();

    // Assert
    await screen.findByTestId("audit-event-row");
    expect(auditLogLinks()).not.toHaveLength(0);
  });

  it("narrows the list to one organization", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    const requestedFilters = serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage();

    // Act
    await pickOrganization(user, "Beta LLC");

    // Assert
    await waitFor(() =>
      expect(requestedFilters.at(-1)).toEqual({ org_id: BETA.id }),
    );
  });

  it.each([
    ["instance", { instance_only: "true" }],
    ["failed-sign-ins", { action: "auth.login.failed" }],
    ["super-admin-actions", { actor_role: "superadmin" }],
  ])("narrows the list with the %s quick view", async (view, filters) => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    const requestedFilters = serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage();

    // Act
    await user.click(await quickView(view));

    // Assert
    await waitFor(() => expect(requestedFilters.at(-1)).toEqual(filters));
  });

  it("shows every event again when the active quick view is clicked", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    const requestedFilters = serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage();
    await user.click(await quickView("super-admin-actions"));
    await waitFor(() => expect(requestedFilters).toHaveLength(2));

    // Act
    await user.click(await quickView("super-admin-actions"));

    // Assert
    await waitFor(() => expect(requestedFilters).toHaveLength(3));
    expect(requestedFilters.at(-1)).toEqual({});
    expect(await quickView("super-admin-actions")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("leaves the organization out while only instance-wide events are shown", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    const requestedFilters = serveEvents([INSTANCE_EVENT]);
    const user = userEvent.setup();
    renderPage();
    await pickOrganization(user, "Beta LLC");

    // Act
    await user.click(await quickView("instance"));

    // Assert
    await waitFor(() =>
      expect(requestedFilters.at(-1)).toEqual({ instance_only: "true" }),
    );
    expect(await organizationFilter()).toBeDisabled();
  });

  it("narrows the events of one organization with a filter", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    const requestedFilters = serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage();
    await pickOrganization(user, "Beta LLC");
    await waitFor(() =>
      expect(requestedFilters.at(-1)).toEqual({ org_id: BETA.id }),
    );

    // Act
    await pickFilter(user, "outcome", "AUDIT_LOG$OUTCOME_DENIED");

    // Assert
    await waitFor(() =>
      expect(requestedFilters.at(-1)).toEqual({
        org_id: BETA.id,
        outcome: "denied",
      }),
    );
  });

  it("narrows the list to one user of the instance", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    vi.spyOn(superAdminService, "listUsers").mockResolvedValue({
      items: [
        {
          user_id: "7",
          email: "dana@beta.org",
          name: null,
          memberships: [],
          status: "active",
          is_super_admin: false,
        },
      ],
      total: 1,
      current_page: 1,
      per_page: 20,
    });
    const requestedFilters = serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage();

    // Act
    await pickFilter(user, "actor_email", "dana@beta.org");

    // Assert
    await waitFor(() =>
      expect(requestedFilters.at(-1)).toEqual({ actor_email: "dana@beta.org" }),
    );
  });

  it("turns a quick view off when another one is picked", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    const requestedFilters = serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage();
    await user.click(await quickView("failed-sign-ins"));
    await waitFor(() =>
      expect(requestedFilters.at(-1)).toEqual({ action: "auth.login.failed" }),
    );

    // Act
    await user.click(await quickView("super-admin-actions"));

    // Assert
    await waitFor(() =>
      expect(requestedFilters.at(-1)).toEqual({ actor_role: "superadmin" }),
    );
    expect(await quickView("failed-sign-ins")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("shows the list that a link with filters describes", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    const requestedFilters = serveEvents([auditEvent()]);

    // Act
    renderPage(
      `${SUPER_ADMIN_PATHS.auditLog}?org_id=${BETA.id}&action=auth.login.failed`,
    );

    // Assert
    await waitFor(() =>
      expect(requestedFilters.at(-1)).toEqual({
        org_id: BETA.id,
        action: "auth.login.failed",
      }),
    );
    await waitFor(async () =>
      expect(await organizationFilter()).toHaveValue("Beta LLC"),
    );
    expect(await quickView("failed-sign-ins")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("clears the organization and the quick view with every other filter", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    const requestedFilters = serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage(
      `${SUPER_ADMIN_PATHS.auditLog}?org_id=${BETA.id}&actor_role=superadmin&outcome=denied`,
    );

    // Act
    await user.click(await screen.findByTestId("audit-log-filters-clear"));

    // Assert
    await waitFor(() => expect(requestedFilters.at(-1)).toEqual({}));
    expect(await organizationFilter()).toHaveValue("");
    expect(await quickView("super-admin-actions")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("exports the events of the instance that match the organization, the quick view and the filters", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: true });
    serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage(
      `${SUPER_ADMIN_PATHS.auditLog}?org_id=${BETA.id}&actor_role=superadmin&outcome=denied`,
    );

    // Act
    await user.click(await screen.findByTestId("audit-log-export"));

    // Assert
    const download = new URL(
      screen.getByTestId("audit-log-export-ndjson").getAttribute("href") ?? "",
      "http://localhost",
    );
    expect(download.pathname).toBe(`${EVENTS_URL}/export`);
    expect(Object.fromEntries(download.searchParams)).toEqual({
      format: "ndjson",
      org_id: BETA.id,
      actor_role: "superadmin",
      outcome: "denied",
    });
  });

  it("is not listed and does not open while the audit log is turned off", async () => {
    // Arrange
    signInAsSuperAdmin({ auditLogEnabled: false });
    const requestedFilters = serveEvents([auditEvent()]);

    // Act
    renderPage();

    // Assert
    expect(
      await screen.findByTestId("super-admin-dashboard-stub"),
    ).toBeInTheDocument();
    expect(auditLogLinks()).toHaveLength(0);
    expect(requestedFilters).toHaveLength(0);
  });
});
