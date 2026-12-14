import { http, HttpResponse } from "msw";
import type {
  AuditEvent,
  AuditEventPage,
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
    source: "app",
    ...SAMPLES[index % SAMPLES.length],
  }),
);

export const AUDIT_LOG_HANDLERS = [
  // The mock pages by offset; the real API pages by the last event's id.
  http.get("/api/organizations/:orgId/audit-events", ({ request }) => {
    const { searchParams } = new URL(request.url);
    const start = Number(searchParams.get("page_id") ?? 0);
    const end = start + Number(searchParams.get("limit") ?? 50);
    const page: AuditEventPage = {
      items: MOCK_AUDIT_EVENTS.slice(start, end),
      next_page_id: end < MOCK_AUDIT_EVENTS.length ? String(end) : null,
    };
    return HttpResponse.json(page);
  }),
];
