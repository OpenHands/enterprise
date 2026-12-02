import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoutesStub } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sandboxSpecsService } from "#/api/sandbox-specs-service/sandbox-specs-service.api";
import { SuperAdminSandboxSpecEdit } from "#/components/features/super-admin/super-admin-sandbox-spec-edit";
import { CONFIGMAP_RUNTIME, LARGE_RUNTIME } from "./sandbox-spec-fixtures";

function renderPage(path: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const RouterStub = createRoutesStub([
    {
      path: "/super-admin/sandbox-specs",
      Component: () => <p data-testid="list-page" />,
    },
    {
      path: "/super-admin/sandbox-specs/new",
      Component: SuperAdminSandboxSpecEdit,
    },
    {
      path: "/super-admin/sandbox-specs/edit/:name",
      Component: SuperAdminSandboxSpecEdit,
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

const submitButton = () =>
  screen.getByTestId("super-admin-sandbox-spec-form-submit");

describe("Super Admin sandbox spec form", () => {
  beforeEach(() => {
    vi.spyOn(sandboxSpecsService, "listSandboxSpecs").mockResolvedValue([
      CONFIGMAP_RUNTIME,
      LARGE_RUNTIME,
    ]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("creates a runtime from the filled-in form and returns to the list", async () => {
    const user = userEvent.setup();
    const createRuntime = vi
      .spyOn(sandboxSpecsService, "createSandboxSpec")
      .mockResolvedValue({ ...LARGE_RUNTIME, name: "big" });
    renderPage("/super-admin/sandbox-specs/new");

    await screen.findByTestId("super-admin-sandbox-spec-form");
    expect(submitButton()).toBeDisabled();

    await user.type(input("name"), "big");
    await user.type(input("image"), "img:1");
    await user.type(input("environment"), "A=1{Enter}B=2");
    await user.type(input("memory-limit"), "8Gi");
    await user.type(input("idle-seconds"), "600");
    await user.click(submitButton());

    await waitFor(() =>
      expect(createRuntime).toHaveBeenCalledExactlyOnceWith({
        name: "big",
        image: "img:1",
        working_dir: "/home/openhands/workspace",
        command: [],
        args: [],
        environment: { A: "1", B: "2" },
        resources: { requests: null, limits: { memory: "8Gi" } },
        idle_seconds: 600,
        persistent_storage_size: null,
        count: null,
        run_as_user: null,
        run_as_group: null,
        fs_group: null,
        fuse_s3_mount: null,
      }),
    );
    expect(await screen.findByTestId("list-page")).toBeInTheDocument();
  });

  it("sends the image pull secrets entered for a new runtime, one per line", async () => {
    const user = userEvent.setup();
    const createRuntime = vi
      .spyOn(sandboxSpecsService, "createSandboxSpec")
      .mockResolvedValue({ ...LARGE_RUNTIME, name: "big" });
    renderPage("/super-admin/sandbox-specs/new");

    await screen.findByTestId("super-admin-sandbox-spec-form");
    await user.type(input("name"), "big");
    await user.type(input("image"), "img:1");
    await user.type(input("image-pull-secrets"), "ecr{Enter}{Enter}ghcr");
    await user.click(submitButton());

    await waitFor(() =>
      expect(createRuntime).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ image_pull_secrets: ["ecr", "ghcr"] }),
      ),
    );
  });

  it("stays on the form when creation fails", async () => {
    const user = userEvent.setup();
    const createRuntime = vi
      .spyOn(sandboxSpecsService, "createSandboxSpec")
      .mockRejectedValue(new Error("conflict"));
    renderPage("/super-admin/sandbox-specs/new");

    await screen.findByTestId("super-admin-sandbox-spec-form");
    await user.type(input("name"), "big");
    await user.type(input("image"), "img:1");
    await user.click(submitButton());

    await waitFor(() => expect(createRuntime).toHaveBeenCalled());
    expect(screen.queryByTestId("list-page")).not.toBeInTheDocument();
    expect(screen.getByTestId("super-admin-sandbox-spec-form")).toBeVisible();
  });

  it("explains a malformed name and environment line and blocks saving", async () => {
    const user = userEvent.setup();
    renderPage("/super-admin/sandbox-specs/new");

    await screen.findByTestId("super-admin-sandbox-spec-form");
    await user.type(input("name"), "bad name");
    await user.type(input("image"), "img:1");
    await user.type(input("environment"), "oops");

    expect(
      screen.getByText("SUPER_ADMIN$SANDBOX_SPEC_NAME_INVALID"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("SUPER_ADMIN$SANDBOX_SPEC_ENVIRONMENT_INVALID"),
    ).toBeInTheDocument();
    expect(submitButton()).toBeDisabled();
  });

  it("loads an existing runtime, locks its name and saves the changes", async () => {
    const user = userEvent.setup();
    const updateRuntime = vi
      .spyOn(sandboxSpecsService, "updateSandboxSpec")
      .mockResolvedValue({ ...LARGE_RUNTIME, idle_seconds: 60 });
    renderPage("/super-admin/sandbox-specs/edit/large");

    await screen.findByTestId("super-admin-sandbox-spec-form");
    expect(input("name")).toBeDisabled();
    expect(input("name").value).toBe("large");
    expect(input("image").value).toBe("registry.example/custom:2");
    expect(input("image-pull-secrets").value).toBe("ecr-pull");
    expect(input("command").value).toBe("agent-server\n--verbose");
    expect(input("cpu-limit").value).toBe("2");
    expect(input("idle-seconds").value).toBe("900");
    expect(submitButton()).toBeDisabled();

    await user.clear(input("idle-seconds"));
    await user.type(input("idle-seconds"), "60");
    await user.click(submitButton());

    const { name, source, is_private: isPrivate, ...fields } = LARGE_RUNTIME;
    expect([source, isPrivate]).toEqual(["db", true]);
    await waitFor(() =>
      expect(updateRuntime).toHaveBeenCalledExactlyOnceWith({
        name,
        ...fields,
        idle_seconds: 60,
      }),
    );
  });

  it("tells the admin that saving a ConfigMap runtime stores an override", async () => {
    renderPage("/super-admin/sandbox-specs/edit/v1_current");

    expect(
      await screen.findByTestId("super-admin-sandbox-spec-configmap-hint"),
    ).toBeInTheDocument();
  });

  it("reports a runtime that does not exist", async () => {
    renderPage("/super-admin/sandbox-specs/edit/ghost");

    expect(
      await screen.findByTestId("super-admin-sandbox-spec-not-found"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("super-admin-sandbox-spec-form"),
    ).not.toBeInTheDocument();
  });
});
