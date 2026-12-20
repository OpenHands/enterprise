import { http, HttpResponse } from "msw";
import type {
  ExternalAgentGrant,
  ExternalAgentsPolicy,
} from "#/api/organization-service/external-agents.api";

const MOCK_USER_EMAIL = "me@acme.org";

interface MockExternalAgentsState {
  policy: ExternalAgentsPolicy;
  grants: ExternalAgentGrant[];
}

const MOCK_CLIENTS = ["claude-code", "codex", "chatgpt"] as const;

/** Enough members to need several pages. */
const manyMembers = (): ExternalAgentGrant[] =>
  Array.from({ length: 137 }, (_, index) => ({
    id: `grant-bulk-${index}`,
    user_email: `member${String(index + 1).padStart(3, "0")}@acme.org`,
    client_id: MOCK_CLIENTS[index % MOCK_CLIENTS.length],
    created_at: "2026-12-17T12:00:00Z",
    last_used_at: "2026-12-18T12:00:00Z",
  }));

const createState = (): MockExternalAgentsState => ({
  policy: {
    enabled: true,
    clients: ["claude-code", "codex", "chatgpt"],
  },
  grants: [
    ...manyMembers(),
    {
      id: "grant-1",
      user_email: MOCK_USER_EMAIL,
      client_id: "claude-code",
      created_at: "2026-12-16T15:04:00Z",
      last_used_at: "2026-12-19T09:12:00Z",
    },
    {
      id: "grant-2",
      user_email: "riley@acme.org",
      client_id: "codex",
      created_at: "2026-12-18T10:30:00Z",
      last_used_at: "2026-12-18T16:45:00Z",
    },
    {
      id: "grant-3",
      user_email: "sam@acme.org",
      client_id: "chatgpt",
      created_at: "2026-12-19T08:00:00Z",
      last_used_at: "2026-12-19T08:00:00Z",
    },
  ],
});

const stateByOrgId = new Map<string, MockExternalAgentsState>();

const getState = (orgId: string): MockExternalAgentsState => {
  let state = stateByOrgId.get(orgId);
  if (!state) {
    state = createState();
    stateByOrgId.set(orgId, state);
  }
  return state;
};

export const resetExternalAgentsMockData = () => stateByOrgId.clear();

const orgState = (orgId: string, request: Request) => ({
  ...getState(orgId).policy,
  mcp_url: `${new URL(request.url).origin}/external-mcp/mcp`,
});

const BASE = "/api/organizations/:orgId/external-agents";

export const EXTERNAL_AGENTS_HANDLERS = [
  http.get(BASE, ({ params, request }) =>
    HttpResponse.json(orgState(String(params.orgId), request)),
  ),

  http.put(BASE, async ({ params, request }) => {
    const orgId = String(params.orgId);
    getState(orgId).policy = (await request.json()) as ExternalAgentsPolicy;
    return HttpResponse.json(orgState(orgId, request));
  }),

  http.get(`${BASE}/grants/mine`, ({ params, request }) => {
    const { grants } = getState(String(params.orgId));
    const query = new URL(request.url).searchParams;
    const page = Number(query.get("page") ?? 1);
    const limit = Number(query.get("limit") ?? 20);
    const mine = grants.filter((grant) => grant.user_email === MOCK_USER_EMAIL);
    return HttpResponse.json({
      items: mine.slice((page - 1) * limit, page * limit),
      total: mine.length,
    });
  }),

  http.get(`${BASE}/grants`, ({ params, request }) => {
    const { grants } = getState(String(params.orgId));
    const query = new URL(request.url).searchParams;
    const email = (query.get("email") ?? "").toLowerCase();
    const client = query.get("client");
    const page = Number(query.get("page") ?? 1);
    const limit = Number(query.get("limit") ?? 25);
    const matching = grants.filter(
      (grant) =>
        grant.user_email.toLowerCase().includes(email) &&
        (!client || grant.client_id === client),
    );
    return HttpResponse.json({
      items: matching.slice((page - 1) * limit, page * limit),
      total: matching.length,
    });
  }),

  http.delete(`${BASE}/grants/:grantId`, ({ params }) => {
    const state = getState(String(params.orgId));
    state.grants = state.grants.filter((grant) => grant.id !== params.grantId);
    return new HttpResponse(null, { status: 204 });
  }),

  http.delete(`${BASE}/grants`, ({ params }) => {
    getState(String(params.orgId)).grants = [];
    return new HttpResponse(null, { status: 204 });
  }),
];
