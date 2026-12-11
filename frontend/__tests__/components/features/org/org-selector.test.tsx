import { screen, render, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClientProvider, QueryClient } from "@tanstack/react-query";
import { OrgSelector } from "#/components/features/org/org-selector";
import { organizationService } from "#/api/organization-service/organization-service.api";
import * as ToastHandlers from "#/utils/custom-toast-handlers";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";
import {
  MOCK_PERSONAL_ORG,
  MOCK_TEAM_ORG_ACME,
  createMockOrganization,
} from "#/mocks/org-handlers";

vi.mock("react-router", () => ({
  useRevalidator: () => ({ revalidate: vi.fn() }),
  useNavigate: () => vi.fn(),
  useLocation: () => ({ pathname: "/" }),
  useMatch: () => null,
}));

vi.mock("#/hooks/query/use-is-authed", () => ({
  useIsAuthed: () => ({ data: true }),
}));

// Mock useConfig to return SaaS mode (organizations are a SaaS-only feature)
const SAAS_CONFIG = { app_mode: "saas" };
const mockConfig = vi.hoisted(() => ({
  current: { app_mode: "saas" } as Record<string, unknown>,
}));
vi.mock("#/hooks/query/use-config", () => ({
  useConfig: () => ({ data: mockConfig.current }),
}));

vi.mock("react-i18next", async () => {
  const actual =
    await vi.importActual<typeof import("react-i18next")>("react-i18next");
  return {
    ...actual,
    useTranslation: () => ({
      t: (key: string, params?: Record<string, string>) => {
        const translations: Record<string, string> = {
          "ORG$SELECT_ORGANIZATION_PLACEHOLDER": "Please select an organization",
          "ORG$PERSONAL_WORKSPACE": "Personal Workspace",
          "ORG$SWITCHED_TO_ORGANIZATION": `You have switched to organization: ${params?.name ?? ""}`,
          "ORG$SWITCHED_TO_PERSONAL_WORKSPACE":
            "You have switched to your personal workspace.",
          "ORG$CREATE_ORGANIZATION": "Create Organization",
        };
        return translations[key] || key;
      },
      i18n: {
        changeLanguage: vi.fn(),
      },
    }),
  };
});

const renderOrgSelector = () =>
  render(<OrgSelector />, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={new QueryClient()}>
        {children}
      </QueryClientProvider>
    ),
  });

describe("OrgSelector", () => {
  afterEach(() => {
    mockConfig.current = { ...SAAS_CONFIG };
  });

  beforeEach(() => {
    useSelectedOrganizationStore.setState({ organizationId: null });
  });
  it("should not render when user only has a personal workspace", async () => {
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG],
      currentOrgId: MOCK_PERSONAL_ORG.id,
    });

    const { container } = renderOrgSelector();

    await waitFor(() => {
      expect(container).toBeEmptyDOMElement();
    });
  });

  it("should render when user only has a team organization", async () => {
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });

    const { container } = renderOrgSelector();

    await waitFor(() => {
      expect(container).not.toBeEmptyDOMElement();
    });
    expect(screen.getByRole("combobox")).toBeInTheDocument();
  });

  it("should show a loading indicator when fetching organizations", () => {
    vi.spyOn(organizationService, "getOrganizations").mockImplementation(
      () => new Promise(() => {}),
    );

    renderOrgSelector();

    const trigger = screen.getByTestId("dropdown-trigger");
    expect(trigger).toBeDisabled();
  });

  it("should select the first organization after orgs are loaded", async () => {
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_PERSONAL_ORG.id,
    });

    renderOrgSelector();

    await waitFor(() => {
      const input = screen.getByRole("combobox");
      expect(input).toHaveValue("Personal Workspace");
    });
  });

  it("should not allow typeahead filtering", async () => {
    const user = userEvent.setup();
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_PERSONAL_ORG.id,
    });

    renderOrgSelector();

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveValue("Personal Workspace");
    });

    const trigger = screen.getByTestId("dropdown-trigger");
    await user.click(trigger);

    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getAllByRole("option")).toHaveLength(2);

    const input = screen.getByRole("combobox");
    expect(input).toHaveAttribute("readonly");
    await user.type(input, "Acme");

    // Non-searchable select: typing must not change the selected label.
    expect(input).toHaveValue("Personal Workspace");

    // Re-open if typing closed the menu, then confirm options are unfiltered.
    if (screen.queryAllByRole("option").length === 0) {
      await user.click(trigger);
    }
    const openListbox = await screen.findByRole("listbox");
    expect(within(openListbox).getAllByRole("option")).toHaveLength(2);
  });

  it("should show all options when dropdown is opened", async () => {
    const user = userEvent.setup();
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [
        MOCK_PERSONAL_ORG,
        MOCK_TEAM_ORG_ACME,
        createMockOrganization("3", "Test Organization", 500),
      ],
      currentOrgId: MOCK_PERSONAL_ORG.id,
    });

    renderOrgSelector();

    await waitFor(() => {
      const input = screen.getByRole("combobox");
      expect(input).toHaveValue("Personal Workspace");
    });

    const trigger = screen.getByTestId("dropdown-trigger");
    await user.click(trigger);

    const listbox = await screen.findByRole("listbox");
    const options = within(listbox).getAllByRole("option");

    expect(options).toHaveLength(3);
    expect(options[0]).toHaveTextContent("Personal Workspace");
    expect(options[1]).toHaveTextContent("Acme Corp");
    expect(options[2]).toHaveTextContent("Test Organization");
  });

  it("should call switchOrganization API when selecting a different organization", async () => {
    // Arrange
    const user = userEvent.setup();
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_PERSONAL_ORG.id,
    });
    const switchOrgSpy = vi
      .spyOn(organizationService, "switchOrganization")
      .mockResolvedValue(MOCK_TEAM_ORG_ACME);

    renderOrgSelector();

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveValue("Personal Workspace");
    });

    // Act
    const trigger = screen.getByTestId("dropdown-trigger");
    await user.click(trigger);
    const listbox = await screen.findByRole("listbox");
    const acmeOption = within(listbox).getByText("Acme Corp");
    await user.click(acmeOption);

    // Assert
    expect(switchOrgSpy).toHaveBeenCalledWith({ orgId: MOCK_TEAM_ORG_ACME.id });
  });

  it("should show loading state while switching organizations", async () => {
    // Arrange
    const user = userEvent.setup();
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_PERSONAL_ORG.id,
    });
    vi.spyOn(organizationService, "switchOrganization").mockImplementation(
      () => new Promise(() => {}), // never resolves to keep loading state
    );

    renderOrgSelector();

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveValue("Personal Workspace");
    });

    // Act
    const trigger = screen.getByTestId("dropdown-trigger");
    await user.click(trigger);
    const listbox = await screen.findByRole("listbox");
    const acmeOption = within(listbox).getByText("Acme Corp");
    await user.click(acmeOption);

    // Assert
    await waitFor(() => {
      expect(screen.getByTestId("dropdown-trigger")).toBeDisabled();
    });
  });

  it("should display toast with organization name when switching to a team organization", async () => {
    // Arrange
    const user = userEvent.setup();
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_PERSONAL_ORG.id,
    });
    vi.spyOn(organizationService, "switchOrganization").mockResolvedValue(
      MOCK_TEAM_ORG_ACME,
    );
    const displaySuccessToastSpy = vi.spyOn(
      ToastHandlers,
      "displaySuccessToast",
    );

    renderOrgSelector();

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveValue("Personal Workspace");
    });

    // Act
    const trigger = screen.getByTestId("dropdown-trigger");
    await user.click(trigger);
    const listbox = await screen.findByRole("listbox");
    const acmeOption = within(listbox).getByText("Acme Corp");
    await user.click(acmeOption);

    // Assert
    await waitFor(() => {
      expect(displaySuccessToastSpy).toHaveBeenCalledWith(
        "You have switched to organization: Acme Corp",
      );
    });
  });

  it("should display toast for personal workspace when switching to personal workspace", async () => {
    // Arrange
    const user = userEvent.setup();
    useSelectedOrganizationStore.setState({
      organizationId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_TEAM_ORG_ACME, MOCK_PERSONAL_ORG],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "switchOrganization").mockResolvedValue(
      MOCK_PERSONAL_ORG,
    );
    const displaySuccessToastSpy = vi.spyOn(
      ToastHandlers,
      "displaySuccessToast",
    );

    renderOrgSelector();

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveValue("Acme Corp");
    });

    // Act
    const trigger = screen.getByTestId("dropdown-trigger");
    await user.click(trigger);
    const listbox = await screen.findByRole("listbox");
    const personalOption = within(listbox).getByText("Personal Workspace");
    await user.click(personalOption);

    // Assert
    await waitFor(() => {
      expect(displaySuccessToastSpy).toHaveBeenCalledWith(
        "You have switched to your personal workspace.",
      );
    });
  });

  it("should hide create organization when the user lacks permission", async () => {
    const user = userEvent.setup();
    useSelectedOrganizationStore.setState({
      organizationId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "getMe").mockResolvedValue({
      org_id: MOCK_TEAM_ORG_ACME.id,
      user_id: "99",
      email: "me@acme.org",
      role: "owner",
      llm_api_key: "**********",
      max_iterations: 20,
      llm_model: "gpt-4",
      llm_base_url: "https://api.openai.com",
      status: "active",
      permissions: [],
    });

    renderOrgSelector();

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveValue("Acme Corp");
    });

    await user.click(screen.getByTestId("dropdown-trigger"));
    await screen.findByRole("listbox");

    expect(
      screen.queryByTestId("org-selector-create"),
    ).not.toBeInTheDocument();
  });

  it("should show create organization at the bottom and open the modal", async () => {
    const user = userEvent.setup();
    useSelectedOrganizationStore.setState({
      organizationId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "getMe").mockResolvedValue({
      org_id: MOCK_TEAM_ORG_ACME.id,
      user_id: "99",
      email: "me@acme.org",
      role: "owner",
      llm_api_key: "**********",
      max_iterations: 20,
      llm_model: "gpt-4",
      llm_base_url: "https://api.openai.com",
      status: "active",
      permissions: ["create_organization"],
    });

    renderOrgSelector();

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveValue("Acme Corp");
    });

    await user.click(screen.getByTestId("dropdown-trigger"));
    const listbox = await screen.findByRole("listbox");
    const createButton = await screen.findByTestId("org-selector-create");

    expect(createButton).toHaveTextContent("Create Organization");
    expect(
      listbox.compareDocumentPosition(createButton) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    await user.click(createButton);
    expect(
      await screen.findByTestId("create-organization-form"),
    ).toBeInTheDocument();
  });

  it("should show create organization without the permission when self-service creation is on", async () => {
    const user = userEvent.setup();
    mockConfig.current = {
      ...SAAS_CONFIG,
      feature_flags: { allow_self_service_org_creation: true },
    };
    useSelectedOrganizationStore.setState({
      organizationId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "getMe").mockResolvedValue({
      org_id: MOCK_TEAM_ORG_ACME.id,
      user_id: "99",
      email: "me@acme.org",
      role: "member",
      llm_api_key: "**********",
      max_iterations: 20,
      llm_model: "gpt-4",
      llm_base_url: "https://api.openai.com",
      status: "active",
      permissions: [],
    });

    renderOrgSelector();

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveValue("Acme Corp");
    });

    await user.click(screen.getByTestId("dropdown-trigger"));
    await screen.findByRole("listbox");

    expect(
      await screen.findByTestId("org-selector-create"),
    ).toBeInTheDocument();
  });

  it("should hide create organization when self-service creation is explicitly off", async () => {
    const user = userEvent.setup();
    mockConfig.current = {
      ...SAAS_CONFIG,
      feature_flags: { allow_self_service_org_creation: false },
    };
    useSelectedOrganizationStore.setState({
      organizationId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
      items: [MOCK_PERSONAL_ORG, MOCK_TEAM_ORG_ACME],
      currentOrgId: MOCK_TEAM_ORG_ACME.id,
    });
    vi.spyOn(organizationService, "getMe").mockResolvedValue({
      org_id: MOCK_TEAM_ORG_ACME.id,
      user_id: "99",
      email: "me@acme.org",
      role: "member",
      llm_api_key: "**********",
      max_iterations: 20,
      llm_model: "gpt-4",
      llm_base_url: "https://api.openai.com",
      status: "active",
      permissions: [],
    });

    renderOrgSelector();

    await waitFor(() => {
      expect(screen.getByRole("combobox")).toHaveValue("Acme Corp");
    });

    await user.click(screen.getByTestId("dropdown-trigger"));
    await screen.findByRole("listbox");

    expect(
      screen.queryByTestId("org-selector-create"),
    ).not.toBeInTheDocument();
  });
});
