import { http, HttpResponse } from "msw";
import type {
  AuditEvent,
  AuditEventPage,
  OrgSecretAuditSummary,
} from "#/api/organization-service/audit-events.api";

const SAMPLES: (Pick<AuditEvent, "action" | "target_name" | "changes"> &
  Partial<AuditEvent>)[] = [
  { action: "org.secret.created", target_name: "STRIPE_KEY", changes: [] },
  {
    action: "org.secret.updated",
    target_name: "API_TOKEN",
    changes: [
      { field: "name", old: "OLD_TOKEN", new: "API_TOKEN" },
      { field: "description" },
    ],
  },
  {
    action: "org.secret.value_replaced",
    target_name: "OPENAI_API_KEY",
    changes: [
      {
        field: "value_version",
        old: "7c1e2a90-5b1d-4f0e-9d3a-0c7b1f2e4a11",
        new: "b2f94c07-1e63-4a58-8f2b-6d9e0a3c5b22",
      },
    ],
  },
  { action: "org.secret.deleted", target_name: "OLD_TOKEN", changes: [] },
  // Attempts that did not go through. A create is not named: the name is
  // only in the request body.
  {
    action: "org.secret.created",
    target_name: null,
    changes: [],
    outcome: "denied",
    actor_email: "carol@acme.org",
    actor_role: "member",
  },
  {
    action: "org.secret.deleted",
    target_name: "MISSING_TOKEN",
    changes: [],
    outcome: "failure",
  },
  {
    action: "service_account.created",
    category: "service_account",
    target_type: "service_account",
    target_name: "ci-bot",
    changes: [],
  },
  {
    action: "service_account.disabled",
    category: "service_account",
    target_type: "service_account",
    target_name: "ci-bot",
    changes: [],
  },
  // A service account secret is named, and its value is never recorded.
  {
    action: "service_account.secret.set",
    category: "service_account",
    target_type: "service_account",
    target_name: "ci-bot",
    changes: [{ field: "GITHUB_TOKEN" }],
  },
  {
    action: "api_key.created",
    category: "api_key",
    target_type: "api_key",
    target_name: "ci-deploy",
    changes: [
      { field: "token_role", old: null, new: "read_only" },
      { field: "expires_at", old: null, new: "2027-03-01T00:00:00+00:00" },
    ],
  },
  {
    action: "org.member.role_changed",
    category: "member",
    target_type: "org_member",
    target_name: "carol@acme.org",
    changes: [{ field: "role", old: "member", new: "admin" }],
  },
  {
    action: "org.member.invited",
    category: "member",
    target_type: "org_invitation",
    target_name: "dave@acme.org",
    changes: [{ field: "role", old: null, new: "member" }],
  },
  // A person who joins while signing in is the actor, and has no session yet.
  {
    action: "org.member.joined",
    category: "member",
    target_type: "org_member",
    target_name: "erin@acme.org",
    changes: [{ field: "role", old: null, new: "member" }],
    actor_email: "erin@acme.org",
    actor_role: "member",
    auth_method: null,
  },
  {
    action: "org.updated",
    category: "organization",
    target_type: "org",
    target_name: "Acme Corp",
    changes: [{ field: "name", old: "Acme", new: "Acme Corp" }],
  },
  // A sign-in names the identity provider. A refused one has no actor.
  {
    action: "auth.login.succeeded",
    category: "auth",
    target_type: "user",
    target_name: "erin@acme.org",
    changes: [],
    actor_email: "erin@acme.org",
    actor_role: "member",
    auth_method: null,
    metadata: { identity_provider: "Okta" },
  },
  {
    action: "auth.login.failed",
    category: "auth",
    outcome: "failure",
    target_type: "user",
    target_name: "dave@acme.org",
    changes: [],
    actor_type: "anonymous",
    actor_user_id: null,
    actor_email: null,
    actor_role: null,
    auth_method: null,
    metadata: {
      identity_provider: "Login with Password",
      reason: "invalid_credentials",
    },
  },
  // A new default model with a new API key: the key is named, never shown.
  {
    action: "org.updated",
    category: "organization",
    target_type: "org",
    target_name: "Acme Corp",
    changes: [
      {
        field: "agent_settings.llm.model",
        old: "anthropic/claude-sonnet-4",
        new: "openai/gpt-5",
      },
      { field: "llm_api_key" },
    ],
  },
  {
    action: "org.budget.updated",
    category: "budget",
    target_type: "org_budget",
    target_name: "Organization budget",
    changes: [{ field: "monthly_limit", old: 500, new: 800 }],
  },
  {
    action: "org.budget.override.set",
    category: "budget",
    target_type: "org_budget_override",
    target_name: "carol@acme.org",
    changes: [{ field: "monthly_limit", old: null, new: 50 }],
  },
  // What a Super Admin did to the organization. One who is not a member has
  // no role in it.
  {
    action: "org.status_changed",
    category: "organization",
    target_type: "org",
    target_name: "Acme Corp",
    changes: [{ field: "status", old: "suspended", new: "active" }],
    actor_email: "root@acme.org",
    actor_role: null,
  },
  {
    action: "org.member.added",
    category: "member",
    target_type: "org_member",
    target_name: "frank@acme.org",
    changes: [{ field: "role", old: null, new: "admin" }],
    actor_email: "root@acme.org",
    actor_role: null,
  },
  {
    action: "org.member.status_changed",
    category: "member",
    target_type: "org_member",
    target_name: "carol@acme.org",
    changes: [{ field: "status", old: "active", new: "inactive" }],
    actor_email: "root@acme.org",
    actor_role: null,
  },
  // A sign-up link is recorded by its email, never by its URL.
  {
    action: "user.signup_link.created",
    category: "user",
    target_type: "signup_link",
    target_name: "grace@acme.org",
    changes: [{ field: "role", old: null, new: "member" }],
    actor_email: "root@acme.org",
    actor_role: null,
  },
  {
    action: "integration.workspace.linked",
    category: "integration",
    target_type: "jira_workspace",
    target_name: "acme.atlassian.net",
    changes: [
      { field: "status", old: null, new: "active" },
      { field: "svc_acc_email", old: null, new: "openhands@acme.org" },
    ],
  },
  {
    action: "integration.webhook.installed",
    category: "integration",
    target_type: "integration_webhook",
    target_name: "gitlab/project/123",
    changes: [],
  },
  // An export names its format and the filters it used.
  {
    action: "audit_log.exported",
    category: "audit_log",
    target_type: "audit_log",
    target_id: null,
    target_name: "Audit log",
    changes: [],
    metadata: {
      format: "csv",
      filters: { category: "secret", search: "stripe" },
    },
  },
  // The automation service reports these. An edit names the changed fields.
  {
    action: "automation.updated",
    category: "automation",
    target_type: "automation",
    target_name: "Daily digest",
    changes: [{ field: "name" }, { field: "trigger" }],
    auth_method: null,
    ip: null,
    user_agent: null,
    source: "automations-service",
  },
  // The service turned the automation off by itself: there is no actor.
  {
    action: "automation.disabled",
    category: "automation",
    target_type: "automation",
    target_name: "Daily digest",
    changes: [],
    actor_type: "system",
    actor_user_id: null,
    actor_email: null,
    actor_role: null,
    auth_method: null,
    ip: null,
    user_agent: null,
    source: "automations-service",
  },
];

const NEWEST = Date.UTC(2026, 11, 1, 20, 41);
const HOUR_MS = 60 * 60 * 1000;

/** Sixty events, newest first: more than one page. */
const MOCK_AUDIT_EVENTS: AuditEvent[] = Array.from(
  { length: 60 },
  (_, index) => ({
    event_id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
    occurred_at: new Date(NEWEST - index * HOUR_MS).toISOString(),
    category: "secret",
    outcome: "success",
    actor_type: "user",
    actor_user_id: "99",
    actor_email: index % 3 === 0 ? "bob@acme.org" : "alice@acme.org",
    actor_role: index % 3 === 0 ? "owner" : "admin",
    auth_method: "session",
    target_type: "org_secret",
    target_id: SAMPLES[index % SAMPLES.length].target_name,
    metadata: {},
    ip: "203.0.113.9",
    user_agent: "Mozilla/5.0",
    request_id: String(index).padStart(32, "0"),
    source: "app",
    ...SAMPLES[index % SAMPLES.length],
  }),
);

const MOCK_ORGANIZATIONS = [
  { org_id: "2", org_name: "Acme Corp" },
  { org_id: "4", org_name: "All Hands AI" },
  { org_id: "3", org_name: "Beta LLC" },
];

/** What only a Super Admin does: it has no organization, or outlives its own. */
const INSTANCE_SAMPLES: Partial<AuditEvent>[] = [
  {
    action: "instance.proxy_allowlist.created",
    category: "proxy",
    target_type: "proxy_allowlist_entry",
    target_name: "https://mcp.corp.example:443/mcp",
    changes: [{ field: "host_pattern", old: null, new: "mcp.corp.example" }],
    org_id: null,
    org_name: null,
  },
  {
    action: "instance.audit_log_retention.updated",
    category: "instance",
    target_type: "instance_setting",
    target_name: "Audit log retention",
    changes: [{ field: "audit_log_retention_days", old: 365, new: 730 }],
    org_id: null,
    org_name: null,
  },
  // A deleted organization keeps the name it had.
  {
    action: "org.deleted",
    category: "organization",
    target_type: "org",
    target_name: "Initech Sandbox",
    changes: [],
    org_id: "9",
    org_name: "Initech Sandbox",
  },
];

/** The events of every organization, with a Super Admin's own on top. */
const MOCK_INSTANCE_AUDIT_EVENTS: AuditEvent[] = [
  ...INSTANCE_SAMPLES.map((sample, index) => ({
    ...MOCK_AUDIT_EVENTS[0],
    event_id: `00000000-0000-4000-9000-${String(index).padStart(12, "0")}`,
    actor_email: "root@acme.org",
    actor_role: "superadmin",
    target_id: sample.target_name ?? null,
    ...sample,
  })),
  ...MOCK_AUDIT_EVENTS.map((event, index) => ({
    ...event,
    ...MOCK_ORGANIZATIONS[index % MOCK_ORGANIZATIONS.length],
  })),
];

/**
 * The names the organization secret that is named `name` now has had. The
 * real API also leaves out an earlier secret that had one of these names.
 */
const secretNames = (name: string) => [
  name,
  ...MOCK_AUDIT_EVENTS.filter((event) => event.target_id === name).flatMap(
    (event) =>
      event.changes
        .filter((change) => change.field === "name")
        .map((change) => change.old),
  ),
];

const isSecretChange = (event: AuditEvent) =>
  event.target_type === "org_secret" && event.outcome === "success";

/** The secrets of the mock events, each with its newest change. */
const MOCK_SECRET_SUMMARIES: OrgSecretAuditSummary[] = [
  ...new Set(
    MOCK_AUDIT_EVENTS.filter(isSecretChange).map((event) => event.target_id),
  ),
].flatMap((name) => {
  const changes = MOCK_AUDIT_EVENTS.filter(
    (event) => isSecretChange(event) && event.target_id === name,
  );
  return !name || changes[0].action === "org.secret.deleted"
    ? []
    : {
        name,
        created:
          changes.find((event) => event.action === "org.secret.created") ??
          null,
        last_changed: changes[0],
      };
});

/** The filters both event lists of the real API take. */
const matchesFilters = (event: AuditEvent, searchParams: URLSearchParams) => {
  const secretHistory = searchParams.get("secret_history");
  const from = searchParams.get("occurred_at__gte");
  const before = searchParams.get("occurred_at__lt");
  const actorEmail = searchParams.get("actor_email")?.toLowerCase();
  const search = searchParams.get("search")?.toLowerCase();
  const occurredAt = Date.parse(event.occurred_at);
  return (
    (
      ["category", "action", "outcome", "target_type", "target_id"] as const
    ).every(
      (name) =>
        !searchParams.get(name) || event[name] === searchParams.get(name),
    ) &&
    (!secretHistory ||
      (event.target_type === "org_secret" &&
        secretNames(secretHistory).includes(event.target_id))) &&
    (!from || occurredAt >= Date.parse(from)) &&
    (!before || occurredAt < Date.parse(before)) &&
    (!actorEmail || event.actor_email?.toLowerCase() === actorEmail) &&
    (!search ||
      [event.actor_email, event.target_name].some((text) =>
        text?.toLowerCase().includes(search),
      ))
  );
};

export const AUDIT_LOG_HANDLERS = [
  // The same offset paging as below, with the filters of the real API.
  http.get("/api/admin/audit-events", ({ request }) => {
    const { searchParams } = new URL(request.url);
    const orgId = searchParams.get("org_id");
    const actorRole = searchParams.get("actor_role");
    const events = MOCK_INSTANCE_AUDIT_EVENTS.filter(
      (event) =>
        (searchParams.get("instance_only") !== "true" || !event.org_id) &&
        (!orgId || event.org_id === orgId) &&
        (!actorRole || event.actor_role === actorRole) &&
        matchesFilters(event, searchParams),
    );
    const start = Number(searchParams.get("page_id") ?? 0);
    const end = start + Number(searchParams.get("limit") ?? 50);
    const page: AuditEventPage = {
      items: events.slice(start, end),
      next_page_id: end < events.length ? String(end) : null,
    };
    return HttpResponse.json(page);
  }),

  // The mock pages by offset; the real API pages by the last event's id.
  http.get("/api/organizations/:orgId/audit-events", ({ request }) => {
    const { searchParams } = new URL(request.url);
    const events = MOCK_AUDIT_EVENTS.filter((event) =>
      matchesFilters(event, searchParams),
    );
    const start = Number(searchParams.get("page_id") ?? 0);
    const end = start + Number(searchParams.get("limit") ?? 50);
    const page: AuditEventPage = {
      items: events.slice(start, end),
      next_page_id: end < events.length ? String(end) : null,
    };
    return HttpResponse.json(page);
  }),

  http.get("/api/organizations/:orgId/audit-events/secrets", () =>
    HttpResponse.json({ items: MOCK_SECRET_SUMMARIES }),
  ),

  http.get("/api/admin/audit-log-retention", () =>
    HttpResponse.json({ retention_days: 365 }),
  ),

  // The mock answers with the value it was sent and does not keep it.
  http.put("/api/admin/audit-log-retention", async ({ request }) =>
    HttpResponse.json(await request.json()),
  ),
];
