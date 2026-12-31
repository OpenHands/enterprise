import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoutesStub, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sandboxSpecsService } from "#/api/sandbox-specs-service/sandbox-specs-service.api";
import type {
  SandboxProvider,
  SandboxSpec,
  SandboxSpecBuild,
  SandboxSpecList,
} from "#/api/sandbox-specs-service/sandbox-specs.types";
import { SuperAdminSandboxSpecEdit } from "#/components/features/super-admin/super-admin-sandbox-spec-edit";
import { SuperAdminSandboxSpecs } from "#/components/features/super-admin/super-admin-sandbox-specs";
import {
  CONFIGMAP_RUNTIME,
  LARGE_RUNTIME,
  runtimeApiSpecs,
} from "./sandbox-spec-fixtures";

const LIST = "/super-admin/sandbox-specs";

const READY: SandboxSpecBuild = {
  id: "tpl-1",
  state: "ready",
  error: null,
  state_changed_at: "2026-12-24T00:00:00Z",
  sandboxes_use: "this",
};

const DEFAULT_SPEC: SandboxSpec = {
  ...CONFIGMAP_RUNTIME,
  name: "default",
  image: null,
  working_dir: "/workspace/project",
  resources: {
    limits: { cpu: "2", memory: "4Gi", ephemeral_storage: "16Gi" },
  },
  count: null,
  source: "built_in",
  build: READY,
};

const openSandboxSpecs = (...configs: SandboxSpec[]): SandboxSpecList => ({
  provider: "opensandbox",
  default_image: "agent-server:1",
  configs,
});

const OPENSANDBOX: SandboxProvider = {
  name: "opensandbox",
  is_active: true,
  has_specs: true,
};
const REMOTE: SandboxProvider = {
  name: "remote",
  is_active: false,
  has_specs: true,
};

function Location() {
  const { pathname, search } = useLocation();
  return <p data-testid="location">{`${pathname}${search}`}</p>;
}

function renderPage(path: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const withLocation = (Page: () => React.JSX.Element) =>
    function PageWithLocation() {
      return (
        <>
          <Location />
          <Page />
        </>
      );
    };
  const RouterStub = createRoutesStub([
    { path: LIST, Component: withLocation(SuperAdminSandboxSpecs) },
    {
      path: `${LIST}/new`,
      Component: withLocation(SuperAdminSandboxSpecEdit),
    },
    {
      path: `${LIST}/edit/:name`,
      Component: withLocation(SuperAdminSandboxSpecEdit),
    },
  ]);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterStub initialEntries={[path]} />
    </QueryClientProvider>,
  );
}

const input = (suffix: string) =>
  screen.getByTestId<HTMLInputElement>(`super-admin-sandbox-spec-${suffix}`);

const mockSpecs = (...configs: SandboxSpec[]) =>
  vi
    .spyOn(sandboxSpecsService, "listSandboxSpecs")
    .mockResolvedValue(openSandboxSpecs(...configs));

describe("Super Admin OpenSandbox specs", () => {
  beforeEach(() => {
    mockSpecs(DEFAULT_SPEC);
    vi.spyOn(sandboxSpecsService, "listSandboxProviders").mockResolvedValue([
      OPENSANDBOX,
    ]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("lists the template state, and the release image for a spec without one", async () => {
    mockSpecs(DEFAULT_SPEC, {
      ...DEFAULT_SPEC,
      name: "broken",
      source: "db",
      build: { ...READY, state: "failed", error: "manifest unknown" },
    });
    renderPage(LIST);

    const row = (await screen.findByText("default")).closest("tr")!;
    expect(within(row).getByText("agent-server:1")).toBeInTheDocument();
    expect(
      within(row).getByText("SUPER_ADMIN$SANDBOX_SPEC_BUILD_READY"),
    ).toBeInTheDocument();
    const broken = screen.getByText("broken").closest("tr")!;
    expect(
      within(broken).getByText("SUPER_ADMIN$SANDBOX_SPEC_BUILD_FAILED"),
    ).toHaveAttribute("title", "manifest unknown");
  });

  it("does not let the default spec be deleted", async () => {
    const user = userEvent.setup();
    renderPage(LIST);

    await user.click(
      await screen.findByTestId("super-admin-sandbox-spec-actions-default"),
    );

    expect(
      await screen.findByTestId("super-admin-sandbox-spec-delete-default"),
    ).toBeDisabled();
  });

  it("shows nothing about providers when there is only one", async () => {
    renderPage(LIST);

    await screen.findByText("default");

    expect(
      screen.queryByTestId("super-admin-sandbox-provider-tab-opensandbox"),
    ).not.toBeInTheDocument();
  });

  it("switches between two providers and keeps the choice in the links", async () => {
    const user = userEvent.setup();
    vi.spyOn(sandboxSpecsService, "listSandboxProviders").mockResolvedValue([
      OPENSANDBOX,
      REMOTE,
    ]);
    vi.spyOn(sandboxSpecsService, "countSandboxes").mockResolvedValue({
      sandboxes: 12,
      running: 3,
      is_complete: true,
    });
    const list = vi
      .spyOn(sandboxSpecsService, "listSandboxSpecs")
      .mockImplementation(async (provider) =>
        provider === "remote"
          ? runtimeApiSpecs(LARGE_RUNTIME)
          : openSandboxSpecs(DEFAULT_SPEC),
      );
    renderPage(LIST);

    expect(
      await screen.findByText("SUPER_ADMIN$SANDBOX_PROVIDER_COUNT"),
    ).toBeInTheDocument();
    await user.click(
      screen.getByTestId("super-admin-sandbox-provider-tab-remote"),
    );
    await screen.findByText("large");
    expect(list).toHaveBeenLastCalledWith("remote");

    await user.click(screen.getByTestId("super-admin-add-sandbox-spec"));
    expect(screen.getByTestId("location")).toHaveTextContent(
      `${LIST}/new?provider=remote`,
    );
    expect(
      await screen.findByTestId("super-admin-sandbox-spec-form"),
    ).toBeInTheDocument();
  });

  it("says when a provider can be turned off", async () => {
    vi.spyOn(sandboxSpecsService, "listSandboxProviders").mockResolvedValue([
      OPENSANDBOX,
      { ...REMOTE, name: "docker", has_specs: false },
    ]);
    vi.spyOn(sandboxSpecsService, "countSandboxes").mockResolvedValue({
      sandboxes: 0,
      running: 0,
      is_complete: true,
    });
    renderPage(LIST);

    expect(
      await screen.findByTestId("super-admin-sandbox-provider-docker"),
    ).toHaveTextContent("SUPER_ADMIN$SANDBOX_PROVIDER_EMPTY");
  });

  it("creates a spec that follows the release image", async () => {
    const user = userEvent.setup();
    const created: SandboxSpec = {
      ...DEFAULT_SPEC,
      name: "big",
      source: "db",
      build: { ...READY, state: "building", sandboxes_use: null },
    };
    const create = vi
      .spyOn(sandboxSpecsService, "createSandboxSpec")
      .mockResolvedValue(created);
    mockSpecs(DEFAULT_SPEC, created);
    renderPage(`${LIST}/new`);

    await user.type(
      await screen.findByTestId("super-admin-sandbox-spec-name"),
      "big",
    );
    await user.clear(input("memory-limit"));
    await user.type(input("memory-limit"), "8 GB");
    expect(input("form-submit")).toBeDisabled();
    expect(
      screen.getByText("SUPER_ADMIN$SANDBOX_SPEC_SIZE_INVALID"),
    ).toBeInTheDocument();
    await user.clear(input("memory-limit"));
    await user.type(input("memory-limit"), "8Gi");
    await user.click(input("form-submit"));

    await waitFor(() => expect(create).toHaveBeenCalledOnce());
    expect(create.mock.calls[0][0]).toMatchObject({
      name: "big",
      image: null,
      working_dir: "/workspace/project",
      resources: {
        requests: null,
        limits: { cpu: "2", memory: "8Gi", ephemeral_storage: "16Gi" },
      },
    });
    // The new spec's page shows its build.
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        `${LIST}/edit/big`,
      ),
    );
    expect(
      await screen.findByTestId("super-admin-sandbox-spec-build"),
    ).toHaveTextContent("SUPER_ADMIN$SANDBOX_SPEC_BUILD_BUILDING_DETAIL");
  });

  it("explains a failed build and builds again", async () => {
    const user = userEvent.setup();
    const failed: SandboxSpecBuild = {
      ...READY,
      id: "tpl-2",
      state: "failed",
      error: "manifest unknown",
      sandboxes_use: "previous",
    };
    mockSpecs({ ...DEFAULT_SPEC, build: failed });
    const rebuild = vi
      .spyOn(sandboxSpecsService, "rebuildSandboxSpec")
      .mockResolvedValue({ ...failed, id: "tpl-3", state: "building" });
    renderPage(`${LIST}/edit/default`);

    const status = await screen.findByTestId("super-admin-sandbox-spec-build");
    expect(status).toHaveTextContent("manifest unknown");
    expect(status).toHaveTextContent(
      "SUPER_ADMIN$SANDBOX_SPEC_BUILD_USES_PREVIOUS",
    );
    await user.click(input("rebuild"));

    expect(rebuild).toHaveBeenCalledExactlyOnceWith("default");
  });

  it("keeps unsaved changes when a build moves on", async () => {
    const user = userEvent.setup();
    const building: SandboxSpecBuild = { ...READY, state: "building" };
    const list = vi
      .spyOn(sandboxSpecsService, "listSandboxSpecs")
      .mockResolvedValueOnce(
        openSandboxSpecs({ ...DEFAULT_SPEC, build: building }),
      )
      .mockResolvedValue(openSandboxSpecs(DEFAULT_SPEC));
    vi.spyOn(sandboxSpecsService, "rebuildSandboxSpec");
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderPage(`${LIST}/edit/default`);
      await user.type(
        await screen.findByTestId("super-admin-sandbox-spec-image"),
        "mine:1",
      );

      await vi.advanceTimersByTimeAsync(5000);
      await waitFor(() => expect(list).toHaveBeenCalledTimes(2));

      expect(
        await screen.findByText(/SANDBOX_SPEC_BUILD_READY_DETAIL/),
      ).toBeInTheDocument();
      expect(input("image")).toHaveValue("mine:1");
    } finally {
      vi.useRealTimers();
    }
  });
});
