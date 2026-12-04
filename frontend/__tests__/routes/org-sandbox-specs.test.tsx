import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createRoutesStub } from "react-router";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { OrgSandboxSpecLimits } from "#/api/sandbox-specs-service/org-sandbox-specs-service.api";
import type { SandboxSpec } from "#/api/sandbox-specs-service/sandbox-specs.types";
import { server } from "#/mocks/node";
import OrgSandboxSpecsScreen from "#/routes/org-sandbox-specs";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";

const mockDisplayErrorToast = vi.hoisted(() => vi.fn());

vi.mock("#/utils/custom-toast-handlers", async (importOriginal) => ({
  ...(await importOriginal<typeof import("#/utils/custom-toast-handlers")>()),
  displayErrorToast: mockDisplayErrorToast,
}));

const ORG_ID = "org-1";
const SPECS_URL = `/api/organizations/${ORG_ID}/sandbox-specs`;

const NO_LIMITS: OrgSandboxSpecLimits = {
  max_specs: null,
  max_warm_instances: null,
  max_cpu: null,
  max_memory: null,
  max_idle_seconds: null,
};

/** A spec of the org that a Super Admin has also tuned. */
const TEAM_SPEC: SandboxSpec = {
  name: "team",
  image: "ghcr.io/acme/agent-server:1",
  working_dir: "/workspace",
  command: [],
  args: [],
  environment: {},
  resources: {
    requests: { cpu: "1" },
    limits: { memory: "4Gi", ephemeral_storage: "20Gi" },
  },
  idle_seconds: 600,
  persistent_storage_size: "50Gi",
  count: 1,
  run_as_user: 10001,
  run_as_group: 10001,
  fs_group: 10001,
  fuse_s3_mount: null,
  source: "db",
  is_private: true,
};

function serveSpecs(
  configs: SandboxSpec[],
  limits: OrgSandboxSpecLimits = NO_LIMITS,
) {
  server.use(http.get(SPECS_URL, () => HttpResponse.json({ configs, limits })));
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const RouterStub = createRoutesStub([
    { path: "/settings/sandbox-specs", Component: OrgSandboxSpecsScreen },
  ]);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterStub initialEntries={["/settings/sandbox-specs"]} />
    </QueryClientProvider>,
  );
}

/** Opens the form for a new spec once the list has loaded. */
async function openNewSpecForm(user: ReturnType<typeof userEvent.setup>) {
  const add = screen.getByTestId("add-org-sandbox-spec");
  await waitFor(() => expect(add).toBeEnabled());
  await user.click(add);
  await screen.findByTestId("org-sandbox-spec-form");
}

describe("Org sandbox specs route", () => {
  beforeEach(() => {
    useSelectedOrganizationStore.setState({ organizationId: ORG_ID });
  });

  afterEach(() => {
    mockDisplayErrorToast.mockClear();
  });

  it("lists the organization's sandbox specs", async () => {
    // Arrange
    serveSpecs([TEAM_SPEC]);

    // Act
    renderPage();

    // Assert
    const row = await screen.findByTestId("org-sandbox-spec-item");
    expect(within(row).getByText("team")).toBeInTheDocument();
    expect(
      within(row).getByText("ghcr.io/acme/agent-server:1"),
    ).toBeInTheDocument();
  });

  it("says when the organization has no sandbox specs yet", async () => {
    // Arrange
    serveSpecs([]);

    // Act
    renderPage();

    // Assert
    expect(
      await screen.findByText("SUPER_ADMIN$EMPTY_SANDBOX_SPECS"),
    ).toBeInTheDocument();
  });

  it("creates a spec with only the fields an Org Admin may set", async () => {
    // Arrange
    serveSpecs([]);
    const posted: unknown[] = [];
    server.use(
      http.post(SPECS_URL, async ({ request }) => {
        posted.push(await request.json());
        return HttpResponse.json(TEAM_SPEC, { status: 201 });
      }),
    );
    const user = userEvent.setup();
    renderPage();
    await openNewSpecForm(user);

    // Act
    await user.type(screen.getByTestId("org-sandbox-spec-name"), "team");
    await user.type(
      screen.getByTestId("org-sandbox-spec-image"),
      "ghcr.io/acme/agent-server:1",
    );
    await user.click(screen.getByTestId("org-sandbox-spec-form-submit"));

    // Assert
    await waitFor(() =>
      expect(posted).toEqual([
        {
          name: "team",
          image: "ghcr.io/acme/agent-server:1",
          working_dir: "/home/openhands/workspace",
          command: [],
          args: [],
          environment: {},
          resources: null,
          idle_seconds: null,
          count: 0,
        },
      ]),
    );
    expect(
      await screen.findByTestId("org-sandbox-specs-settings"),
    ).toBeInTheDocument();
  });

  it("shows the API's reason when a spec is over a limit and keeps the form open", async () => {
    // Arrange
    const reason =
      "Warm instances 5 is above the maximum of 2 set by a Super Admin.";
    serveSpecs([], { ...NO_LIMITS, max_warm_instances: 2 });
    server.use(
      http.post(SPECS_URL, () =>
        HttpResponse.json({ detail: reason }, { status: 422 }),
      ),
    );
    const user = userEvent.setup();
    renderPage();
    await openNewSpecForm(user);

    // Act
    await user.type(screen.getByTestId("org-sandbox-spec-name"), "team");
    await user.type(screen.getByTestId("org-sandbox-spec-image"), "image:1");
    await user.type(screen.getByTestId("org-sandbox-spec-count"), "5");
    await user.click(screen.getByTestId("org-sandbox-spec-form-submit"));

    // Assert
    await waitFor(() =>
      expect(mockDisplayErrorToast).toHaveBeenCalledWith(reason),
    );
    expect(screen.getByTestId("org-sandbox-spec-form")).toBeInTheDocument();
  });

  it("marks only the limited fields with their maximum", async () => {
    // Arrange
    serveSpecs([], { ...NO_LIMITS, max_cpu: "4", max_warm_instances: 2 });
    const user = userEvent.setup();
    renderPage();

    // Act
    await openNewSpecForm(user);

    // Assert
    expect(
      screen.getByTestId("org-sandbox-spec-cpu-limit-hint"),
    ).toHaveTextContent("ORG_SANDBOX_SPECS$MAX_HINT");
    expect(
      screen.getByTestId("org-sandbox-spec-count-hint"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("org-sandbox-spec-memory-limit-hint"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("org-sandbox-spec-idle-seconds-hint"),
    ).not.toBeInTheDocument();
  });

  it("saves an edit without the fields only Super Admins set", async () => {
    // Arrange
    serveSpecs([TEAM_SPEC]);
    const saved: unknown[] = [];
    server.use(
      http.put(`${SPECS_URL}/:name`, async ({ params, request }) => {
        saved.push({ name: params.name, body: await request.json() });
        return HttpResponse.json(TEAM_SPEC);
      }),
    );
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId("edit-org-sandbox-spec"));
    const image = await screen.findByTestId("org-sandbox-spec-image");

    // Act
    await user.clear(image);
    await user.type(image, "ghcr.io/acme/agent-server:2");
    await user.click(screen.getByTestId("org-sandbox-spec-form-submit"));

    // Assert
    await waitFor(() =>
      expect(saved).toEqual([
        {
          name: "team",
          body: {
            image: "ghcr.io/acme/agent-server:2",
            working_dir: "/workspace",
            command: [],
            args: [],
            environment: {},
            resources: {
              requests: { cpu: "1", memory: null },
              limits: { cpu: null, memory: "4Gi" },
            },
            idle_seconds: 600,
            count: 1,
          },
        },
      ]),
    );
  });

  it("deletes a spec once the admin confirms", async () => {
    // Arrange
    serveSpecs([TEAM_SPEC]);
    const deleted: string[] = [];
    server.use(
      http.delete(`${SPECS_URL}/:name`, ({ params }) => {
        deleted.push(String(params.name));
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const user = userEvent.setup();
    renderPage();

    // Act
    await user.click(await screen.findByTestId("delete-org-sandbox-spec"));
    await user.click(await screen.findByTestId("confirm-button"));

    // Assert
    await waitFor(() => expect(deleted).toEqual(["team"]));
  });

  it("stops adding specs once the organization is at its cap", async () => {
    // Arrange
    serveSpecs([TEAM_SPEC], { ...NO_LIMITS, max_specs: 1 });

    // Act
    renderPage();

    // Assert
    expect(
      await screen.findByTestId("org-sandbox-specs-limit-reached"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("add-org-sandbox-spec")).toBeDisabled();
  });
});
