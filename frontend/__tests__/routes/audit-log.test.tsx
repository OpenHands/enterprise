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
  MOCK_ROLE_PERMISSIONS,
  MOCK_TEAM_ORG_ACME,
} from "#/mocks/org-handlers";
import { server } from "#/mocks/node";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";
import AuditLogScreen, { handle as auditLogHandle } from "#/routes/audit-log";
import SettingsScreen, {
  clientLoader as settingsClientLoader,
} from "#/routes/settings";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";
import { OrganizationMember } from "#/types/org";

// The route loaders read the app's query client; give them a fresh one.
const mockQueryClient = vi.hoisted(() => {
  const { QueryClient } = require("@tanstack/react-query");
  return new QueryClient();
});

vi.mock("#/query-client-config", () => ({
  queryClient: mockQueryClient,
}));

// The global `t` mock returns keys verbatim; expose `days` here so the
// retention the page states can be asserted.
vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-i18next")>()),
  useTranslation: () => ({
    t: (key: string, options?: { days?: number }) =>
      typeof options?.days === "number" ? `${key}:${options.days}` : key,
    i18n: { language: "en", exists: () => false },
  }),
}));

const EVENTS_URL = `/api/organizations/${MOCK_TEAM_ORG_ACME.id}/audit-events`;

const auditEvent = (overrides: Partial<AuditEvent> = {}): AuditEvent => ({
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

function serveEvents(items: AuditEvent[]) {
  server.use(
    http.get(EVENTS_URL, () =>
      HttpResponse.json({ items, next_page_id: null }),
    ),
  );
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const RouterStub = createRoutesStub([
    { path: "/settings/audit-log", Component: AuditLogScreen },
  ]);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterStub initialEntries={["/settings/audit-log"]} />
    </QueryClientProvider>,
  );
}

describe("Audit log route", () => {
  beforeEach(() => {
    useSelectedOrganizationStore.setState({
      organizationId: MOCK_TEAM_ORG_ACME.id,
    });
  });

  it("shows who did what to which target and from where", async () => {
    // Arrange
    serveEvents([auditEvent()]);

    // Act
    renderPage();

    // Assert
    const row = within(await screen.findByTestId("audit-event-row"));
    expect(row.getByText("alice@acme.org")).toBeInTheDocument();
    expect(row.getByText("admin")).toBeInTheDocument();
    expect(
      row.getByText("AUDIT_LOG$ACTION_ORG_SECRET_CREATED"),
    ).toBeInTheDocument();
    expect(row.getByText("STRIPE_KEY")).toBeInTheDocument();
    expect(row.getByText("203.0.113.9")).toBeInTheDocument();
  });

  it("shows old and new values only for the fields that carry them", async () => {
    // Arrange
    serveEvents([
      auditEvent({
        action: "org.secret.updated",
        changes: [
          { field: "name", old: "OLD_TOKEN", new: "API_TOKEN" },
          { field: "description" },
        ],
      }),
    ]);

    // Act
    renderPage();

    // Assert
    const row = within(await screen.findByTestId("audit-event-row"));
    expect(
      row.getByText("name: OLD_TOKEN → API_TOKEN · AUDIT_LOG$FIELD_CHANGED"),
    ).toBeInTheDocument();
  });

  it.each([
    ["api_key.created", "AUDIT_LOG$ACTION_API_KEY_CREATED"],
    ["api_key.deleted", "AUDIT_LOG$ACTION_API_KEY_DELETED"],
    ["llm_key.rotated", "AUDIT_LOG$ACTION_LLM_KEY_ROTATED"],
    ["service_account.created", "AUDIT_LOG$ACTION_SERVICE_ACCOUNT_CREATED"],
    ["service_account.renamed", "AUDIT_LOG$ACTION_SERVICE_ACCOUNT_RENAMED"],
    ["service_account.disabled", "AUDIT_LOG$ACTION_SERVICE_ACCOUNT_DISABLED"],
    ["service_account.enabled", "AUDIT_LOG$ACTION_SERVICE_ACCOUNT_ENABLED"],
    ["service_account.deleted", "AUDIT_LOG$ACTION_SERVICE_ACCOUNT_DELETED"],
    [
      "service_account.secret.set",
      "AUDIT_LOG$ACTION_SERVICE_ACCOUNT_SECRET_SET",
    ],
    [
      "service_account.secret.deleted",
      "AUDIT_LOG$ACTION_SERVICE_ACCOUNT_SECRET_DELETED",
    ],
    [
      "service_account.git_connection.set",
      "AUDIT_LOG$ACTION_SERVICE_ACCOUNT_GIT_CONNECTION_SET",
    ],
    [
      "service_account.git_connection.deleted",
      "AUDIT_LOG$ACTION_SERVICE_ACCOUNT_GIT_CONNECTION_DELETED",
    ],
    ["org.member.role_changed", "AUDIT_LOG$ACTION_ORG_MEMBER_ROLE_CHANGED"],
    ["org.member.removed", "AUDIT_LOG$ACTION_ORG_MEMBER_REMOVED"],
    ["org.member.invited", "AUDIT_LOG$ACTION_ORG_MEMBER_INVITED"],
    ["org.member.joined", "AUDIT_LOG$ACTION_ORG_MEMBER_JOINED"],
    ["org.invitation.revoked", "AUDIT_LOG$ACTION_ORG_INVITATION_REVOKED"],
    ["org.invitation.accepted", "AUDIT_LOG$ACTION_ORG_INVITATION_ACCEPTED"],
    ["user.provisioned", "AUDIT_LOG$ACTION_USER_PROVISIONED"],
    ["org.created", "AUDIT_LOG$ACTION_ORG_CREATED"],
    ["org.updated", "AUDIT_LOG$ACTION_ORG_UPDATED"],
    ["org.deleted", "AUDIT_LOG$ACTION_ORG_DELETED"],
    ["org.git_claim.added", "AUDIT_LOG$ACTION_ORG_GIT_CLAIM_ADDED"],
    ["org.git_claim.removed", "AUDIT_LOG$ACTION_ORG_GIT_CLAIM_REMOVED"],
    ["org.budget.updated", "AUDIT_LOG$ACTION_ORG_BUDGET_UPDATED"],
    ["org.budget.override.set", "AUDIT_LOG$ACTION_ORG_BUDGET_OVERRIDE_SET"],
    [
      "org.budget.override.removed",
      "AUDIT_LOG$ACTION_ORG_BUDGET_OVERRIDE_REMOVED",
    ],
    ["auth.login.succeeded", "AUDIT_LOG$ACTION_AUTH_LOGIN_SUCCEEDED"],
    ["auth.login.failed", "AUDIT_LOG$ACTION_AUTH_LOGIN_FAILED"],
    ["auth.logout", "AUDIT_LOG$ACTION_AUTH_LOGOUT"],
    ["auth.password.set", "AUDIT_LOG$ACTION_AUTH_PASSWORD_SET"],
    ["user.created", "AUDIT_LOG$ACTION_USER_CREATED"],
    ["user.enabled", "AUDIT_LOG$ACTION_USER_ENABLED"],
    ["user.disabled", "AUDIT_LOG$ACTION_USER_DISABLED"],
    ["user.deleted", "AUDIT_LOG$ACTION_USER_DELETED"],
    ["user.signup_link.created", "AUDIT_LOG$ACTION_USER_SIGNUP_LINK_CREATED"],
    ["instance.super_admin.granted", "AUDIT_LOG$ACTION_SUPER_ADMIN_GRANTED"],
    ["instance.super_admin.revoked", "AUDIT_LOG$ACTION_SUPER_ADMIN_REVOKED"],
    ["org.status_changed", "AUDIT_LOG$ACTION_ORG_STATUS_CHANGED"],
    ["org.member.added", "AUDIT_LOG$ACTION_ORG_MEMBER_ADDED"],
    ["org.member.status_changed", "AUDIT_LOG$ACTION_ORG_MEMBER_STATUS_CHANGED"],
    [
      "instance.auth_provider.created",
      "AUDIT_LOG$ACTION_AUTH_PROVIDER_CREATED",
    ],
    [
      "instance.auth_provider.updated",
      "AUDIT_LOG$ACTION_AUTH_PROVIDER_UPDATED",
    ],
    [
      "instance.auth_provider.deleted",
      "AUDIT_LOG$ACTION_AUTH_PROVIDER_DELETED",
    ],
    [
      "instance.auth_provider.user_link.updated",
      "AUDIT_LOG$ACTION_AUTH_PROVIDER_USER_LINK_UPDATED",
    ],
    ["instance.license.saved", "AUDIT_LOG$ACTION_LICENSE_SAVED"],
    ["instance.settings.updated", "AUDIT_LOG$ACTION_INSTANCE_SETTINGS_UPDATED"],
    ["instance.feature_flag.created", "AUDIT_LOG$ACTION_FEATURE_FLAG_CREATED"],
    ["instance.feature_flag.updated", "AUDIT_LOG$ACTION_FEATURE_FLAG_UPDATED"],
    ["instance.feature_flag.deleted", "AUDIT_LOG$ACTION_FEATURE_FLAG_DELETED"],
    [
      "instance.feature_flag.rule.added",
      "AUDIT_LOG$ACTION_FEATURE_FLAG_RULE_ADDED",
    ],
    [
      "instance.feature_flag.rule.removed",
      "AUDIT_LOG$ACTION_FEATURE_FLAG_RULE_REMOVED",
    ],
  ])("shows a label for the %s action", async (action, label) => {
    // Arrange
    serveEvents([auditEvent({ action })]);

    // Act
    renderPage();

    // Assert
    const row = within(await screen.findByTestId("audit-event-row"));
    expect(row.getByText(label)).toBeInTheDocument();
  });

  it("shows the name of an action it has no label for", async () => {
    // Arrange
    serveEvents([auditEvent({ action: "instance.proxy_allowlist.created" })]);

    // Act
    renderPage();

    // Assert
    const row = within(await screen.findByTestId("audit-event-row"));
    expect(
      row.getByText("instance.proxy_allowlist.created"),
    ).toBeInTheDocument();
  });

  it("shows the identity provider of a sign-in", async () => {
    // Arrange
    serveEvents([
      auditEvent({
        action: "auth.login.succeeded",
        metadata: { identity_provider: "Okta" },
      }),
    ]);

    // Act
    renderPage();

    // Assert
    const row = within(await screen.findByTestId("audit-event-row"));
    expect(row.getByText("Okta")).toBeInTheDocument();
  });

  it("shows a refused sign-in without an actor, and why it was refused", async () => {
    // Arrange
    serveEvents([
      auditEvent({
        action: "auth.login.failed",
        outcome: "failure",
        actor_type: "anonymous",
        actor_user_id: null,
        actor_email: null,
        actor_role: null,
        target_name: "dave@acme.org",
        metadata: {
          identity_provider: "Login with Password",
          reason: "invalid_credentials",
        },
      }),
    ]);

    // Act
    renderPage();

    // Assert
    const row = within(await screen.findByTestId("audit-event-row"));
    expect(row.getByText("AUDIT_LOG$ACTOR_NOT_SIGNED_IN")).toBeInTheDocument();
    expect(
      row.getByText("Login with Password · invalid_credentials"),
    ).toBeInTheDocument();
    expect(row.getByText("dave@acme.org")).toBeInTheDocument();
  });

  it("marks an attempt that was denied or failed", async () => {
    // Arrange
    serveEvents([
      auditEvent({ event_id: "event-1", outcome: "denied" }),
      auditEvent({ event_id: "event-2", outcome: "failure" }),
      auditEvent({ event_id: "event-3" }),
    ]);

    // Act
    renderPage();

    // Assert
    const [denied, failed, succeeded] =
      await screen.findAllByTestId("audit-event-row");
    expect(within(denied).getByText("denied")).toBeInTheDocument();
    expect(within(failed).getByText("failure")).toBeInTheDocument();
    expect(within(succeeded).queryByText("success")).not.toBeInTheDocument();
  });

  it("loads older events on demand until there are no more", async () => {
    // Arrange
    const requestedPageIds: (string | null)[] = [];
    server.use(
      http.get(EVENTS_URL, ({ request }) => {
        const pageId = new URL(request.url).searchParams.get("page_id");
        requestedPageIds.push(pageId);
        return HttpResponse.json(
          pageId
            ? {
                items: [
                  auditEvent({ event_id: "event-2", target_name: "OLDER_KEY" }),
                ],
                next_page_id: null,
              }
            : { items: [auditEvent()], next_page_id: "41" },
        );
      }),
    );
    const user = userEvent.setup();
    renderPage();

    // Act
    await user.click(await screen.findByTestId("audit-log-load-more"));

    // Assert
    expect(await screen.findByText("OLDER_KEY")).toBeInTheDocument();
    expect(screen.getAllByTestId("audit-event-row")).toHaveLength(2);
    expect(requestedPageIds).toEqual([null, "41"]);
    expect(screen.queryByTestId("audit-log-load-more")).not.toBeInTheDocument();
  });

  it("says how long events are kept", async () => {
    // Arrange
    serveEvents([auditEvent()]);
    server.use(
      http.get("/api/admin/audit-log-retention", () =>
        HttpResponse.json({ retention_days: 90 }),
      ),
    );

    // Act
    renderPage();

    // Assert
    expect(await screen.findByTestId("audit-log-retention")).toHaveTextContent(
      "AUDIT_LOG$RETENTION:90",
    );
  });

  it("says when there are no events yet", async () => {
    // Arrange
    serveEvents([]);

    // Act
    renderPage();

    // Assert
    expect(await screen.findByTestId("audit-log-empty")).toHaveTextContent(
      "AUDIT_LOG$EMPTY",
    );
  });

  it("says when the events could not be loaded", async () => {
    // Arrange
    server.use(
      http.get(EVENTS_URL, () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );

    // Act
    renderPage();

    // Assert
    expect(await screen.findByTestId("audit-log-error")).toHaveTextContent(
      "AUDIT_LOG$LOAD_ERROR",
    );
  });

  it("opens the whole event from its row", async () => {
    // Arrange
    serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage();

    // Act
    await user.click(await screen.findByTestId("audit-event-row"));

    // Assert
    const drawer = within(screen.getByTestId("audit-event-drawer"));
    expect(
      drawer.getByText(/Dec 1, 2026, 8:41:00\sPM UTC/),
    ).toBeInTheDocument();
    expect(drawer.getByText("Mozilla/5.0")).toBeInTheDocument();
    expect(drawer.getByText("AUDIT_LOG$AUTH_SESSION")).toBeInTheDocument();
    expect(drawer.getByText("success")).toBeInTheDocument();
    expect(drawer.getByText("org.secret.created")).toBeInTheDocument();
    expect(drawer.getByText("event-1")).toBeInTheDocument();
    expect(
      drawer.getByText("4f2a91c0d7e84b1f9a3c5e6b7d8f0a12"),
    ).toBeInTheDocument();
  });

  it("shows no request ID for an event recorded without one", async () => {
    // Arrange
    serveEvents([auditEvent({ request_id: null })]);
    const user = userEvent.setup();
    renderPage();

    // Act
    await user.click(await screen.findByTestId("audit-event-row"));

    // Assert
    const drawer = within(screen.getByTestId("audit-event-drawer"));
    expect(
      drawer.getByText("AUDIT_LOG$REQUEST_ID").nextElementSibling,
    ).toHaveTextContent(/^-$/);
  });

  it("opens an event from the keyboard", async () => {
    // Arrange
    serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage();
    (await screen.findByTestId("audit-event-row")).focus();

    // Act
    await user.keyboard("{Enter}");

    // Assert
    expect(screen.getByTestId("audit-event-drawer")).toBeInTheDocument();
  });

  it("lists each change of the event, by name only when it carries no values", async () => {
    // Arrange
    serveEvents([
      auditEvent({
        action: "org.secret.updated",
        changes: [
          { field: "name", old: "OLD_TOKEN", new: "API_TOKEN" },
          { field: "description" },
        ],
      }),
    ]);
    const user = userEvent.setup();
    renderPage();

    // Act
    await user.click(await screen.findByTestId("audit-event-row"));

    // Assert
    const drawer = within(screen.getByTestId("audit-event-drawer"));
    expect(drawer.getByText("name: OLD_TOKEN → API_TOKEN")).toBeInTheDocument();
    expect(drawer.getByText("AUDIT_LOG$FIELD_CHANGED")).toBeInTheDocument();
  });

  it("names the API key an event was made with", async () => {
    // Arrange
    serveEvents([
      auditEvent({
        auth_method: "api_key",
        metadata: { api_key_id: 7, api_key_name: "ci-deploy" },
      }),
    ]);
    const user = userEvent.setup();
    renderPage();

    // Act
    await user.click(await screen.findByTestId("audit-event-row"));

    // Assert
    const drawer = within(screen.getByTestId("audit-event-drawer"));
    expect(drawer.getByText("AUDIT_LOG$AUTH_API_KEY")).toBeInTheDocument();
    expect(drawer.getByText("ci-deploy")).toBeInTheDocument();
  });

  it("copies the whole event as JSON", async () => {
    // Arrange
    const event = auditEvent();
    serveEvents([event]);
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId("audit-event-row"));

    // Act
    await user.click(screen.getByTestId("audit-event-copy-json"));

    // Assert
    await waitFor(async () =>
      expect(JSON.parse(await navigator.clipboard.readText())).toEqual(event),
    );
  });

  it("closes the event", async () => {
    // Arrange
    serveEvents([auditEvent()]);
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId("audit-event-row"));

    // Act
    await user.click(screen.getByTestId("audit-event-drawer-close"));

    // Assert
    expect(screen.queryByTestId("audit-event-drawer")).not.toBeInTheDocument();
  });
});

describe("Audit log access", () => {
  const RouteStub = createRoutesStub([
    {
      // @ts-expect-error - type mismatch
      loader: settingsClientLoader,
      Component: SettingsScreen,
      path: "/settings",
      HydrateFallback: () => <div>Loading...</div>,
      children: [
        {
          handle: auditLogHandle,
          Component: AuditLogScreen,
          path: "/settings/audit-log",
        },
        {
          Component: () => <div data-testid="user-settings-screen" />,
          path: "/settings/user",
        },
      ],
    },
  ]);

  const userWithRole = (role: "owner" | "member"): OrganizationMember => ({
    org_id: MOCK_TEAM_ORG_ACME.id,
    user_id: "1",
    email: "test@example.com",
    role,
    permissions: MOCK_ROLE_PERMISSIONS[role],
    llm_api_key: "**********",
    max_iterations: 20,
    llm_model: "gpt-4",
    llm_base_url: "https://api.openai.com",
    status: "active",
  });

  const configWithAuditLog = (enabled: boolean) => {
    const config = createMockWebClientConfig({ app_mode: "saas" });
    config.feature_flags.enable_audit_log = enabled;
    return config;
  };

  let queryClient: QueryClient;

  const auditLogLinks = () =>
    screen
      .queryAllByRole("link")
      .filter((link) => link.getAttribute("href") === "/settings/audit-log");

  const renderSettings = () =>
    render(<RouteStub initialEntries={["/settings/audit-log"]} />, {
      wrapper: ({ children }) => (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      ),
    });

  beforeEach(() => {
    useSelectedOrganizationStore.setState({
      organizationId: MOCK_TEAM_ORG_ACME.id,
    });
    const organizations = {
      items: [MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    };
    mockQueryClient.setQueryData(["organizations"], organizations);
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    queryClient.setQueryData(["organizations"], organizations);
    serveEvents([auditEvent()]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    mockQueryClient.clear();
  });

  it("opens for an owner and is linked from the settings nav", async () => {
    // Arrange
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      configWithAuditLog(true),
    );
    vi.spyOn(organizationService, "getMe").mockResolvedValue(
      userWithRole("owner"),
    );

    // Act
    renderSettings();

    // Assert
    expect(await screen.findByTestId("audit-event-row")).toBeInTheDocument();
    await waitFor(() => expect(auditLogLinks()).not.toHaveLength(0));
  });

  it("tells a member they have no access, without events or a link to the page", async () => {
    // Arrange
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      configWithAuditLog(true),
    );
    vi.spyOn(organizationService, "getMe").mockResolvedValue(
      userWithRole("member"),
    );

    // Act
    renderSettings();

    // Assert
    expect(await screen.findByTestId("audit-log-no-access")).toHaveTextContent(
      "AUDIT_LOG$NO_ACCESS_TITLE",
    );
    expect(screen.queryByTestId("audit-event-row")).not.toBeInTheDocument();
    expect(auditLogLinks()).toHaveLength(0);
  });

  it("keeps the Audit Log title for a member", async () => {
    // Arrange
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      configWithAuditLog(true),
    );
    vi.spyOn(organizationService, "getMe").mockResolvedValue(
      userWithRole("member"),
    );

    // Act
    renderSettings();

    // Assert
    expect(
      await screen.findByRole("heading", { name: "SETTINGS$NAV_AUDIT_LOG" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("settings-page-subtitle")).toHaveTextContent(
      "SETTINGS$PAGE_AUDIT_LOG_SUBLINE",
    );
  });

  it("sends an owner away while the audit log is turned off", async () => {
    // Arrange
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      configWithAuditLog(false),
    );
    vi.spyOn(organizationService, "getMe").mockResolvedValue(
      userWithRole("owner"),
    );

    // Act
    renderSettings();

    // Assert
    expect(
      await screen.findByTestId("user-settings-screen"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("audit-log-settings")).not.toBeInTheDocument();
    expect(auditLogLinks()).toHaveLength(0);
  });
});
