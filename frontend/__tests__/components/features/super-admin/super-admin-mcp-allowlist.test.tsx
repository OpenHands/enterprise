import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoutesStub } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mcpAllowlistService } from "#/api/mcp-allowlist-service/mcp-allowlist-service.api";
import type { McpAllowlistEntry } from "#/api/mcp-allowlist-service/mcp-allowlist.types";
import { SuperAdminMcpAllowlist } from "#/components/features/super-admin/super-admin-mcp-allowlist";

const ATLASSIAN: McpAllowlistEntry = {
  id: 1,
  scheme: "https",
  host_pattern: "mcp.atlassian.com",
  port: 443,
  path_prefix: "/",
  description: "Atlassian Rovo",
  enabled: true,
  created_by: null,
  updated_by: null,
  created_at: "2026-12-09T00:00:00Z",
  updated_at: "2026-12-09T00:00:00Z",
};

const CLOUDFLARE: McpAllowlistEntry = {
  ...ATLASSIAN,
  id: 2,
  host_pattern: "*.mcp.cloudflare.com",
  description: "Cloudflare",
  enabled: false,
};

const INTERNAL: McpAllowlistEntry = {
  ...ATLASSIAN,
  id: 3,
  scheme: "http",
  host_pattern: "10.0.0.5",
  port: 8080,
  path_prefix: "/mcp",
  description: null,
};

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const RouterStub = createRoutesStub([
    { path: "/super-admin/mcp-servers", Component: SuperAdminMcpAllowlist },
  ]);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterStub initialEntries={["/super-admin/mcp-servers"]} />
    </QueryClientProvider>,
  );
}

const page = (items: McpAllowlistEntry[], total = items.length) => ({
  items,
  total,
  current_page: 1,
  per_page: 20,
});

async function openRowMenu(
  user: ReturnType<typeof userEvent.setup>,
  id: number,
) {
  await user.click(
    await screen.findByTestId(`super-admin-mcp-allowlist-actions-${id}`),
  );
}

describe("Super Admin MCP server allowlist page", () => {
  beforeEach(() => {
    vi.spyOn(mcpAllowlistService, "listEntries").mockResolvedValue(
      page([ATLASSIAN, CLOUDFLARE, INTERNAL]),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("lists each entry with its host, path, port, description and status", async () => {
    renderPage();

    const atlassian = (await screen.findByText("mcp.atlassian.com")).closest(
      "tr",
    )!;
    expect(within(atlassian).getByText("Atlassian Rovo")).toBeInTheDocument();
    expect(within(atlassian).getByText("443")).toBeInTheDocument();
    expect(
      within(atlassian).getByText("SUPER_ADMIN$MCP_ALLOWLIST_STATUS_ENABLED"),
    ).toBeInTheDocument();

    const cloudflare = screen.getByText("*.mcp.cloudflare.com").closest("tr")!;
    expect(
      within(cloudflare).getByText("SUPER_ADMIN$MCP_ALLOWLIST_STATUS_DISABLED"),
    ).toBeInTheDocument();
  });

  it("marks a plain HTTP entry", async () => {
    renderPage();

    const internal = (await screen.findByText("http://10.0.0.5")).closest(
      "tr",
    )!;

    expect(within(internal).getByText("8080")).toBeInTheDocument();
    expect(within(internal).getByText("/mcp")).toBeInTheDocument();
  });

  it("shows an empty state", async () => {
    vi.spyOn(mcpAllowlistService, "listEntries").mockResolvedValue(page([]));
    renderPage();

    expect(
      await screen.findByText("SUPER_ADMIN$EMPTY_MCP_ALLOWLIST"),
    ).toBeInTheDocument();
  });

  it("searches on the server and starts over at the first page", async () => {
    const user = userEvent.setup();
    const list = vi.spyOn(mcpAllowlistService, "listEntries");
    renderPage();
    await screen.findByText("mcp.atlassian.com");

    await user.type(
      screen.getByTestId("super-admin-mcp-allowlist-search"),
      "cloud",
    );

    await waitFor(() =>
      expect(list).toHaveBeenLastCalledWith({
        page: 1,
        limit: 20,
        q: "cloud",
      }),
    );
  });

  it("adds an entry from the form, defaulting to https and the scheme's port", async () => {
    const user = userEvent.setup();
    const create = vi
      .spyOn(mcpAllowlistService, "createEntry")
      .mockResolvedValue(ATLASSIAN);
    renderPage();

    await user.click(
      await screen.findByTestId("super-admin-add-mcp-allowlist-entry"),
    );
    expect(
      screen.getByTestId("super-admin-mcp-allowlist-modal-submit"),
    ).toBeDisabled();
    await user.type(
      screen.getByTestId("super-admin-mcp-allowlist-host"),
      " mcp.corp.example ",
    );
    await user.clear(screen.getByTestId("super-admin-mcp-allowlist-path"));
    await user.type(
      screen.getByTestId("super-admin-mcp-allowlist-description"),
      "Corp MCP",
    );
    await user.click(
      screen.getByTestId("super-admin-mcp-allowlist-modal-submit"),
    );

    await waitFor(() =>
      expect(create).toHaveBeenCalledExactlyOnceWith({
        scheme: "https",
        host_pattern: "mcp.corp.example",
        port: null,
        path_prefix: "/",
        description: "Corp MCP",
        enabled: true,
      }),
    );
    await waitFor(() =>
      expect(
        screen.queryByTestId("super-admin-mcp-allowlist-modal"),
      ).not.toBeInTheDocument(),
    );
  });

  it("keeps the form open when the server refuses the entry", async () => {
    const user = userEvent.setup();
    vi.spyOn(mcpAllowlistService, "createEntry").mockRejectedValue(
      new Error("A wildcard needs a domain under it."),
    );
    renderPage();

    await user.click(
      await screen.findByTestId("super-admin-add-mcp-allowlist-entry"),
    );
    await user.type(
      screen.getByTestId("super-admin-mcp-allowlist-host"),
      "*.com",
    );
    await user.click(
      screen.getByTestId("super-admin-mcp-allowlist-modal-submit"),
    );

    await waitFor(() =>
      expect(mcpAllowlistService.createEntry).toHaveBeenCalled(),
    );
    expect(
      screen.getByTestId("super-admin-mcp-allowlist-modal"),
    ).toBeInTheDocument();
  });

  it("edits an entry with its current values filled in", async () => {
    const user = userEvent.setup();
    const update = vi
      .spyOn(mcpAllowlistService, "updateEntry")
      .mockResolvedValue(INTERNAL);
    renderPage();

    await openRowMenu(user, 3);
    await user.click(screen.getByTestId("super-admin-mcp-allowlist-edit-3"));
    expect(screen.getByTestId("super-admin-mcp-allowlist-host")).toHaveValue(
      "10.0.0.5",
    );
    expect(screen.getByTestId("super-admin-mcp-allowlist-port")).toHaveValue(
      8080,
    );
    expect(screen.getByTestId("super-admin-mcp-allowlist-http")).toBeChecked();
    await user.clear(screen.getByTestId("super-admin-mcp-allowlist-path"));
    await user.type(
      screen.getByTestId("super-admin-mcp-allowlist-path"),
      "/v2",
    );
    await user.click(
      screen.getByTestId("super-admin-mcp-allowlist-modal-submit"),
    );

    await waitFor(() =>
      expect(update).toHaveBeenCalledExactlyOnceWith({
        id: 3,
        scheme: "http",
        host_pattern: "10.0.0.5",
        port: 8080,
        path_prefix: "/v2",
        description: null,
        enabled: true,
      }),
    );
  });

  it("disables an enabled entry and enables a disabled one from the row menu", async () => {
    const user = userEvent.setup();
    const update = vi
      .spyOn(mcpAllowlistService, "updateEntry")
      .mockResolvedValue(ATLASSIAN);
    renderPage();

    await openRowMenu(user, 1);
    await user.click(screen.getByTestId("super-admin-mcp-allowlist-toggle-1"));
    await waitFor(() =>
      expect(update).toHaveBeenLastCalledWith(
        expect.objectContaining({ id: 1, enabled: false }),
      ),
    );

    await openRowMenu(user, 2);
    await user.click(screen.getByTestId("super-admin-mcp-allowlist-toggle-2"));
    await waitFor(() =>
      expect(update).toHaveBeenLastCalledWith(
        expect.objectContaining({
          id: 2,
          host_pattern: "*.mcp.cloudflare.com",
          enabled: true,
        }),
      ),
    );
  });

  it("removes an entry after confirmation", async () => {
    const user = userEvent.setup();
    const remove = vi
      .spyOn(mcpAllowlistService, "deleteEntry")
      .mockResolvedValue();
    renderPage();

    await openRowMenu(user, 1);
    await user.click(screen.getByTestId("super-admin-mcp-allowlist-delete-1"));
    await user.click(
      screen.getByTestId("super-admin-mcp-allowlist-delete-confirm-submit"),
    );

    await waitFor(() =>
      expect(remove).toHaveBeenCalledExactlyOnceWith({ id: 1 }),
    );
    await waitFor(() =>
      expect(
        screen.queryByTestId("super-admin-mcp-allowlist-delete-confirm"),
      ).not.toBeInTheDocument(),
    );
  });

  it("does not remove an entry when the confirmation is cancelled", async () => {
    const user = userEvent.setup();
    const remove = vi.spyOn(mcpAllowlistService, "deleteEntry");
    renderPage();

    await openRowMenu(user, 1);
    await user.click(screen.getByTestId("super-admin-mcp-allowlist-delete-1"));
    await user.click(
      screen.getByTestId("super-admin-mcp-allowlist-delete-confirm-cancel"),
    );

    expect(remove).not.toHaveBeenCalled();
  });
});
