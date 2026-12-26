import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { createRoutesStub, Outlet } from "react-router";
import SecretsSettingsScreen, { clientLoader } from "#/routes/secrets-settings";
import { SecretsService } from "#/api/secrets-service";
import {
  CustomSecretPage,
  CustomSecretWithoutValue,
} from "#/api/secrets-service.types";
import SettingsService from "#/api/settings-service/settings-service.api";
import OptionService from "#/api/option-service/option-service.api";
import { MOCK_DEFAULT_USER_SETTINGS } from "#/mocks/handlers";
import { server } from "#/mocks/node";
import { Organization, OrganizationMember } from "#/types/org";
import * as orgStore from "#/stores/selected-organization-store";
import { organizationService } from "#/api/organization-service/organization-service.api";
import {
  AuditEvent,
  auditEventsService,
  OrgSecretAuditSummary,
} from "#/api/organization-service/audit-events.api";
import {
  MOCK_PERSONAL_ORG,
  MOCK_ROLE_PERMISSIONS,
  MOCK_TEAM_ORG_ACME,
} from "#/mocks/org-handlers";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";

const MOCK_SECRETS: CustomSecretWithoutValue[] = [
  {
    name: "My_Secret_1",
    description: "My first secret",
  },
  {
    name: "My_Secret_2",
    description: "My second secret",
  },
];

const createMockSecretsPage = (
  secrets: CustomSecretWithoutValue[],
): CustomSecretPage => ({
  items: secrets,
  next_page_id: null,
});

const renderSecretsSettings = () => {
  const RouterStub = createRoutesStub([
    {
      Component: () => <Outlet />,
      path: "/settings",
      children: [
        {
          Component: SecretsSettingsScreen,
          path: "/settings/secrets",
        },
        {
          Component: () => <div data-testid="git-settings-screen" />,
          path: "/settings/integrations",
        },
      ],
    },
  ]);

  return render(<RouterStub initialEntries={["/settings/secrets"]} />, {
    wrapper: ({ children }) => (
      <QueryClientProvider
        client={
          new QueryClient({
            defaultOptions: { queries: { retry: false } },
          })
        }
      >
        {children}
      </QueryClientProvider>
    ),
  });
};

beforeEach(() => {
  const getConfigSpy = vi.spyOn(OptionService, "getConfig");
  // @ts-expect-error - only return the config we need
  getConfigSpy.mockResolvedValue({
    app_mode: "oss",
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("clientLoader permission checks", () => {
  const createMockUser = (
    overrides: Partial<OrganizationMember> = {},
  ): OrganizationMember => ({
    org_id: "org-1",
    user_id: "user-1",
    email: "test@example.com",
    role: "member",
    llm_api_key: "",
    max_iterations: 100,
    llm_model: "gpt-4",
    llm_base_url: "",
    status: "active",
    permissions: MOCK_ROLE_PERMISSIONS[overrides.role ?? "member"],
    ...overrides,
  });

  const seedActiveUser = (user: Partial<OrganizationMember>) => {
    orgStore.useSelectedOrganizationStore.setState({ organizationId: "org-1" });
    vi.spyOn(organizationService, "getMe").mockResolvedValue(
      createMockUser(user),
    );
  };

  it("should export a clientLoader for route protection", () => {
    expect(clientLoader).toBeDefined();
    expect(typeof clientLoader).toBe("function");
  });

  it("should allow members to access secrets settings (all roles have manage_secrets)", async () => {
    // Arrange
    seedActiveUser({ role: "member" });

    const RouterStub = createRoutesStub([
      {
        Component: SecretsSettingsScreen,
        loader: clientLoader,
        path: "/settings/secrets",
      },
      {
        Component: () => <div data-testid="user-settings-screen" />,
        path: "/settings/user",
      },
    ]);

    // Act
    render(<RouterStub initialEntries={["/settings/secrets"]} />, {
      wrapper: ({ children }) => (
        <QueryClientProvider
          client={
            new QueryClient({
              defaultOptions: { queries: { retry: false } },
            })
          }
        >
          {children}
        </QueryClientProvider>
      ),
    });

    // Assert - should stay on secrets settings page (not redirected)
    await waitFor(() => {
      expect(screen.getByTestId("secrets-settings-screen")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("user-settings-screen")).not.toBeInTheDocument();
  });
});

describe("Content", () => {
  it("should render the secrets settings screen", () => {
    renderSecretsSettings();
    screen.getByTestId("secrets-settings-screen");
  });

  it("should NOT render a button to connect with git if they havent already in oss", async () => {
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const getSettingsSpy = vi.spyOn(SettingsService, "getSettings");
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    // @ts-expect-error - only return the config we need
    getConfigSpy.mockResolvedValue({
      app_mode: "oss",
    });
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {},
    });

    renderSecretsSettings();

    expect(getConfigSpy).toHaveBeenCalled();
    await waitFor(() => expect(searchSecretsSpy).toHaveBeenCalled());
    expect(screen.queryByTestId("connect-git-button")).not.toBeInTheDocument();
  });

  it("should render add secret button in saas mode", async () => {
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    // @ts-expect-error - only return the config we need
    getConfigSpy.mockResolvedValue({
      app_mode: "saas",
    });

    renderSecretsSettings();

    // In SAAS mode, searchSecrets is called and add secret button should be available
    await waitFor(() => expect(searchSecretsSpy).toHaveBeenCalled());
    const button = await screen.findByTestId("add-secret-button");
    expect(button).toBeInTheDocument();
    expect(screen.queryByTestId("connect-git-button")).not.toBeInTheDocument();
  });

  it("should render the add secret button beside the page title", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage([]));
    renderSecretsSettings();

    expect(await screen.findByTestId("add-secret-button")).toBeInTheDocument();
    expect(screen.getByTestId("settings-page-subtitle")).toBeInTheDocument();
  });

  it("should render an empty table when there are no existing secrets", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage([]));
    renderSecretsSettings();

    await screen.findByTestId("add-secret-button");

    await waitFor(() => {
      expect(screen.getByText("SETTINGS$NAME")).toBeInTheDocument();
    });

    expect(screen.queryAllByTestId("secret-item")).toHaveLength(0);

    expect(screen.getByText("SECRETS$DESCRIPTION")).toBeInTheDocument();
    expect(screen.getByText("SETTINGS$ACTIONS")).toBeInTheDocument();
  });

  it("should render existing secrets", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(MOCK_SECRETS));
    renderSecretsSettings();

    const secrets = await screen.findAllByTestId("secret-item");
    expect(secrets).toHaveLength(2);
  });
});

describe("Secret actions", () => {
  it("should create a new secret", async () => {
    const createSecretSpy = vi.spyOn(SecretsService, "createSecret");
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    createSecretSpy.mockResolvedValue(true);
    renderSecretsSettings();

    // render form & hide items
    expect(screen.queryByTestId("add-secret-form")).not.toBeInTheDocument();
    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    const secretForm = screen.getByTestId("add-secret-form");
    const secrets = screen.queryAllByTestId("secret-item");

    expect(screen.queryByTestId("add-secret-button")).not.toBeInTheDocument();
    expect(secretForm).toBeInTheDocument();
    expect(secrets).toHaveLength(0);

    // enter details
    const nameInput = within(secretForm).getByTestId("name-input");
    const valueInput = within(secretForm).getByTestId("value-input");
    const descriptionInput =
      within(secretForm).getByTestId("description-input");

    const submitButton = within(secretForm).getByTestId("submit-button");

    vi.clearAllMocks(); // reset mocks to check for upcoming calls

    await userEvent.type(nameInput, "My_Custom_Secret");
    await userEvent.type(valueInput, "my-custom-secret-value");
    await userEvent.type(descriptionInput, "My custom secret description");

    await userEvent.click(submitButton);

    // make POST request
    expect(createSecretSpy).toHaveBeenCalledWith(
      "My_Custom_Secret",
      "my-custom-secret-value",
      "My custom secret description",
    );

    // hide form & render items
    expect(screen.queryByTestId("add-secret-form")).not.toBeInTheDocument();
    expect(searchSecretsSpy).toHaveBeenCalled();
  });

  it("should edit a secret", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    const updateSecretSpy = vi.spyOn(SecretsService, "updateSecret");
    const createSecretSpy = vi.spyOn(SecretsService, "createSecret");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(MOCK_SECRETS));
    updateSecretSpy.mockResolvedValue(true);
    renderSecretsSettings();

    // render edit button within a secret list item
    const secrets = await screen.findAllByTestId("secret-item");
    const firstSecret = within(secrets[0]);
    const editButton = firstSecret.getByTestId("edit-secret-button");

    await userEvent.click(editButton);

    // render edit form
    const editForm = screen.getByTestId("edit-secret-form");

    expect(screen.queryByTestId("add-secret-button")).not.toBeInTheDocument();
    expect(editForm).toBeInTheDocument();
    expect(screen.queryAllByTestId("secret-item")).toHaveLength(0);

    // enter details
    const nameInput = within(editForm).getByTestId("name-input");
    const descriptionInput = within(editForm).getByTestId("description-input");
    const submitButton = within(editForm).getByTestId("submit-button");

    // value input starts blank; leaving it blank keeps the existing value
    const valueInput = within(editForm).getByLabelText(
      "SECRETS$SECRET_VALUE_LEAVE_BLANK",
    );
    expect(valueInput).toHaveValue("");

    expect(nameInput).toHaveValue("My_Secret_1");
    expect(descriptionInput).toHaveValue("My first secret");

    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, "My_Edited_Secret");

    await userEvent.clear(descriptionInput);
    await userEvent.type(descriptionInput, "My edited secret description");

    // Mock updated response for after edit
    const updatedSecrets = [
      { name: "My_Edited_Secret", description: "My edited secret description" },
      MOCK_SECRETS[1],
    ];
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(updatedSecrets));

    await userEvent.click(submitButton);

    // make POST request
    expect(updateSecretSpy).toHaveBeenCalledWith(
      "My_Secret_1",
      "My_Edited_Secret",
      "My edited secret description",
    );

    // hide form and show updated list
    await waitFor(() => {
      expect(screen.queryByTestId("edit-secret-form")).not.toBeInTheDocument();
    });

    // the value was left blank, so it is not overwritten
    expect(createSecretSpy).not.toHaveBeenCalled();

    // Wait for updated data after query invalidation
    const secretsAfterEdit = await screen.findAllByTestId("secret-item");
    expect(secretsAfterEdit).toHaveLength(2);
    expect(secretsAfterEdit[0]).toHaveTextContent(/my_edited_secret/i);
  });

  it("should replace the value of a secret when a new value is entered", async () => {
    // Arrange
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage(MOCK_SECRETS),
    );
    const updateSecretSpy = vi
      .spyOn(SecretsService, "updateSecret")
      .mockResolvedValue(true);
    const createSecretSpy = vi
      .spyOn(SecretsService, "createSecret")
      .mockResolvedValue(true);
    renderSecretsSettings();
    const secrets = await screen.findAllByTestId("secret-item");
    await userEvent.click(within(secrets[0]).getByTestId("edit-secret-button"));
    const editForm = screen.getByTestId("edit-secret-form");

    // Act
    await userEvent.type(
      within(editForm).getByTestId("value-input"),
      "my-rotated-value",
    );
    await userEvent.click(within(editForm).getByTestId("submit-button"));

    // Assert - the value is written after the name/description update
    await waitFor(() => {
      expect(createSecretSpy).toHaveBeenCalledWith(
        "My_Secret_1",
        "my-rotated-value",
        "My first secret",
      );
    });
    expect(updateSecretSpy.mock.invocationCallOrder[0]).toBeLessThan(
      createSecretSpy.mock.invocationCallOrder[0],
    );
  });

  it("should reload the list when the value cannot be saved after a rename", async () => {
    // Arrange
    const searchSecretsSpy = vi
      .spyOn(SecretsService, "searchSecrets")
      .mockResolvedValue(createMockSecretsPage(MOCK_SECRETS));
    vi.spyOn(SecretsService, "updateSecret").mockResolvedValue(true);
    vi.spyOn(SecretsService, "createSecret").mockRejectedValue(
      new Error("Failed to save the value"),
    );
    renderSecretsSettings();
    const secrets = await screen.findAllByTestId("secret-item");
    await userEvent.click(within(secrets[0]).getByTestId("edit-secret-button"));
    const editForm = screen.getByTestId("edit-secret-form");
    const nameInput = within(editForm).getByTestId("name-input");
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, "My_Renamed_Secret");
    await userEvent.type(
      within(editForm).getByTestId("value-input"),
      "my-rotated-value",
    );
    searchSecretsSpy.mockResolvedValue(
      createMockSecretsPage([
        { name: "My_Renamed_Secret", description: "My first secret" },
        MOCK_SECRETS[1],
      ]),
    );

    // Act
    await userEvent.click(within(editForm).getByTestId("submit-button"));

    // Assert - the rename already went through, so the list shows it
    await waitFor(() => {
      expect(screen.getAllByTestId("secret-item")[0]).toHaveTextContent(
        "My_Renamed_Secret",
      );
    });
  });

  it("should be able to cancel the create or edit form", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(MOCK_SECRETS));
    renderSecretsSettings();

    // render form & hide items
    expect(screen.queryByTestId("add-secret-form")).not.toBeInTheDocument();
    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);
    const secretForm = screen.getByTestId("add-secret-form");
    expect(secretForm).toBeInTheDocument();

    // cancel button
    const cancelButton = within(secretForm).getByTestId("cancel-button");
    await userEvent.click(cancelButton);
    expect(screen.queryByTestId("add-secret-form")).not.toBeInTheDocument();
    expect(screen.queryByTestId("add-secret-button")).toBeInTheDocument();

    // render edit button within a secret list item
    const secrets = await screen.findAllByTestId("secret-item");
    const firstSecret = within(secrets[0]);
    const editButton = firstSecret.getByTestId("edit-secret-button");
    await userEvent.click(editButton);

    // render edit form
    const editForm = screen.getByTestId("edit-secret-form");
    expect(editForm).toBeInTheDocument();
    expect(screen.queryAllByTestId("secret-item")).toHaveLength(0);

    // cancel button
    const cancelEditButton = within(editForm).getByTestId("cancel-button");
    await userEvent.click(cancelEditButton);
    expect(screen.queryByTestId("edit-secret-form")).not.toBeInTheDocument();
    expect(screen.queryAllByTestId("secret-item")).toHaveLength(2);
  });

  it("should undo the optimistic update if the request fails", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    const updateSecretSpy = vi.spyOn(SecretsService, "updateSecret");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(MOCK_SECRETS));
    updateSecretSpy.mockRejectedValue(new Error("Failed to update secret"));
    renderSecretsSettings();

    // render edit button within a secret list item
    const secrets = await screen.findAllByTestId("secret-item");
    const firstSecret = within(secrets[0]);
    const editButton = firstSecret.getByTestId("edit-secret-button");

    await userEvent.click(editButton);

    // render edit form
    const editForm = screen.getByTestId("edit-secret-form");

    expect(editForm).toBeInTheDocument();
    expect(screen.queryAllByTestId("secret-item")).toHaveLength(0);

    // enter details
    const nameInput = within(editForm).getByTestId("name-input");
    const submitButton = within(editForm).getByTestId("submit-button");

    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, "My_Edited_Secret");
    await userEvent.click(submitButton);

    // make POST request
    expect(updateSecretSpy).toHaveBeenCalledWith(
      "My_Secret_1",
      "My_Edited_Secret",
      "My first secret",
    );

    // hide form
    expect(screen.queryByTestId("edit-secret-form")).not.toBeInTheDocument();

    // no optimistic update
    const updatedSecrets = await screen.findAllByTestId("secret-item");
    expect(updatedSecrets).toHaveLength(2);
    expect(updatedSecrets[0]).not.toHaveTextContent(/my edited secret/i);
  });

  it("should remove the secret from the list after deletion", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    const deleteSecretSpy = vi.spyOn(SecretsService, "deleteSecret");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(MOCK_SECRETS));
    deleteSecretSpy.mockResolvedValue(true);
    renderSecretsSettings();

    // render delete button within a secret list item
    const secrets = await screen.findAllByTestId("secret-item");
    const secondSecret = within(secrets[1]);
    const deleteButton = secondSecret.getByTestId("delete-secret-button");
    await userEvent.click(deleteButton);

    // confirmation modal
    const confirmationModal = screen.getByTestId("confirmation-modal");
    const confirmButton =
      within(confirmationModal).getByTestId("confirm-button");

    // Mock updated response after deletion
    searchSecretsSpy.mockResolvedValue(
      createMockSecretsPage([MOCK_SECRETS[0]]),
    );

    await userEvent.click(confirmButton);

    // make DELETE request
    expect(deleteSecretSpy).toHaveBeenCalledWith("My_Secret_2");
    expect(screen.queryByTestId("confirmation-modal")).not.toBeInTheDocument();

    // Wait for updated list after query invalidation
    await waitFor(() => {
      expect(screen.queryAllByTestId("secret-item")).toHaveLength(1);
    });
    expect(screen.queryByText("My_Secret_2")).not.toBeInTheDocument();
  });

  it("should be able to cancel the delete confirmation modal", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    const deleteSecretSpy = vi.spyOn(SecretsService, "deleteSecret");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(MOCK_SECRETS));
    deleteSecretSpy.mockResolvedValue(true);
    renderSecretsSettings();

    // render delete button within a secret list item
    const secrets = await screen.findAllByTestId("secret-item");
    const secondSecret = within(secrets[1]);
    const deleteButton = secondSecret.getByTestId("delete-secret-button");
    await userEvent.click(deleteButton);

    // confirmation modal
    const confirmationModal = screen.getByTestId("confirmation-modal");
    const cancelButton = within(confirmationModal).getByTestId("cancel-button");
    await userEvent.click(cancelButton);

    // no DELETE request
    expect(deleteSecretSpy).not.toHaveBeenCalled();
    expect(screen.queryByTestId("confirmation-modal")).not.toBeInTheDocument();
    expect(screen.queryAllByTestId("secret-item")).toHaveLength(2);
  });

  it("should revert the optimistic update if the request fails", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    const deleteSecretSpy = vi.spyOn(SecretsService, "deleteSecret");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(MOCK_SECRETS));
    deleteSecretSpy.mockRejectedValue(new Error("Failed to delete secret"));
    renderSecretsSettings();

    // render delete button within a secret list item
    const secrets = await screen.findAllByTestId("secret-item");
    const secondSecret = within(secrets[1]);
    const deleteButton = secondSecret.getByTestId("delete-secret-button");
    await userEvent.click(deleteButton);

    // confirmation modal
    const confirmationModal = screen.getByTestId("confirmation-modal");
    const confirmButton =
      within(confirmationModal).getByTestId("confirm-button");
    await userEvent.click(confirmButton);

    // make DELETE request
    expect(deleteSecretSpy).toHaveBeenCalledWith("My_Secret_2");
    expect(screen.queryByTestId("confirmation-modal")).not.toBeInTheDocument();

    // optimistic update
    expect(screen.queryAllByTestId("secret-item")).toHaveLength(2);
    expect(screen.queryByText("My_Secret_2")).toBeInTheDocument();
  });

  it("should hide the table and add button when in form view", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage([]));
    renderSecretsSettings();

    // Initially should show the add button and wait for table to load
    const button = await screen.findByTestId("add-secret-button");
    await waitFor(() => {
      expect(screen.getByText("SETTINGS$NAME")).toBeInTheDocument();
    });

    await userEvent.click(button);

    // When in form view, should hide the add button and table
    const secretForm = screen.getByTestId("add-secret-form");
    expect(secretForm).toBeInTheDocument();
    expect(screen.queryByTestId("add-secret-button")).not.toBeInTheDocument();
    expect(screen.queryByText("SETTINGS$NAME")).not.toBeInTheDocument();
  });

  it("validates the secret name inline and blocks an invalid save", async () => {
    const createSecretSpy = vi.spyOn(SecretsService, "createSecret");
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    renderSecretsSettings();

    await userEvent.click(await screen.findByTestId("add-secret-button"));

    const secretForm = screen.getByTestId("add-secret-form");
    const nameInput = within(secretForm).getByTestId("name-input");
    const valueInput = within(secretForm).getByTestId("value-input");
    const submitButton = within(secretForm).getByTestId("submit-button");
    const rule = within(secretForm).getByTestId("name-input-rule");

    // the rule is shown under the field while adding
    expect(rule).toHaveTextContent("SETTINGS$SECRET_NAME_PATTERN_TITLE");
    expect(rule).toHaveClass("text-muted");
    expect(nameInput).toHaveAttribute("aria-invalid", "false");

    // a name that fails the rule marks the field invalid and disables Save
    await userEvent.type(nameInput, "9bad-name");
    await userEvent.type(valueInput, "secret-value");

    expect(nameInput).toHaveAttribute("aria-invalid", "true");
    expect(rule).toHaveClass("text-danger");
    expect(submitButton).toBeDisabled();

    // even a direct submit never reaches the API
    fireEvent.submit(secretForm);
    expect(createSecretSpy).not.toHaveBeenCalled();

    // a valid name clears the invalid state
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, "GOOD_NAME");

    expect(nameInput).toHaveAttribute("aria-invalid", "false");
    expect(rule).toHaveClass("text-muted");
    expect(submitButton).toBeEnabled();

    await userEvent.click(submitButton);
    expect(createSecretSpy).toHaveBeenCalledWith(
      "GOOD_NAME",
      "secret-value",
      undefined,
    );
  });

  it("accepts a 64-character secret name and rejects a 65-character one", async () => {
    const createSecretSpy = vi.spyOn(SecretsService, "createSecret");
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    renderSecretsSettings();

    await userEvent.click(await screen.findByTestId("add-secret-button"));

    const secretForm = screen.getByTestId("add-secret-form");
    const nameInput = within(secretForm).getByTestId("name-input");
    const valueInput = within(secretForm).getByTestId("value-input");
    const submitButton = within(secretForm).getByTestId("submit-button");
    const name64 = `A${"b".repeat(63)}`;
    const name65 = `A${"b".repeat(64)}`;

    await userEvent.type(nameInput, name65);
    await userEvent.type(valueInput, "secret-value");

    expect(nameInput).toHaveAttribute("aria-invalid", "true");
    expect(submitButton).toBeDisabled();

    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, name64);

    expect(nameInput).toHaveAttribute("aria-invalid", "false");
    expect(submitButton).toBeEnabled();

    await userEvent.click(submitButton);
    expect(createSecretSpy).toHaveBeenCalledWith(
      name64,
      "secret-value",
      undefined,
    );
  });

  it("should not allow spaces in secret names", async () => {
    const createSecretSpy = vi.spyOn(SecretsService, "createSecret");
    renderSecretsSettings();

    // render form & hide items
    expect(screen.queryByTestId("add-secret-form")).not.toBeInTheDocument();
    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    const secretForm = screen.getByTestId("add-secret-form");
    expect(secretForm).toBeInTheDocument();

    // enter details
    const nameInput = within(secretForm).getByTestId("name-input");
    const valueInput = within(secretForm).getByTestId("value-input");
    const submitButton = within(secretForm).getByTestId("submit-button");

    await userEvent.type(nameInput, "My Custom Secret With Spaces");
    await userEvent.type(valueInput, "my-custom-secret-value");
    await userEvent.click(submitButton);

    // make POST request
    expect(createSecretSpy).not.toHaveBeenCalled();

    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, "MyCustomSecret");
    await userEvent.click(submitButton);

    expect(createSecretSpy).toHaveBeenCalledWith(
      "MyCustomSecret",
      "my-custom-secret-value",
      undefined,
    );
  });

  it("should not allow existing secret names", async () => {
    const createSecretSpy = vi.spyOn(SecretsService, "createSecret");
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(MOCK_SECRETS.slice(0, 1)));
    renderSecretsSettings();

    // render form & hide items
    expect(screen.queryByTestId("add-secret-form")).not.toBeInTheDocument();
    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    const secretForm = screen.getByTestId("add-secret-form");
    expect(secretForm).toBeInTheDocument();

    // enter details
    const nameInput = within(secretForm).getByTestId("name-input");
    const valueInput = within(secretForm).getByTestId("value-input");
    const submitButton = within(secretForm).getByTestId("submit-button");

    await userEvent.type(nameInput, "My_Secret_1");
    await userEvent.type(valueInput, "my-custom-secret-value");
    await userEvent.click(submitButton);

    // make POST request
    expect(createSecretSpy).not.toHaveBeenCalled();
    expect(
      screen.queryByText("SECRETS$SECRET_ALREADY_EXISTS"),
    ).toBeInTheDocument();

    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, "My_Custom_Secret");

    await userEvent.clear(valueInput);
    await userEvent.type(valueInput, "my-custom-secret-value");

    await userEvent.click(submitButton);

    expect(createSecretSpy).toHaveBeenCalledWith(
      "My_Custom_Secret",
      "my-custom-secret-value",
      undefined,
    );
    expect(
      screen.queryByText("SECRETS$SECRET_VALUE_REQUIRED"),
    ).not.toBeInTheDocument();
  });

  it("should not submit whitespace secret names or values", async () => {
    const createSecretSpy = vi.spyOn(SecretsService, "createSecret");
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage([]));
    renderSecretsSettings();

    // render form & hide items
    expect(screen.queryByTestId("add-secret-form")).not.toBeInTheDocument();
    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    const secretForm = screen.getByTestId("add-secret-form");
    expect(secretForm).toBeInTheDocument();

    // enter details
    const nameInput = within(secretForm).getByTestId("name-input");
    const valueInput = within(secretForm).getByTestId("value-input");
    const submitButton = within(secretForm).getByTestId("submit-button");

    await userEvent.type(nameInput, "   ");
    await userEvent.type(valueInput, "my-custom-secret-value");
    await userEvent.click(submitButton);

    // make POST request
    expect(createSecretSpy).not.toHaveBeenCalled();

    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, "My_Custom_Secret");

    await userEvent.clear(valueInput);
    await userEvent.type(valueInput, "   ");

    await userEvent.click(submitButton);

    expect(createSecretSpy).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(
        screen.queryByText("SECRETS$SECRET_VALUE_REQUIRED"),
      ).toBeInTheDocument();
    });
  });

  it("should not reset ipout values on an invalid submit", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    const createSecretSpy = vi.spyOn(SecretsService, "createSecret");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage(MOCK_SECRETS));

    renderSecretsSettings();

    // render form & hide items
    expect(screen.queryByTestId("add-secret-form")).not.toBeInTheDocument();
    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    const secretForm = screen.getByTestId("add-secret-form");
    expect(secretForm).toBeInTheDocument();

    // enter details
    const nameInput = within(secretForm).getByTestId("name-input");
    const valueInput = within(secretForm).getByTestId("value-input");
    const submitButton = within(secretForm).getByTestId("submit-button");

    await userEvent.type(nameInput, MOCK_SECRETS[0].name);
    await userEvent.type(valueInput, "my-custom-secret-value");
    await userEvent.click(submitButton);

    // make POST request
    expect(createSecretSpy).not.toHaveBeenCalled();
    expect(
      screen.queryByText("SECRETS$SECRET_ALREADY_EXISTS"),
    ).toBeInTheDocument();

    expect(nameInput).toHaveValue(MOCK_SECRETS[0].name);
    expect(valueInput).toHaveValue("my-custom-secret-value");
  });
});

describe("Organization-scoped secrets", () => {
  const createMockUser = (
    overrides: Partial<OrganizationMember> = {},
  ): OrganizationMember => ({
    org_id: "org-1",
    user_id: "user-1",
    email: "test@example.com",
    role: "member",
    llm_api_key: "",
    max_iterations: 100,
    llm_model: "gpt-4",
    llm_base_url: "",
    status: "active",
    permissions: MOCK_ROLE_PERMISSIONS[overrides.role ?? "member"],
    ...overrides,
  });

  const renderSaasSecretsSettings = (role: OrganizationMember["role"]) => {
    // @ts-expect-error - only return the config we need
    vi.spyOn(OptionService, "getConfig").mockResolvedValue({
      app_mode: "saas",
    });
    orgStore.useSelectedOrganizationStore.setState({ organizationId: "org-1" });
    vi.spyOn(organizationService, "getMe").mockResolvedValue(
      createMockUser({ role }),
    );

    const RouterStub = createRoutesStub([
      {
        Component: () => <Outlet />,
        path: "/settings",
        children: [
          {
            Component: SecretsSettingsScreen,
            path: "/settings/secrets",
          },
        ],
      },
    ]);

    return render(<RouterStub initialEntries={["/settings/secrets"]} />, {
      wrapper: ({ children }) => (
        <QueryClientProvider
          client={
            new QueryClient({
              defaultOptions: { queries: { retry: false } },
            })
          }
        >
          {children}
        </QueryClientProvider>
      ),
    });
  };

  it("should show the share-with-org checkbox for admins", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage([]));
    renderSaasSecretsSettings("admin");

    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    expect(
      await screen.findByTestId("share-with-org-checkbox"),
    ).toBeInTheDocument();
  });

  it("should show the share-with-org checkbox for owners", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage([]));
    renderSaasSecretsSettings("owner");

    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    expect(
      await screen.findByTestId("share-with-org-checkbox"),
    ).toBeInTheDocument();
  });

  it("should NOT show the share-with-org checkbox for members", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage([]));
    renderSaasSecretsSettings("member");

    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    const form = await screen.findByTestId("add-secret-form");
    expect(form).toBeInTheDocument();
    expect(
      within(form).queryByTestId("share-with-org-checkbox"),
    ).not.toBeInTheDocument();
  });

  it("should call createOrgSecret when the share checkbox is checked", async () => {
    const searchSecretsSpy = vi.spyOn(SecretsService, "searchSecrets");
    searchSecretsSpy.mockResolvedValue(createMockSecretsPage([]));
    const createOrgSecretSpy = vi
      .spyOn(organizationService, "createOrgSecret")
      .mockResolvedValue(true);
    renderSaasSecretsSettings("admin");

    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    const form = await screen.findByTestId("add-secret-form");
    const nameInput = within(form).getByTestId("name-input");
    const valueInput = within(form).getByTestId("value-input");
    const submitButton = within(form).getByTestId("submit-button");
    const shareCheckbox = within(form).getByTestId("share-with-org-checkbox");

    await userEvent.type(nameInput, "Org_Secret");
    await userEvent.type(valueInput, "org-secret-value");
    await userEvent.click(shareCheckbox);
    await userEvent.click(submitButton);

    expect(createOrgSecretSpy).toHaveBeenCalledWith("org-1", {
      name: "Org_Secret",
      value: "org-secret-value",
      description: undefined,
    });
  });

  it("blocks an invalid name before saving a shared org secret", async () => {
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    const createOrgSecretSpy = vi
      .spyOn(organizationService, "createOrgSecret")
      .mockResolvedValue(true);
    renderSaasSecretsSettings("admin");

    const button = await screen.findByTestId("add-secret-button");
    await userEvent.click(button);

    const form = await screen.findByTestId("add-secret-form");
    const nameInput = within(form).getByTestId("name-input");
    const valueInput = within(form).getByTestId("value-input");
    const submitButton = within(form).getByTestId("submit-button");
    const shareCheckbox = within(form).getByTestId("share-with-org-checkbox");

    await userEvent.type(nameInput, "Org-Secret");
    await userEvent.type(valueInput, "org-secret-value");
    await userEvent.click(shareCheckbox);

    expect(nameInput).toHaveAttribute("aria-invalid", "true");
    expect(submitButton).toBeDisabled();

    fireEvent.submit(form);
    expect(createOrgSecretSpy).not.toHaveBeenCalled();

    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, "Org_Secret");
    await userEvent.click(submitButton);

    expect(createOrgSecretSpy).toHaveBeenCalledWith("org-1", {
      name: "Org_Secret",
      value: "org-secret-value",
      description: undefined,
    });
  });

  const PERSONAL_SECRET: CustomSecretWithoutValue = {
    name: "Personal_Secret",
    description: "mine",
    scope: "personal",
  };
  const ORG_SECRET: CustomSecretWithoutValue = {
    name: "Org_Shared_Secret",
    description: "shared",
    scope: "organization",
  };

  const mockPersonalAndOrgSecrets = () => {
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([PERSONAL_SECRET]),
    );
    vi.spyOn(organizationService, "getOrgSecrets").mockResolvedValue(
      createMockSecretsPage([ORG_SECRET]),
    );
  };

  const getOrgSecretItems = async () => {
    const orgSection = await screen.findByTestId("org-secrets-section");
    return within(orgSection).getAllByTestId("secret-item");
  };

  it("should list org-scoped secrets in their own section", async () => {
    mockPersonalAndOrgSecrets();
    renderSaasSecretsSettings("member");

    const orgSection = await screen.findByTestId("org-secrets-section");
    expect(
      within(orgSection).getByText("SECRETS$ORG_SECRETS_TITLE"),
    ).toBeInTheDocument();
    const orgItems = within(orgSection).getAllByTestId("secret-item");
    expect(orgItems).toHaveLength(1);
    expect(orgItems[0]).toHaveTextContent("Org_Shared_Secret");

    // The personal table lists only personal secrets
    const personalItems = within(
      screen.getByTestId("table-scroll"),
    ).getAllByTestId("secret-item");
    expect(personalItems).toHaveLength(1);
    expect(personalItems[0]).toHaveTextContent("Personal_Secret");
  });

  it("should hide edit/delete buttons for org-scoped secrets when user is a member", async () => {
    mockPersonalAndOrgSecrets();
    renderSaasSecretsSettings("member");

    const [orgItem] = await getOrgSecretItems();
    // Org-shared secret: no edit/delete buttons (member lacks manage_org_secrets)
    expect(
      within(orgItem).queryByTestId("edit-secret-button"),
    ).not.toBeInTheDocument();
    expect(
      within(orgItem).queryByTestId("delete-secret-button"),
    ).not.toBeInTheDocument();
    // Personal secret: edit/delete buttons present
    const [personalItem] = within(
      screen.getByTestId("table-scroll"),
    ).getAllByTestId("secret-item");
    expect(
      within(personalItem).getByTestId("edit-secret-button"),
    ).toBeInTheDocument();
    expect(
      within(personalItem).getByTestId("delete-secret-button"),
    ).toBeInTheDocument();
  });

  it("should hide edit/delete buttons for system-managed secrets", async () => {
    const SYSTEM_SECRET: CustomSecretWithoutValue = {
      name: "OPENHANDS_API_KEY",
      description: "OpenHands API key (system-managed)",
      scope: "personal",
      system_managed: true,
    };
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([PERSONAL_SECRET, SYSTEM_SECRET]),
    );
    vi.spyOn(organizationService, "getOrgSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    renderSaasSecretsSettings("member");

    const personalTable = await screen.findByTestId("table-scroll");
    const [personalItem, systemItem] =
      await within(personalTable).findAllByTestId("secret-item");
    expect(systemItem).toHaveTextContent("OPENHANDS_API_KEY");
    // System-managed secret: the backend cannot edit or delete it
    expect(
      within(systemItem).queryByTestId("edit-secret-button"),
    ).not.toBeInTheDocument();
    expect(
      within(systemItem).queryByTestId("delete-secret-button"),
    ).not.toBeInTheDocument();
    // A stored personal secret keeps its actions
    expect(
      within(personalItem).getByTestId("edit-secret-button"),
    ).toBeInTheDocument();
    expect(
      within(personalItem).getByTestId("delete-secret-button"),
    ).toBeInTheDocument();
  });

  it("should show edit/delete buttons for org-scoped secrets when user is an admin", async () => {
    mockPersonalAndOrgSecrets();
    renderSaasSecretsSettings("admin");

    const [orgItem] = await getOrgSecretItems();
    // Wait for the me query to resolve and the component to re-render with
    // the admin role (which grants manage_org_secrets).
    expect(
      await within(orgItem).findByTestId("edit-secret-button"),
    ).toBeInTheDocument();
    expect(
      within(orgItem).getByTestId("delete-secret-button"),
    ).toBeInTheDocument();
  });

  it("should call deleteOrgSecret when deleting an org-scoped secret as admin", async () => {
    mockPersonalAndOrgSecrets();
    const deleteOrgSecretSpy = vi
      .spyOn(organizationService, "deleteOrgSecret")
      .mockResolvedValue(true);
    renderSaasSecretsSettings("admin");

    const [orgItem] = await getOrgSecretItems();
    const deleteButton = await within(orgItem).findByTestId(
      "delete-secret-button",
    );
    await userEvent.click(deleteButton);

    const confirmationModal = screen.getByTestId("confirmation-modal");
    const confirmButton =
      within(confirmationModal).getByTestId("confirm-button");
    await userEvent.click(confirmButton);

    expect(deleteOrgSecretSpy).toHaveBeenCalledWith(
      "org-1",
      "Org_Shared_Secret",
    );
  });

  it("should not render the organization section when there are no org secrets", async () => {
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([PERSONAL_SECRET]),
    );
    const getOrgSecretsSpy = vi
      .spyOn(organizationService, "getOrgSecrets")
      .mockResolvedValue(createMockSecretsPage([]));
    renderSaasSecretsSettings("admin");

    await screen.findAllByTestId("secret-item");
    await waitFor(() => expect(getOrgSecretsSpy).toHaveBeenCalled());
    expect(screen.queryByTestId("org-secrets-section")).not.toBeInTheDocument();
  });

  it("should update an org-scoped secret through the org endpoint when edited from its section", async () => {
    mockPersonalAndOrgSecrets();
    const updateOrgSecretSpy = vi
      .spyOn(organizationService, "updateOrgSecret")
      .mockResolvedValue(true);
    const replaceOrgSecretValueSpy = vi.spyOn(
      organizationService,
      "replaceOrgSecretValue",
    );
    renderSaasSecretsSettings("admin");

    const [orgItem] = await getOrgSecretItems();
    await userEvent.click(
      await within(orgItem).findByTestId("edit-secret-button"),
    );

    const editForm = await screen.findByTestId("edit-secret-form");
    expect(within(editForm).getByTestId("name-input")).toHaveValue(
      "Org_Shared_Secret",
    );
    expect(
      within(editForm).getByTestId("share-with-org-checkbox"),
    ).toBeChecked();
    const descriptionInput = within(editForm).getByTestId("description-input");
    expect(descriptionInput).toHaveValue("shared");

    await userEvent.clear(descriptionInput);
    await userEvent.type(descriptionInput, "rotated last week");
    await userEvent.click(within(editForm).getByTestId("submit-button"));

    expect(updateOrgSecretSpy).toHaveBeenCalledWith(
      "org-1",
      "Org_Shared_Secret",
      { name: "Org_Shared_Secret", description: "rotated last week" },
    );

    // the value was left blank, so it is not replaced
    await waitFor(() => {
      expect(screen.queryByTestId("edit-secret-form")).not.toBeInTheDocument();
    });
    expect(replaceOrgSecretValueSpy).not.toHaveBeenCalled();
  });

  it("should replace the value of an org-scoped secret when a new value is entered", async () => {
    // Arrange
    mockPersonalAndOrgSecrets();
    vi.spyOn(organizationService, "updateOrgSecret").mockResolvedValue(true);
    const currentVersion = "11111111-1111-4111-8111-111111111111";
    let replacement: Record<string, unknown> | undefined;
    server.use(
      http.get(
        "/api/organizations/org-1/secrets/Org_Shared_Secret/version",
        () => HttpResponse.json({ version: currentVersion }),
      ),
      http.put(
        "/api/organizations/org-1/secrets/Org_Shared_Secret/value",
        async ({ request }) => {
          replacement = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ version: currentVersion });
        },
      ),
    );
    renderSaasSecretsSettings("admin");
    const [orgItem] = await getOrgSecretItems();
    await userEvent.click(
      await within(orgItem).findByTestId("edit-secret-button"),
    );
    const editForm = await screen.findByTestId("edit-secret-form");

    // Act
    await userEvent.type(
      within(editForm).getByTestId("value-input"),
      "rotated-org-value",
    );
    await userEvent.click(within(editForm).getByTestId("submit-button"));

    // Assert - replaces the value against the version it just read
    await waitFor(() => {
      expect(replacement).toEqual({
        value: "rotated-org-value",
        expected_version: currentVersion,
        request_id: expect.any(String),
      });
    });
  });

  it("should not request org secrets in OSS mode", async () => {
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage(MOCK_SECRETS),
    );
    const getOrgSecretsSpy = vi.spyOn(organizationService, "getOrgSecrets");
    renderSecretsSettings();

    await screen.findAllByTestId("secret-item");
    expect(getOrgSecretsSpy).not.toHaveBeenCalled();
  });

  it("should list read-only OAuth access tokens in their own section", async () => {
    mockPersonalAndOrgSecrets();
    vi.spyOn(SecretsService, "getOAuthTokenSecrets").mockResolvedValue({
      items: [
        {
          name: "GITHUB_TOKEN",
          description: "GITHUB authentication token",
          provider: "github",
        },
      ],
    });
    renderSaasSecretsSettings("owner");

    const section = await screen.findByTestId("oauth-tokens-section");
    expect(
      within(section).getByText("SECRETS$OAUTH_TOKENS_TITLE"),
    ).toBeInTheDocument();
    const items = within(section).getAllByTestId("secret-item");
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent("GITHUB_TOKEN");
    expect(items[0]).toHaveTextContent("GITHUB authentication token");
    expect(
      within(section).queryByTestId("edit-secret-button"),
    ).not.toBeInTheDocument();
    expect(
      within(section).queryByTestId("delete-secret-button"),
    ).not.toBeInTheDocument();
    expect(
      within(section).getByRole("link", {
        name: "SECRETS$OAUTH_TOKENS_MANAGE_LINK",
      }),
    ).toHaveAttribute("href", "/settings/integrations");
  });

  it("should not render the OAuth access tokens section when no account is connected", async () => {
    mockPersonalAndOrgSecrets();
    const getOAuthTokenSecretsSpy = vi
      .spyOn(SecretsService, "getOAuthTokenSecrets")
      .mockResolvedValue({ items: [] });
    renderSaasSecretsSettings("owner");

    await screen.findAllByTestId("secret-item");
    await waitFor(() => expect(getOAuthTokenSecretsSpy).toHaveBeenCalled());
    expect(
      screen.queryByTestId("oauth-tokens-section"),
    ).not.toBeInTheDocument();
  });

  describe("Audit log details", () => {
    const auditEvent = (overrides: Partial<AuditEvent> = {}): AuditEvent => ({
      event_id: "event-1",
      occurred_at: "2026-12-01T20:41:00+00:00",
      action: "org.secret.created",
      category: "secret",
      outcome: "success",
      actor_type: "user",
      actor_user_id: "1",
      actor_email: "alice@acme.org",
      actor_role: "admin",
      auth_method: "session",
      target_type: "org_secret",
      target_id: ORG_SECRET.name,
      target_name: ORG_SECRET.name,
      changes: [],
      metadata: {},
      ip: "203.0.113.9",
      user_agent: "Mozilla/5.0",
      request_id: null,
      source: "app",
      ...overrides,
    });

    /** Signs the user in to `org` with `role`, the audit log on or off. */
    const signIn = (
      role: OrganizationMember["role"],
      {
        auditLog = true,
        org = MOCK_TEAM_ORG_ACME,
      }: { auditLog?: boolean; org?: Organization } = {},
    ) => {
      const config = createMockWebClientConfig({ app_mode: "saas" });
      config.feature_flags.enable_audit_log = auditLog;
      vi.spyOn(OptionService, "getConfig").mockResolvedValue(config);
      orgStore.useSelectedOrganizationStore.setState({
        organizationId: org.id,
      });
      vi.spyOn(organizationService, "getOrganizations").mockResolvedValue({
        items: [org],
        currentOrgId: org.id,
      });
      vi.spyOn(organizationService, "getMe").mockResolvedValue(
        createMockUser({ role, org_id: org.id }),
      );
    };

    const serveAuditSummaries = (summaries: OrgSecretAuditSummary[]) =>
      vi
        .spyOn(auditEventsService, "listSecretSummaries")
        .mockResolvedValue(summaries);

    it("should show who created an org secret and who changed it last", async () => {
      // Arrange
      signIn("admin");
      mockPersonalAndOrgSecrets();
      serveAuditSummaries([
        {
          name: ORG_SECRET.name,
          created: auditEvent(),
          last_changed: auditEvent({
            action: "org.secret.value_replaced",
            actor_email: "bob@acme.org",
          }),
        },
      ]);

      // Act
      renderSecretsSettings();

      // Assert
      const orgSection = await screen.findByTestId("org-secrets-section");
      expect(
        await within(orgSection).findByText("alice@acme.org"),
      ).toBeInTheDocument();
      expect(within(orgSection).getByText("bob@acme.org")).toBeInTheDocument();
      expect(orgSection).toHaveTextContent(
        "AUDIT_LOG$ACTION_ORG_SECRET_VALUE_REPLACED",
      );
    });

    it("should say the creator is unknown when the audit log no longer has the creation", async () => {
      // Arrange
      signIn("admin");
      mockPersonalAndOrgSecrets();
      serveAuditSummaries([
        {
          name: ORG_SECRET.name,
          created: null,
          last_changed: auditEvent({
            action: "org.secret.updated",
            actor_email: "bob@acme.org",
          }),
        },
      ]);

      // Act
      renderSecretsSettings();

      // Assert
      const orgSection = await screen.findByTestId("org-secrets-section");
      expect(
        await within(orgSection).findByText("bob@acme.org"),
      ).toBeInTheDocument();
      expect(within(orgSection).getAllByText("COMMON$UNKNOWN")).toHaveLength(1);
    });

    it("should say both are unknown for an org secret the audit log has nothing on", async () => {
      // Arrange
      signIn("admin");
      mockPersonalAndOrgSecrets();
      serveAuditSummaries([]);

      // Act
      renderSecretsSettings();

      // Assert
      const orgSection = await screen.findByTestId("org-secrets-section");
      expect(
        await within(orgSection).findAllByText("COMMON$UNKNOWN"),
      ).toHaveLength(2);
    });

    it("should link an org secret to its history in the audit log", async () => {
      // Arrange
      signIn("admin");
      mockPersonalAndOrgSecrets();
      serveAuditSummaries([]);

      // Act
      renderSecretsSettings();

      // Assert
      const orgSection = await screen.findByTestId("org-secrets-section");
      expect(
        await within(orgSection).findByTestId("view-secret-history-link"),
      ).toHaveAttribute(
        "href",
        "/settings/audit-log?secret_history=Org_Shared_Secret",
      );
    });

    it.each([
      ["a member", "member", {}],
      ["an admin while the audit log is off", "admin", { auditLog: false }],
      [
        "the owner of a personal workspace",
        "owner",
        { org: MOCK_PERSONAL_ORG },
      ],
    ] as const)(
      "should not show audit log details to %s",
      async (_, role, options) => {
        // Arrange
        signIn(role, options);
        mockPersonalAndOrgSecrets();
        const listSummariesSpy = serveAuditSummaries([]);

        // Act
        renderSecretsSettings();

        // Assert
        const [orgItem] = await getOrgSecretItems();
        await waitFor(() => {
          expect(organizationService.getMe).toHaveBeenCalled();
          expect(organizationService.getOrganizations).toHaveBeenCalled();
        });
        expect(
          within(orgItem).queryByTestId("view-secret-history-link"),
        ).not.toBeInTheDocument();
        expect(
          screen.queryByText("AUDIT_LOG$CREATED_BY"),
        ).not.toBeInTheDocument();
        expect(listSummariesSpy).not.toHaveBeenCalled();
      },
    );
  });
});

describe("Proxy delivery", () => {
  const PROXIED_SECRET: CustomSecretWithoutValue = {
    name: "Proxied_Secret",
    description: "internal API",
    scope: "personal",
    delivery: "proxy",
    proxy_hosts: ["api.example.com"],
  };
  const DIRECT_SECRET: CustomSecretWithoutValue = {
    name: "Direct_Secret",
    description: "plain",
    scope: "personal",
  };

  // A Super Admin turned the beta on, and the server answers whether the
  // selected organization is on its allowlist with the secret proxy running.
  const enableSecretProxy = (
    appMode: "oss" | "saas" = "oss",
    orgAvailable = true,
  ) => {
    const config = {
      app_mode: appMode,
      feature_flags: { enable_secret_proxy: true },
    };
    // @ts-expect-error - only return the config we need
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(config);
    orgStore.useSelectedOrganizationStore.setState({ organizationId: "org-1" });
    return vi
      .spyOn(SecretsService, "getSecretProxyAvailability")
      .mockResolvedValue({ available: orgAvailable });
  };

  const openAddForm = async () => {
    await userEvent.click(await screen.findByTestId("add-secret-button"));
    return screen.findByTestId("add-secret-form");
  };

  it("should not offer proxy delivery when the deployment runs no secret proxy", async () => {
    // Arrange
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    renderSecretsSettings();

    // Act
    const form = await openAddForm();
    await waitFor(() => expect(getConfigSpy).toHaveBeenCalled());
    await getConfigSpy.mock.results[0].value;

    // Assert
    expect(
      within(form).queryByTestId("proxy-delivery-checkbox"),
    ).not.toBeInTheDocument();
  });

  it("should not offer proxy delivery to an organization outside the beta allowlist", async () => {
    // Arrange
    const availabilitySpy = enableSecretProxy("oss", false);
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    renderSecretsSettings();

    // Act
    const form = await openAddForm();
    await waitFor(() => expect(availabilitySpy).toHaveBeenCalled());
    await availabilitySpy.mock.results[0].value;

    // Assert
    expect(
      within(form).queryByTestId("proxy-delivery-checkbox"),
    ).not.toBeInTheDocument();
  });

  it("should save a new secret with proxy delivery and its approved hosts", async () => {
    // Arrange
    enableSecretProxy();
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    const createSecretSpy = vi
      .spyOn(SecretsService, "createSecret")
      .mockResolvedValue(true);
    renderSecretsSettings();
    const form = await openAddForm();

    // Act
    await userEvent.type(within(form).getByTestId("name-input"), "API_TOKEN");
    await userEvent.type(within(form).getByTestId("value-input"), "s3cret");
    await userEvent.click(
      await within(form).findByTestId("proxy-delivery-checkbox"),
    );
    await userEvent.type(
      within(form).getByTestId("proxy-hosts-input"),
      "api.example.com, *.example.org",
    );
    await userEvent.click(within(form).getByTestId("submit-button"));

    // Assert
    expect(createSecretSpy).toHaveBeenCalledWith(
      "API_TOKEN",
      "s3cret",
      undefined,
      { delivery: "proxy", proxy_hosts: ["api.example.com", "*.example.org"] },
    );
  });

  it("should ask for an approved host before saving a proxy-delivered secret", async () => {
    // Arrange
    enableSecretProxy();
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    const createSecretSpy = vi.spyOn(SecretsService, "createSecret");
    renderSecretsSettings();
    const form = await openAddForm();

    // Act
    await userEvent.type(within(form).getByTestId("name-input"), "API_TOKEN");
    await userEvent.type(within(form).getByTestId("value-input"), "s3cret");
    await userEvent.click(
      await within(form).findByTestId("proxy-delivery-checkbox"),
    );
    await userEvent.click(within(form).getByTestId("submit-button"));

    // Assert
    expect(
      within(form).getByText("SECRETS$PROXY_HOSTS_REQUIRED"),
    ).toBeInTheDocument();
    expect(createSecretSpy).not.toHaveBeenCalled();
  });

  it("should mark the secrets that are delivered through the secret proxy", async () => {
    // Arrange
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([PROXIED_SECRET, DIRECT_SECRET]),
    );

    // Act
    renderSecretsSettings();

    // Assert
    const [proxiedRow, directRow] = await screen.findAllByTestId("secret-item");
    expect(
      within(proxiedRow).getByTestId("secret-proxy-badge"),
    ).toBeInTheDocument();
    expect(
      within(directRow).queryByTestId("secret-proxy-badge"),
    ).not.toBeInTheDocument();
  });

  it("should keep a proxy-delivered secret on proxy delivery when it is edited", async () => {
    // Arrange
    enableSecretProxy();
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([PROXIED_SECRET]),
    );
    const updateSecretSpy = vi
      .spyOn(SecretsService, "updateSecret")
      .mockResolvedValue(true);
    renderSecretsSettings();
    const [row] = await screen.findAllByTestId("secret-item");
    await userEvent.click(within(row).getByTestId("edit-secret-button"));
    const form = await screen.findByTestId("edit-secret-form");
    const checkbox = await within(form).findByTestId("proxy-delivery-checkbox");
    expect(checkbox).toBeChecked();
    expect(within(form).getByTestId("proxy-hosts-input")).toHaveValue(
      "api.example.com",
    );

    // Act: the server refuses proxy -> direct, so the form does not offer it.
    await userEvent.click(checkbox);
    await userEvent.click(within(form).getByTestId("submit-button"));

    // Assert
    expect(checkbox).toBeDisabled();
    expect(checkbox).toBeChecked();
    expect(updateSecretSpy).toHaveBeenCalledWith(
      "Proxied_Secret",
      "Proxied_Secret",
      "internal API",
      { delivery: "proxy", proxy_hosts: ["api.example.com"] },
    );
  });

  it("should change the delivery of an organization secret through its own endpoint", async () => {
    // Arrange
    enableSecretProxy("saas");
    orgStore.useSelectedOrganizationStore.setState({ organizationId: "org-1" });
    vi.spyOn(organizationService, "getMe").mockResolvedValue({
      org_id: "org-1",
      user_id: "user-1",
      email: "admin@example.com",
      role: "admin",
      llm_api_key: "",
      max_iterations: 100,
      llm_model: "gpt-4",
      llm_base_url: "",
      status: "active",
      permissions: MOCK_ROLE_PERMISSIONS.admin,
    });
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    vi.spyOn(organizationService, "getOrgSecrets").mockResolvedValue(
      createMockSecretsPage([
        { name: "Org_Secret", description: "shared", scope: "organization" },
      ]),
    );
    vi.spyOn(organizationService, "updateOrgSecret").mockResolvedValue(true);
    const updateOrgSecretDeliverySpy = vi
      .spyOn(organizationService, "updateOrgSecretDelivery")
      .mockResolvedValue();
    renderSecretsSettings();
    const orgSection = await screen.findByTestId("org-secrets-section");
    await userEvent.click(
      await within(orgSection).findByTestId("edit-secret-button"),
    );
    const form = await screen.findByTestId("edit-secret-form");

    // Act
    await userEvent.click(
      await within(form).findByTestId("proxy-delivery-checkbox"),
    );
    await userEvent.type(
      within(form).getByTestId("proxy-hosts-input"),
      "api.example.com",
    );
    await userEvent.click(within(form).getByTestId("submit-button"));

    // Assert
    await waitFor(() =>
      expect(updateOrgSecretDeliverySpy).toHaveBeenCalledWith(
        "org-1",
        "Org_Secret",
        { delivery: "proxy", proxy_hosts: ["api.example.com"] },
      ),
    );
  });

  it("should save a new approved host together with the value entered for it", async () => {
    // Arrange
    enableSecretProxy();
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([PROXIED_SECRET]),
    );
    const updateSecretSpy = vi
      .spyOn(SecretsService, "updateSecret")
      .mockResolvedValue(true);
    const createSecretSpy = vi
      .spyOn(SecretsService, "createSecret")
      .mockResolvedValue(true);
    renderSecretsSettings();
    const [row] = await screen.findAllByTestId("secret-item");
    await userEvent.click(within(row).getByTestId("edit-secret-button"));
    const form = await screen.findByTestId("edit-secret-form");

    // Act
    await userEvent.type(
      await within(form).findByTestId("proxy-hosts-input"),
      ", files.example.com",
    );
    await userEvent.type(
      within(form).getByTestId("value-input"),
      "re-entered-value",
    );
    await userEvent.click(within(form).getByTestId("submit-button"));

    // Assert: the server takes a new host only in the write that has the value.
    await waitFor(() =>
      expect(createSecretSpy).toHaveBeenCalledWith(
        "Proxied_Secret",
        "re-entered-value",
        "internal API",
        {
          delivery: "proxy",
          proxy_hosts: ["api.example.com", "files.example.com"],
        },
      ),
    );
    expect(updateSecretSpy).toHaveBeenCalledWith(
      "Proxied_Secret",
      "Proxied_Secret",
      "internal API",
    );
  });

  it("should save a new approved host of an organization secret together with its value", async () => {
    // Arrange
    enableSecretProxy("saas");
    vi.spyOn(organizationService, "getMe").mockResolvedValue({
      org_id: "org-1",
      user_id: "user-1",
      email: "admin@example.com",
      role: "admin",
      llm_api_key: "",
      max_iterations: 100,
      llm_model: "gpt-4",
      llm_base_url: "",
      status: "active",
      permissions: MOCK_ROLE_PERMISSIONS.admin,
    });
    vi.spyOn(SecretsService, "searchSecrets").mockResolvedValue(
      createMockSecretsPage([]),
    );
    vi.spyOn(organizationService, "getOrgSecrets").mockResolvedValue(
      createMockSecretsPage([
        {
          name: "Org_Secret",
          description: "shared",
          scope: "organization",
          delivery: "proxy",
          proxy_hosts: ["api.example.com"],
        },
      ]),
    );
    vi.spyOn(organizationService, "updateOrgSecret").mockResolvedValue(true);
    const updateOrgSecretDeliverySpy = vi
      .spyOn(organizationService, "updateOrgSecretDelivery")
      .mockResolvedValue();
    const replaceOrgSecretValueSpy = vi
      .spyOn(organizationService, "replaceOrgSecretValue")
      .mockResolvedValue();
    renderSecretsSettings();
    const orgSection = await screen.findByTestId("org-secrets-section");
    await userEvent.click(
      await within(orgSection).findByTestId("edit-secret-button"),
    );
    const form = await screen.findByTestId("edit-secret-form");

    // Act
    await userEvent.type(
      await within(form).findByTestId("proxy-hosts-input"),
      ", files.example.com",
    );
    await userEvent.type(
      within(form).getByTestId("value-input"),
      "re-entered-value",
    );
    await userEvent.click(within(form).getByTestId("submit-button"));

    // Assert: the delivery endpoint takes no value, so it is not asked to add
    // the host.
    await waitFor(() =>
      expect(replaceOrgSecretValueSpy).toHaveBeenCalledWith(
        "org-1",
        "Org_Secret",
        "re-entered-value",
        ["api.example.com", "files.example.com"],
      ),
    );
    expect(updateOrgSecretDeliverySpy).not.toHaveBeenCalled();
  });
});
