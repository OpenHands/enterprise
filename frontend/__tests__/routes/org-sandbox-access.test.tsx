import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createRoutesStub } from "react-router";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  SandboxAccess,
  SandboxAccessUpdate,
} from "#/api/sandbox-specs-service/org-sandbox-access-service.api";
import { server } from "#/mocks/node";
import OrgSandboxAccessScreen from "#/routes/org-sandbox-access";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";

const mockDisplayErrorToast = vi.hoisted(() => vi.fn());

vi.mock("#/utils/custom-toast-handlers", async (importOriginal) => ({
  ...(await importOriginal<typeof import("#/utils/custom-toast-handlers")>()),
  displayErrorToast: mockDisplayErrorToast,
}));

const ORG_ID = "org-1";
const ACCESS_URL = `/api/organizations/${ORG_ID}/sandbox-access`;

/** The OHE-4441 seed before any save: every granted spec allowed. */
const UNSAVED: SandboxAccess = {
  restricted: false,
  default_sandbox_spec_name: "standard",
  specs: [
    {
      id: "build-tools",
      display_name: "Build Tools",
      cpu: "4",
      memory: "8Gi",
      allowed: true,
      is_default: false,
    },
    {
      id: "data-science",
      display_name: "Data Science",
      cpu: null,
      memory: null,
      allowed: true,
      is_default: false,
    },
    {
      id: "standard",
      display_name: "Standard",
      cpu: "2",
      memory: "4Gi",
      allowed: true,
      is_default: true,
    },
  ],
};

function serve(access: SandboxAccess) {
  const puts: SandboxAccessUpdate[] = [];
  server.use(
    http.get(ACCESS_URL, () => HttpResponse.json(access)),
    http.put(ACCESS_URL, async ({ request }) => {
      const body = (await request.json()) as SandboxAccessUpdate;
      puts.push(body);
      return HttpResponse.json({
        restricted: body.allowed_sandbox_spec_names !== null,
        default_sandbox_spec_name: body.default_sandbox_spec_name,
        specs: access.specs.map((spec) => ({
          ...spec,
          allowed: body.allowed_sandbox_spec_names?.includes(spec.id) ?? true,
          is_default: spec.id === body.default_sandbox_spec_name,
        })),
      });
    }),
  );
  return puts;
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const RouterStub = createRoutesStub([
    { path: "/settings/sandbox-access", Component: OrgSandboxAccessScreen },
  ]);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterStub initialEntries={["/settings/sandbox-access"]} />
    </QueryClientProvider>,
  );
}

const checkbox = (id: string) =>
  screen.getByTestId(`org-sandbox-access-allow-${id}`);

describe("Org sandbox access route", () => {
  beforeEach(() => {
    useSelectedOrganizationStore.setState({ organizationId: ORG_ID });
  });

  afterEach(() => {
    mockDisplayErrorToast.mockClear();
  });

  it("lists every granted spec in a table with its resources", async () => {
    // Arrange
    serve(UNSAVED);

    // Act
    renderPage();

    // Assert
    const table = await screen.findByTestId("org-sandbox-access-table");
    const rows = within(table).getAllByTestId("org-sandbox-access-row");
    expect(rows.map((row) => row.textContent)).toEqual([
      expect.stringContaining("Build Tools"),
      expect.stringContaining("Data Science"),
      expect.stringContaining("Standard"),
    ]);
    expect(within(rows[0]).getByText(/8Gi/)).toBeInTheDocument();
    expect(within(rows[1]).getByText("-")).toBeInTheDocument();
    // Each checkbox is named by its spec.
    expect(
      screen.getByRole("checkbox", { name: "Data Science" }),
    ).toBeChecked();
  });

  it("offers no way to create, edit or delete a sandbox spec", async () => {
    // Arrange
    serve(UNSAVED);

    // Act
    renderPage();
    await screen.findByTestId("org-sandbox-access-table");

    // Assert: Save is the one action.
    const labels = screen
      .getAllByRole("button")
      .map((button) => button.textContent);
    expect(labels).not.toContain("BUTTON$EDIT");
    expect(labels).not.toContain("BUTTON$DELETE");
    expect(labels).not.toContain("SUPER_ADMIN$ADD_SANDBOX_SPEC");
    expect(labels).toContain("SETTINGS$SAVE_CHANGES");
  });

  it("locks the default row and says why", async () => {
    // Arrange
    serve(UNSAVED);

    // Act
    renderPage();
    await screen.findByTestId("org-sandbox-access-table");

    // Assert
    const standard = checkbox("standard");
    expect(standard).toBeChecked();
    expect(standard).toBeDisabled();
    expect(standard).toHaveAccessibleDescription(
      "ORG_SANDBOX_ACCESS$DEFAULT_LOCKED",
    );
    expect(checkbox("data-science")).toBeEnabled();
  });

  it("saves the allowed specs and the default together", async () => {
    // Arrange
    const puts = serve(UNSAVED);
    const user = userEvent.setup();
    renderPage();
    await screen.findByTestId("org-sandbox-access-table");
    const save = screen.getByTestId("org-sandbox-access-save");
    expect(save).toBeDisabled();

    // Act: exclude Data Science.
    await user.click(checkbox("data-science"));
    await user.click(save);

    // Assert
    await waitFor(() =>
      expect(puts).toEqual([
        {
          allowed_sandbox_spec_names: ["build-tools", "standard"],
          default_sandbox_spec_name: "standard",
        },
      ]),
    );
    await waitFor(() => expect(checkbox("data-science")).not.toBeChecked());
  });

  it.each([false, true])(
    "preserves the saved restriction when only the default changes (restricted=%s)",
    async (restricted) => {
      const puts = serve({ ...UNSAVED, restricted });
      const user = userEvent.setup();
      renderPage();
      await screen.findByTestId("org-sandbox-access-table");

      await user.click(screen.getByTestId("org-sandbox-access-default"));
      await user.click(
        await screen.findByRole("option", { name: "Build Tools" }),
      );
      await user.click(screen.getByTestId("org-sandbox-access-save"));

      await waitFor(() =>
        expect(puts).toEqual([
          {
            allowed_sandbox_spec_names: restricted
              ? ["build-tools", "data-science", "standard"]
              : null,
            default_sandbox_spec_name: "build-tools",
          },
        ]),
      );
    },
  );

  it("lets the default be excluded once another is chosen", async () => {
    // Arrange
    const puts = serve(UNSAVED);
    const user = userEvent.setup();
    renderPage();
    await screen.findByTestId("org-sandbox-access-table");

    // Act
    await user.click(screen.getByTestId("org-sandbox-access-default"));
    await user.click(
      await screen.findByRole("option", { name: "Build Tools" }),
    );
    await waitFor(() => expect(checkbox("standard")).toBeEnabled());
    await user.click(checkbox("standard"));
    await user.click(screen.getByTestId("org-sandbox-access-save"));

    // Assert
    await waitFor(() =>
      expect(puts).toEqual([
        {
          allowed_sandbox_spec_names: ["build-tools", "data-science"],
          default_sandbox_spec_name: "build-tools",
        },
      ]),
    );
  });

  it("does not save without a default", async () => {
    // Arrange: e.g. the saved default lost its grant.
    serve({
      ...UNSAVED,
      default_sandbox_spec_name: null,
      specs: UNSAVED.specs.map((spec) => ({ ...spec, is_default: false })),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByTestId("org-sandbox-access-table");

    // Act
    await user.click(checkbox("data-science"));

    // Assert
    expect(screen.getByTestId("org-sandbox-access-save")).toBeDisabled();
    expect(screen.getByTestId("org-sandbox-access-invalid")).toHaveTextContent(
      "ORG_SANDBOX_ACCESS$DEFAULT_REQUIRED",
    );
  });

  it("shows the server's refusal", async () => {
    // Arrange
    serve(UNSAVED);
    server.use(
      http.put(ACCESS_URL, () =>
        HttpResponse.json(
          { detail: "Sandbox specs not available to this organization: x" },
          { status: 422 },
        ),
      ),
    );
    const user = userEvent.setup();
    renderPage();
    await screen.findByTestId("org-sandbox-access-table");

    // Act
    await user.click(checkbox("data-science"));
    await user.click(screen.getByTestId("org-sandbox-access-save"));

    // Assert
    await waitFor(() =>
      expect(mockDisplayErrorToast).toHaveBeenCalledWith(
        "Sandbox specs not available to this organization: x",
      ),
    );
  });

  it("says when no spec is shared with the organization", async () => {
    // Arrange
    serve({ restricted: false, default_sandbox_spec_name: null, specs: [] });

    // Act
    renderPage();

    // Assert
    expect(
      await screen.findByTestId("org-sandbox-access-empty"),
    ).toHaveTextContent("ORG_SANDBOX_ACCESS$EMPTY");
    expect(
      screen.queryByTestId("org-sandbox-access-save"),
    ).not.toBeInTheDocument();
  });
});
