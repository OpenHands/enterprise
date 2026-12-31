import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoutesStub } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sandboxSpecsService } from "#/api/sandbox-specs-service/sandbox-specs-service.api";
import type { SandboxSpecTest } from "#/api/sandbox-specs-service/sandbox-specs.types";
import { SuperAdminSandboxSpecEdit } from "#/components/features/super-admin/super-admin-sandbox-spec-edit";
import {
  CONFIGMAP_RUNTIME,
  LARGE_RUNTIME,
  runtimeApiSpecs,
} from "./sandbox-spec-fixtures";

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
  return render(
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
    vi.spyOn(sandboxSpecsService, "listSandboxSpecs").mockResolvedValue(
      runtimeApiSpecs(CONFIGMAP_RUNTIME, LARGE_RUNTIME),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("creates a runtime from the filled-in form and opens it for editing", async () => {
    const user = userEvent.setup();
    const created = { ...LARGE_RUNTIME, name: "big" };
    const createRuntime = vi
      .spyOn(sandboxSpecsService, "createSandboxSpec")
      .mockResolvedValue(created);
    vi.spyOn(sandboxSpecsService, "listSandboxSpecs").mockResolvedValue(
      runtimeApiSpecs(created),
    );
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
    await waitFor(() => expect(input("name")).toBeDisabled());
    expect(input("name").value).toBe("big");
    expect(screen.queryByTestId("list-page")).not.toBeInTheDocument();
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

  describe("testing a runtime", () => {
    const TEST_ID = "spec-test-1";
    const STARTING: SandboxSpecTest = {
      status: "starting",
      reason: null,
      detail: null,
    };
    const PASSED: SandboxSpecTest = {
      status: "passed",
      reason: null,
      detail: null,
    };

    /** A test that starts and then reports `result` every time it is asked. */
    const mockTest = (result: SandboxSpecTest) => ({
      start: vi
        .spyOn(sandboxSpecsService, "startSandboxSpecTest")
        .mockResolvedValue(TEST_ID),
      get: vi
        .spyOn(sandboxSpecsService, "getSandboxSpecTest")
        .mockResolvedValue(result),
      stop: vi
        .spyOn(sandboxSpecsService, "stopSandboxSpecTest")
        .mockResolvedValue(),
    });

    const testButton = () =>
      screen.getByTestId("super-admin-sandbox-spec-test");

    const openSavedRuntime = async () => {
      const view = renderPage("/super-admin/sandbox-specs/edit/large");
      await screen.findByTestId("super-admin-sandbox-spec-form");
      return view;
    };

    afterEach(() => {
      vi.useRealTimers();
    });

    it("follows a test until its sandbox has started", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      const { start, get } = mockTest(PASSED);
      get.mockResolvedValueOnce(STARTING);
      await openSavedRuntime();

      await user.click(testButton());
      await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
      expect(
        screen.getByText("SUPER_ADMIN$SANDBOX_SPEC_TEST_STARTING"),
      ).toBeInTheDocument();
      await vi.advanceTimersByTimeAsync(3000);

      expect(
        await screen.findByText("SUPER_ADMIN$SANDBOX_SPEC_TEST_PASSED"),
      ).toBeInTheDocument();
      expect(start).toHaveBeenCalledExactlyOnceWith("large");
    });

    it.each([
      ["image_not_found", "SUPER_ADMIN$SANDBOX_SPEC_TEST_IMAGE_NOT_FOUND"],
      ["permission_denied", "SUPER_ADMIN$SANDBOX_SPEC_TEST_PERMISSION_DENIED"],
      ["invalid_resources", "SUPER_ADMIN$SANDBOX_SPEC_TEST_INVALID_RESOURCES"],
      ["timeout", "SUPER_ADMIN$SANDBOX_SPEC_TEST_TIMEOUT"],
      ["unknown", "SUPER_ADMIN$SANDBOX_SPEC_TEST_UNKNOWN"],
    ] as const)(
      "names %s as the cause of a failed test, with what the runtime reported",
      async (reason, message) => {
        const user = userEvent.setup();
        const detail = "ErrImagePull: registry.example/custom:2: not found";
        mockTest({ status: "failed", reason, detail });
        await openSavedRuntime();

        await user.click(testButton());

        expect(await screen.findByText(message)).toBeInTheDocument();
        expect(screen.getByText(detail)).toBeInTheDocument();
      },
    );

    it("stops the sandbox once the test is over", async () => {
      const user = userEvent.setup();
      const { stop } = mockTest(PASSED);
      await openSavedRuntime();

      await user.click(testButton());

      await waitFor(() =>
        expect(stop).toHaveBeenCalledExactlyOnceWith({
          name: "large",
          id: TEST_ID,
        }),
      );
    });

    it("stops the sandbox when the admin leaves before the test is over", async () => {
      const user = userEvent.setup();
      const { get, stop } = mockTest(STARTING);
      const view = await openSavedRuntime();
      await user.click(testButton());
      await waitFor(() => expect(get).toHaveBeenCalled());

      view.unmount();

      await waitFor(() =>
        expect(stop).toHaveBeenCalledExactlyOnceWith({
          name: "large",
          id: TEST_ID,
        }),
      );
    });

    it("tests a runtime again once its changes are saved", async () => {
      const user = userEvent.setup();
      vi.spyOn(sandboxSpecsService, "updateSandboxSpec").mockResolvedValue({
        ...LARGE_RUNTIME,
        idle_seconds: 60,
      });
      const { start } = mockTest(PASSED);
      await openSavedRuntime();

      await user.clear(input("idle-seconds"));
      await user.type(input("idle-seconds"), "60");
      await user.click(submitButton());

      expect(
        await screen.findByText("SUPER_ADMIN$SANDBOX_SPEC_TEST_PASSED"),
      ).toBeInTheDocument();
      expect(start).toHaveBeenCalledExactlyOnceWith("large");
    });

    it("tests a new runtime as soon as it is created", async () => {
      const user = userEvent.setup();
      const created = { ...LARGE_RUNTIME, name: "big" };
      vi.spyOn(sandboxSpecsService, "createSandboxSpec").mockResolvedValue(
        created,
      );
      vi.spyOn(sandboxSpecsService, "listSandboxSpecs").mockResolvedValue(
        runtimeApiSpecs(created),
      );
      const { start } = mockTest(PASSED);
      renderPage("/super-admin/sandbox-specs/new");
      await screen.findByTestId("super-admin-sandbox-spec-form");

      await user.type(input("name"), "big");
      await user.type(input("image"), "img:1");
      await user.click(submitButton());

      expect(
        await screen.findByText("SUPER_ADMIN$SANDBOX_SPEC_TEST_PASSED"),
      ).toBeInTheDocument();
      expect(start).toHaveBeenCalledExactlyOnceWith("big");
    });

    it("does not test a runtime that has unsaved changes", async () => {
      const user = userEvent.setup();
      await openSavedRuntime();

      await user.type(input("image"), "-next");

      expect(testButton()).toBeDisabled();
    });

    it("reports a test that could not be started", async () => {
      const user = userEvent.setup();
      const { start, get } = mockTest(PASSED);
      start.mockRejectedValue(new Error("runtime-api is unreachable"));
      await openSavedRuntime();

      await user.click(testButton());

      expect(
        await screen.findByText("SUPER_ADMIN$SANDBOX_SPEC_TEST_UNKNOWN"),
      ).toBeInTheDocument();
      expect(
        screen.getByText("runtime-api is unreachable"),
      ).toBeInTheDocument();
      expect(get).not.toHaveBeenCalled();
    });
  });
});
