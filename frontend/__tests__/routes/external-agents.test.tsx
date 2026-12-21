import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createRoutesStub } from "react-router";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import OptionService from "#/api/option-service/option-service.api";
import type {
  ExternalAgentGrant,
  ExternalAgentsOrgState,
  ExternalAgentsPolicy,
} from "#/api/organization-service/external-agents.api";
import { server } from "#/mocks/node";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";
import ConnectAgentsScreen from "#/routes/connect-agents";
import ExternalAgentsAdminScreen from "#/routes/external-agents-admin";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";

const ORG_ID = "org-1";
const BASE = `/api/organizations/${ORG_ID}/external-agents`;
const MCP_URL = "https://app.example.com/external-mcp/mcp";

const grant = (
  id: string,
  email: string,
  client_id: ExternalAgentGrant["client_id"],
): ExternalAgentGrant => ({
  id,
  user_email: email,
  client_id,
  created_at: "2026-12-17T12:00:00Z",
  last_used_at: "2026-12-18T12:00:00Z",
});

interface Backend {
  state: ExternalAgentsOrgState;
  grants: ExternalAgentGrant[];
  puts: ExternalAgentsPolicy[];
  revoked: string[];
  revokedAll: number;
  grantQueries: URLSearchParams[];
  mineQueries: URLSearchParams[];
}

function serve(
  state: Partial<ExternalAgentsOrgState> = {},
  grants: ExternalAgentGrant[] = [],
): Backend {
  const backend: Backend = {
    state: {
      enabled: true,
      clients: ["claude-code", "codex", "chatgpt"],
      mcp_url: MCP_URL,
      ...state,
    },
    grants,
    puts: [],
    revoked: [],
    revokedAll: 0,
    grantQueries: [],
    mineQueries: [],
  };
  server.use(
    http.get(BASE, () => HttpResponse.json(backend.state)),
    http.put(BASE, async ({ request }) => {
      const body = (await request.json()) as ExternalAgentsPolicy;
      backend.puts.push(body);
      backend.state = { ...backend.state, ...body };
      return HttpResponse.json(backend.state);
    }),
    http.get(`${BASE}/grants/mine`, ({ request }) => {
      backend.mineQueries.push(new URL(request.url).searchParams);
      return HttpResponse.json({
        items: backend.grants,
        total: backend.grants.length,
      });
    }),
    http.get(`${BASE}/grants`, ({ request }) => {
      const query = new URL(request.url).searchParams;
      backend.grantQueries.push(query);
      const email = (query.get("email") ?? "").toLowerCase();
      const client = query.get("client");
      const matching = backend.grants.filter(
        (g) =>
          g.user_email.toLowerCase().includes(email) &&
          (!client || g.client_id === client),
      );
      return HttpResponse.json({ items: matching, total: matching.length });
    }),
    http.delete(`${BASE}/grants/:grantId`, ({ params }) => {
      backend.revoked.push(String(params.grantId));
      backend.grants = backend.grants.filter((g) => g.id !== params.grantId);
      return new HttpResponse(null, { status: 204 });
    }),
    http.delete(`${BASE}/grants`, () => {
      backend.revokedAll += 1;
      backend.grants = [];
      return new HttpResponse(null, { status: 204 });
    }),
  );
  return backend;
}

function renderPage(path: string, Component: React.ComponentType) {
  const config = createMockWebClientConfig({ app_mode: "saas" });
  config.feature_flags.enable_external_mcp = true;
  vi.spyOn(OptionService, "getConfig").mockResolvedValue(config);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const RouterStub = createRoutesStub([{ path, Component }]);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterStub initialEntries={[path]} />
    </QueryClientProvider>,
  );
}

const renderAdmin = () =>
  renderPage("/settings/external-agents", ExternalAgentsAdminScreen);
const renderMember = () =>
  renderPage("/settings/connect-agents", ConnectAgentsScreen);

describe("External Agents admin page", () => {
  beforeEach(() => {
    useSelectedOrganizationStore.setState({ organizationId: ORG_ID });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shows what the org saved", async () => {
    serve({ enabled: true, clients: ["codex"] });

    renderAdmin();

    expect(await screen.findByTestId("external-agents-admin")).toBeVisible();
    await waitFor(() =>
      expect(screen.getByTestId("external-agents-client-codex")).toBeChecked(),
    );
    expect(
      screen.getByTestId("external-agents-client-claude-code"),
    ).not.toBeChecked();
    expect(
      screen.getByTestId("external-agents-client-chatgpt"),
    ).not.toBeChecked();
  });

  it("warns the admin when the endpoint is not served", async () => {
    serve({ mcp_url: null });

    renderAdmin();

    expect(
      await screen.findByTestId("external-agents-not-configured"),
    ).toBeVisible();
  });

  it("does not warn when the endpoint is served", async () => {
    serve({});

    renderAdmin();

    expect(await screen.findByTestId("external-agents-admin")).toBeVisible();
    expect(
      screen.queryByTestId("external-agents-not-configured"),
    ).not.toBeInTheDocument();
  });

  it("keeps Save disabled until something changes", async () => {
    serve();
    renderAdmin();

    const save = await screen.findByTestId("external-agents-save");

    expect(save).toBeDisabled();
  });

  it("saves the picked agents with the org switch", async () => {
    const backend = serve({ enabled: false, clients: [] });
    const user = userEvent.setup();
    renderAdmin();

    await user.click(await screen.findByTestId("external-agents-enabled"));
    await user.click(screen.getByTestId("external-agents-client-claude-code"));
    await user.click(screen.getByTestId("external-agents-client-codex"));
    await user.click(screen.getByTestId("external-agents-save"));

    await waitFor(() => expect(backend.puts).toHaveLength(1));
    expect(backend.puts[0]).toEqual({
      enabled: true,
      clients: ["claude-code", "codex"],
    });
    await waitFor(() =>
      expect(screen.getByTestId("external-agents-save")).toBeDisabled(),
    );
  });

  it("does not send the connection URL back with the policy", async () => {
    const backend = serve({ enabled: false, clients: [] });
    const user = userEvent.setup();
    renderAdmin();

    await user.click(await screen.findByTestId("external-agents-enabled"));
    await user.click(screen.getByTestId("external-agents-save"));

    await waitFor(() => expect(backend.puts).toHaveLength(1));
    expect(Object.keys(backend.puts[0]).sort()).toEqual(["clients", "enabled"]);
  });

  it("lists every connected agent from the server's page", async () => {
    const backend = serve({}, [
      grant("g1", "a@acme.org", "codex"),
      grant("g2", "b@acme.org", "chatgpt"),
    ]);

    renderAdmin();

    await waitFor(() =>
      expect(screen.getAllByTestId("external-agent-grant")).toHaveLength(2),
    );
    const counted = backend.grantQueries.filter((q) => q.get("limit") === "25");
    expect(counted.length).toBeGreaterThan(0);
  });

  it("asks the server to filter by email and agent", async () => {
    const backend = serve({}, [
      grant("g1", "alex@acme.org", "codex"),
      grant("g2", "blair@acme.org", "codex"),
      grant("g3", "alex@acme.org", "chatgpt"),
    ]);
    const user = userEvent.setup();
    renderAdmin();
    await screen.findAllByTestId("external-agent-grant");

    await user.type(screen.getByTestId("external-agents-email-filter"), "alex");
    await user.selectOptions(
      screen.getByTestId("external-agents-client-filter"),
      "codex",
    );

    await waitFor(() =>
      expect(screen.getAllByTestId("external-agent-grant")).toHaveLength(1),
    );
    const last = backend.grantQueries[backend.grantQueries.length - 1];
    expect(last.get("email")).toBe("alex");
    expect(last.get("client")).toBe("codex");
    expect(last.get("scope")).toBeNull();
  });

  it("revokes one connection", async () => {
    const backend = serve({}, [
      grant("g1", "a@acme.org", "codex"),
      grant("g2", "b@acme.org", "chatgpt"),
    ]);
    const user = userEvent.setup();
    renderAdmin();

    await user.click(await screen.findByTestId("external-agent-revoke-g1"));

    await waitFor(() => expect(backend.revoked).toEqual(["g1"]));
    await waitFor(() =>
      expect(screen.getAllByTestId("external-agent-grant")).toHaveLength(1),
    );
  });

  it("asks before revoking everything and names the org-wide count", async () => {
    const backend = serve({}, [
      grant("g1", "a@acme.org", "codex"),
      grant("g2", "b@acme.org", "chatgpt"),
      grant("g3", "c@acme.org", "claude-code"),
    ]);
    const user = userEvent.setup();
    renderAdmin();
    await screen.findAllByTestId("external-agent-grant");

    await user.click(screen.getByTestId("external-agents-revoke-all"));

    expect(backend.revokedAll).toBe(0);
    expect(
      await screen.findByText("EXTERNAL_AGENTS$REVOKE_ALL_TITLE"),
    ).toBeInTheDocument();
    const orgWide = backend.grantQueries.filter(
      (q) => q.get("limit") === "1" && !q.has("email") && !q.has("client"),
    );
    expect(orgWide.length).toBeGreaterThan(0);
    await user.click(screen.getByTestId("external-agents-revoke-all-confirm"));
    await waitFor(() => expect(backend.revokedAll).toBe(1));
  });

  it("disables Revoke all when nobody is connected", async () => {
    serve({}, []);
    renderAdmin();

    const button = await screen.findByTestId("external-agents-revoke-all");

    expect(button).toBeDisabled();
    expect(await screen.findByTestId("external-agents-empty")).toBeVisible();
  });
});

describe("Connect agents page", () => {
  beforeEach(() => {
    useSelectedOrganizationStore.setState({ organizationId: ORG_ID });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shows the connection URL and a setup command for each allowed agent", async () => {
    serve({ clients: ["claude-code", "codex"] });

    renderMember();

    const url = await screen.findByTestId("connect-agents-url");
    expect(url).toHaveTextContent(MCP_URL);
    expect(
      screen.getByTestId("connect-agents-claude-code-command"),
    ).toHaveTextContent(
      `claude mcp add --transport http --client-id claude-code openhands ${MCP_URL}`,
    );
    expect(
      screen.getByTestId("connect-agents-codex-command"),
    ).toHaveTextContent(
      `codex mcp add openhands --url ${MCP_URL} --oauth-client-id codex`,
    );
    expect(
      screen.queryByTestId("connect-agents-chatgpt"),
    ).not.toBeInTheDocument();
  });

  it("gives ChatGPT steps instead of a command", async () => {
    serve({ clients: ["chatgpt"] });

    renderMember();

    const chatgpt = await screen.findByTestId("connect-agents-chatgpt");
    expect(
      within(chatgpt).queryByTestId("connect-agents-chatgpt-command"),
    ).not.toBeInTheDocument();
  });

  it("explains, instead of giving commands, when the endpoint is not served", async () => {
    serve({ mcp_url: null });

    renderMember();

    expect(
      await screen.findByTestId("connect-agents-not-configured"),
    ).toBeVisible();
    expect(screen.queryByTestId("connect-agents")).not.toBeInTheDocument();
  });

  it("lists only the caller's own connections, from the personal endpoint", async () => {
    const backend = serve({}, [grant("mine-1", "me@acme.org", "codex")]);

    renderMember();

    await waitFor(() =>
      expect(screen.getAllByTestId("external-agent-grant")).toHaveLength(1),
    );
    expect(backend.mineQueries.length).toBeGreaterThan(0);
    expect(backend.grantQueries).toHaveLength(0);
    expect(backend.mineQueries[0].has("scope")).toBe(false);
  });

  it("revokes the member's own connection", async () => {
    const backend = serve({}, [grant("mine-1", "me@acme.org", "codex")]);
    const user = userEvent.setup();
    renderMember();

    await user.click(await screen.findByTestId("external-agent-revoke-mine-1"));

    await waitFor(() => expect(backend.revoked).toEqual(["mine-1"]));
  });
});
