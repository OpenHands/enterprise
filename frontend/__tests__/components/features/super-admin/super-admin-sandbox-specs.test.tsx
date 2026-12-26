import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import i18n from "i18next";
import { I18nextProvider, initReactI18next } from "react-i18next";
import { createRoutesStub, useParams } from "react-router";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { sandboxSpecsService } from "#/api/sandbox-specs-service/sandbox-specs-service.api";
import { SuperAdminSandboxSpecs } from "#/components/features/super-admin/super-admin-sandbox-specs";
import translations from "#/i18n/translation.json";
import {
  CONFIGMAP_RUNTIME,
  LARGE_RUNTIME,
  runtimeApiSpecs,
} from "./sandbox-spec-fixtures";

function EditPathProbe() {
  const { name } = useParams<{ name: string }>();
  return <p data-testid="location">{name ?? "new"}</p>;
}

function PermissionsPathProbe() {
  const { name } = useParams<{ name: string }>();
  return <p data-testid="permissions-location">{name}</p>;
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const RouterStub = createRoutesStub([
    { path: "/super-admin/sandbox-specs", Component: SuperAdminSandboxSpecs },
    { path: "/super-admin/sandbox-specs/new", Component: EditPathProbe },
    {
      path: "/super-admin/sandbox-specs/edit/:name",
      Component: EditPathProbe,
    },
    {
      path: "/super-admin/sandbox-specs/permissions/:name",
      Component: PermissionsPathProbe,
    },
  ]);
  render(
    <I18nextProvider i18n={i18n}>
      <QueryClientProvider client={queryClient}>
        <RouterStub initialEntries={["/super-admin/sandbox-specs"]} />
      </QueryClientProvider>
    </I18nextProvider>,
  );
}

async function openRowMenu(
  user: ReturnType<typeof userEvent.setup>,
  name: string,
) {
  await user.click(
    await screen.findByTestId(`super-admin-sandbox-spec-actions-${name}`),
  );
}

beforeAll(async () => {
  await i18n.use(initReactI18next).init({
    lng: "en",
    resources: {
      en: {
        translation: {
          SUPER_ADMIN$DELETE_SANDBOX_SPEC_CONFIRM:
            translations.SUPER_ADMIN$DELETE_SANDBOX_SPEC_CONFIRM.en,
        },
      },
    },
    interpolation: { escapeValue: false },
  });
});

describe("Super Admin Sandbox Specs page", () => {
  beforeEach(() => {
    vi.spyOn(sandboxSpecsService, "listSandboxSpecs").mockResolvedValue(
      runtimeApiSpecs(CONFIGMAP_RUNTIME, LARGE_RUNTIME),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("lists each runtime with its image, resources, timeout and source", async () => {
    renderPage();

    const largeRow = (await screen.findByText("large")).closest("tr")!;
    expect(
      within(largeRow).getByText("registry.example/custom:2"),
    ).toBeInTheDocument();
    expect(within(largeRow).getByText("2 · 4Gi")).toBeInTheDocument();
    expect(within(largeRow).getByText("900s")).toBeInTheDocument();
    expect(
      within(largeRow).getByText("SUPER_ADMIN$SANDBOX_SPEC_SOURCE_DB"),
    ).toBeInTheDocument();

    const configMapRow = screen.getByText("v1_current").closest("tr")!;
    expect(
      within(configMapRow).getByText("SUPER_ADMIN$SANDBOX_SPEC_SOURCE_FILE"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("super-admin-sandbox-specs-configmap-notice"),
    ).toBeInTheDocument();
  });

  it("hides the ConfigMap notice when every runtime was saved through the API", async () => {
    vi.spyOn(sandboxSpecsService, "listSandboxSpecs").mockResolvedValue(
      runtimeApiSpecs(LARGE_RUNTIME),
    );
    renderPage();

    await screen.findByText("large");

    expect(
      screen.queryByTestId("super-admin-sandbox-specs-configmap-notice"),
    ).not.toBeInTheDocument();
  });

  it("shows an empty state", async () => {
    vi.spyOn(sandboxSpecsService, "listSandboxSpecs").mockResolvedValue(
      runtimeApiSpecs(),
    );
    renderPage();

    expect(
      await screen.findByText("SUPER_ADMIN$EMPTY_SANDBOX_SPECS"),
    ).toBeInTheDocument();
  });

  it("links to the docs on building a custom image, opening them in a new tab", async () => {
    renderPage();

    const docsLink = await screen.findByRole("link", {
      name: "SUPER_ADMIN$SANDBOX_SPEC_IMAGE_DOCS_LINK",
    });

    expect(docsLink).toHaveAttribute(
      "href",
      "https://docs.openhands.dev/enterprise/custom-sandbox-images/building-custom-images",
    );
    expect(docsLink).toHaveAttribute("target", "_blank");
  });

  it("opens the create page from the add button", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByTestId("super-admin-add-sandbox-spec"));

    expect(await screen.findByTestId("location")).toHaveTextContent("new");
  });

  it("opens the edit page for the chosen runtime", async () => {
    const user = userEvent.setup();
    renderPage();

    await openRowMenu(user, "large");
    await user.click(screen.getByTestId("super-admin-sandbox-spec-edit-large"));

    expect(await screen.findByTestId("location")).toHaveTextContent("large");
  });

  it("shows which runtimes are private", async () => {
    renderPage();

    const largeRow = (await screen.findByText("large")).closest("tr")!;
    const configMapRow = screen.getByText("v1_current").closest("tr")!;

    expect(
      within(largeRow).getByText("SUPER_ADMIN$SANDBOX_SPEC_PRIVATE"),
    ).toBeInTheDocument();
    expect(
      within(configMapRow).getByText("SUPER_ADMIN$SANDBOX_SPEC_ACCESS_PUBLIC"),
    ).toBeInTheDocument();
  });

  it("opens the permissions page for the chosen runtime", async () => {
    const user = userEvent.setup();
    renderPage();

    await openRowMenu(user, "large");
    await user.click(
      screen.getByTestId("super-admin-sandbox-spec-permissions-large"),
    );

    expect(await screen.findByTestId("permissions-location")).toHaveTextContent(
      "large",
    );
  });

  it("deletes a runtime after confirmation", async () => {
    const user = userEvent.setup();
    const deleteRuntime = vi
      .spyOn(sandboxSpecsService, "deleteSandboxSpec")
      .mockResolvedValue();
    renderPage();

    await openRowMenu(user, "large");
    await user.click(
      screen.getByTestId("super-admin-sandbox-spec-delete-large"),
    );
    const dialog = screen.getByTestId(
      "super-admin-sandbox-spec-delete-confirm",
    );
    expect(within(dialog).getByText("large")).toBeInTheDocument();
    await user.click(
      screen.getByTestId("super-admin-sandbox-spec-delete-confirm-submit"),
    );

    await waitFor(() =>
      expect(deleteRuntime).toHaveBeenCalledExactlyOnceWith({ name: "large" }),
    );
    await waitFor(() =>
      expect(
        screen.queryByTestId("super-admin-sandbox-spec-delete-confirm"),
      ).not.toBeInTheDocument(),
    );
  });

  it("does not delete when the confirmation is cancelled", async () => {
    const user = userEvent.setup();
    const deleteRuntime = vi.spyOn(sandboxSpecsService, "deleteSandboxSpec");
    renderPage();

    await openRowMenu(user, "large");
    await user.click(
      screen.getByTestId("super-admin-sandbox-spec-delete-large"),
    );
    await user.click(
      screen.getByTestId("super-admin-sandbox-spec-delete-confirm-cancel"),
    );

    expect(deleteRuntime).not.toHaveBeenCalled();
    expect(
      screen.queryByTestId("super-admin-sandbox-spec-delete-confirm"),
    ).not.toBeInTheDocument();
  });

  it("does not offer deleting a ConfigMap runtime", async () => {
    const user = userEvent.setup();
    renderPage();

    await openRowMenu(user, "v1_current");

    expect(
      screen.getByTestId("super-admin-sandbox-spec-delete-v1_current"),
    ).toBeDisabled();
  });
});
