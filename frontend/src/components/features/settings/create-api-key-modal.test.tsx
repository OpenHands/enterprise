import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CreateApiKeyModal } from "./create-api-key-modal";
import { displayErrorToast } from "#/utils/custom-toast-handlers";
import OptionService from "#/api/option-service/option-service.api";
import { organizationService } from "#/api/organization-service/organization-service.api";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";

const mockState = vi.hoisted(() => ({
  mutateAsync: vi.fn(),
  invalidateQueries: vi.fn(),
  isPending: false,
  organizations: {
    organizations: [
      { id: "org-a", name: "Org A", is_personal: false },
      { id: "org-b", name: "Personal Workspace", is_personal: true },
    ],
    currentOrgId: "org-a",
  },
}));

vi.mock("#/hooks/mutation/use-create-api-key", () => ({
  useCreateApiKey: () => ({
    mutateAsync: mockState.mutateAsync,
    isPending: mockState.isPending,
  }),
}));

vi.mock("#/hooks/query/use-organizations", () => ({
  useOrganizations: () => ({
    data: mockState.organizations,
    isLoading: false,
  }),
}));

vi.mock("#/context/use-selected-organization", () => ({
  useSelectedOrganizationId: () => ({ organizationId: "org-a" }),
}));

vi.mock("#/utils/custom-toast-handlers", () => ({
  displayErrorToast: vi.fn(),
  displaySuccessToast: vi.fn(),
}));

const chooseAccessLevel = (level: string) =>
  fireEvent.click(screen.getByTestId(`api-key-access-level-${level}`));

const renderModal = (props: {
  onKeyCreated?: (key: unknown) => void;
  onClose?: () => void;
}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CreateApiKeyModal
        isOpen
        onClose={props.onClose ?? vi.fn()}
        onKeyCreated={props.onKeyCreated ?? vi.fn()}
      />
    </QueryClientProvider>,
  );

describe("CreateApiKeyModal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockState.mutateAsync.mockResolvedValue({
      id: "1",
      name: "Test",
      key: "sk-oh-test",
      prefix: "oh_1_",
      created_at: "2026-06-01T00:00:00Z",
      not_before: null,
      expires_at: null,
      org_id: null,
    });
  });

  it("renders the new active-window date inputs", () => {
    renderModal({});
    expect(screen.getByTestId("api-key-not-before-input")).toBeInTheDocument();
    expect(screen.getByTestId("api-key-expires-at-input")).toBeInTheDocument();
  });

  it("limits the key name to the 255 characters the server stores", () => {
    renderModal({});
    expect(screen.getByTestId("api-key-name-input")).toHaveAttribute(
      "maxLength",
      "255",
    );
  });

  it("renders the org selector with the org selector label", () => {
    renderModal({});
    expect(screen.getByTestId("api-key-org-selector")).toBeInTheDocument();
    expect(screen.getByText("SETTINGS$API_KEY_ORG_LABEL")).toBeInTheDocument();
    // The help text mentions the "All orgs" / "X-Org-Id" trade-off.
    expect(screen.getByText("SETTINGS$API_KEY_ORG_HELP")).toBeInTheDocument();
  });

  it("submits with name + explicit org_id=null (unbound) when 'All orgs' is selected", async () => {
    const onKeyCreated = vi.fn();
    renderModal({ onKeyCreated });

    fireEvent.change(screen.getByTestId("api-key-name-input"), {
      target: { value: "My Key" },
    });
    chooseAccessLevel("full_access");
    fireEvent.click(screen.getByRole("button", { name: "BUTTON$CREATE" }));

    await waitFor(() => {
      expect(mockState.mutateAsync).toHaveBeenCalledWith({
        name: "My Key",
        not_before: undefined,
        expires_at: undefined,
        org_id: null,
        token_role: "full_access",
      });
    });
    expect(onKeyCreated).toHaveBeenCalled();
  });

  it("submits with name + active window when both dates are set", async () => {
    const onKeyCreated = vi.fn();
    renderModal({ onKeyCreated });

    fireEvent.change(screen.getByTestId("api-key-name-input"), {
      target: { value: "Windowed" },
    });
    fireEvent.change(screen.getByTestId("api-key-not-before-input"), {
      target: { value: "2026-07-01T10:00" },
    });
    fireEvent.change(screen.getByTestId("api-key-expires-at-input"), {
      target: { value: "2026-08-01T10:00" },
    });
    chooseAccessLevel("full_access");
    fireEvent.click(screen.getByRole("button", { name: "BUTTON$CREATE" }));

    await waitFor(() => {
      expect(mockState.mutateAsync).toHaveBeenCalled();
    });
    const payload = mockState.mutateAsync.mock.calls[0][0];
    expect(payload.name).toBe("Windowed");
    expect(payload.org_id).toBeNull();
    expect(typeof payload.not_before).toBe("string");
    expect(typeof payload.expires_at).toBe("string");
    expect(new Date(payload.not_before).toISOString()).toBe(
      new Date("2026-07-01T10:00").toISOString(),
    );
    expect(new Date(payload.expires_at).toISOString()).toBe(
      new Date("2026-08-01T10:00").toISOString(),
    );
    expect(onKeyCreated).toHaveBeenCalled();
  });

  it("shows an error toast and does not submit when not_before >= expires_at", async () => {
    renderModal({});

    fireEvent.change(screen.getByTestId("api-key-name-input"), {
      target: { value: "Bad Window" },
    });
    fireEvent.change(screen.getByTestId("api-key-not-before-input"), {
      target: { value: "2026-08-01T10:00" },
    });
    fireEvent.change(screen.getByTestId("api-key-expires-at-input"), {
      target: { value: "2026-07-01T10:00" },
    });
    chooseAccessLevel("full_access");
    fireEvent.click(screen.getByRole("button", { name: "BUTTON$CREATE" }));

    await waitFor(() => {
      expect(displayErrorToast).toHaveBeenCalledWith(
        "SETTINGS$API_KEY_WINDOW_INVALID",
      );
    });
    expect(mockState.mutateAsync).not.toHaveBeenCalled();
  });

  it("resets all three fields after a successful creation", async () => {
    const onClose = vi.fn();
    renderModal({ onClose });

    fireEvent.change(screen.getByTestId("api-key-name-input"), {
      target: { value: "Test" },
    });
    fireEvent.change(screen.getByTestId("api-key-not-before-input"), {
      target: { value: "2026-07-01T10:00" },
    });
    chooseAccessLevel("full_access");
    fireEvent.click(screen.getByRole("button", { name: "BUTTON$CREATE" }));

    await waitFor(() => {
      expect(
        (screen.getByTestId("api-key-name-input") as HTMLInputElement).value,
      ).toBe("");
    });
    expect(
      (screen.getByTestId("api-key-not-before-input") as HTMLInputElement)
        .value,
    ).toBe("");
    expect(
      (screen.getByTestId("api-key-expires-at-input") as HTMLInputElement)
        .value,
    ).toBe("");
    // Modal should NOT auto-close: the parent decides when to switch to
    // the "newly-created key" modal.
    expect(onClose).not.toHaveBeenCalled();
  });

  it("does not allow creating a key until an access level is chosen", () => {
    // Arrange
    renderModal({});

    // Act
    fireEvent.change(screen.getByTestId("api-key-name-input"), {
      target: { value: "My Key" },
    });

    // Assert
    expect(
      screen.getByRole("button", { name: "BUTTON$CREATE" }),
    ).toBeDisabled();
  });

  it("creates the key with the chosen access level", async () => {
    // Arrange
    renderModal({});
    fireEvent.change(screen.getByTestId("api-key-name-input"), {
      target: { value: "Dashboard" },
    });

    // Act
    chooseAccessLevel("read_only");
    fireEvent.click(screen.getByRole("button", { name: "BUTTON$CREATE" }));

    // Assert
    await waitFor(() => {
      expect(mockState.mutateAsync).toHaveBeenCalledWith(
        expect.objectContaining({ token_role: "read_only" }),
      );
    });
  });

  it("offers an org admin the organization levels", async () => {
    // Arrange
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      createMockWebClientConfig({ app_mode: "saas" }),
    );
    vi.spyOn(organizationService, "getMe").mockResolvedValue({
      org_id: "org-a",
      user_id: "user-1",
      email: "admin@example.com",
      role: "admin",
      permissions: ["view_org_conversations", "edit_org_settings"],
      max_iterations: 20,
      llm_model: "",
      llm_base_url: "",
      llm_api_key: "",
      status: "active",
    });

    // Act
    renderModal({});

    // Assert
    expect(
      await screen.findByTestId("api-key-access-level-org_admin"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("api-key-access-level-provisioner"),
    ).not.toBeInTheDocument();
  });
});
