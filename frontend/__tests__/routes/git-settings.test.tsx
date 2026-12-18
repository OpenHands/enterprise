import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createRoutesStub } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import i18next from "i18next";
import { I18nextProvider } from "react-i18next";
import GitSettingsScreen, { clientLoader } from "#/routes/git-settings";
import SettingsService from "#/api/settings-service/settings-service.api";
import OptionService from "#/api/option-service/option-service.api";
import { openHands } from "#/api/open-hands-axios";
import { MOCK_DEFAULT_USER_SETTINGS } from "#/mocks/handlers";
import { WebClientConfig } from "#/api/option-service/option.types";
import * as ToastHandlers from "#/utils/custom-toast-handlers";
import { SecretsService } from "#/api/secrets-service";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";
import type { OAuthV2GitProviderCheckStatus } from "#/api/oauth-v2-service/oauth-v2-service.api";

const VALID_OSS_CONFIG: WebClientConfig = {
  app_mode: "oss",
  posthog_client_key: "456",
  feature_flags: {
    enable_billing: false,
    hide_llm_settings: false,
    enable_jira: false,
    enable_jira_dc: false,
    enable_linear: false,
    hide_users_page: false,
    hide_billing_page: false,
    hide_integrations_page: false,
  },
  providers_configured: [],
  maintenance_start_time: null,
  auth_url: null,
  recaptcha_site_key: null,
  faulty_models: [],
  error_message: null,
  updated_at: "2024-01-14T10:00:00Z",
  github_app_slug: null,
  gitlab_enabled: false,
  slack_enabled: false,
};

const VALID_SAAS_CONFIG: WebClientConfig = {
  app_mode: "saas",
  posthog_client_key: "456",
  feature_flags: {
    enable_billing: false,
    hide_llm_settings: false,
    enable_jira: false,
    enable_jira_dc: false,
    enable_linear: false,
    hide_users_page: false,
    hide_billing_page: false,
    hide_integrations_page: false,
  },
  providers_configured: [],
  maintenance_start_time: null,
  auth_url: null,
  recaptcha_site_key: null,
  faulty_models: [],
  error_message: null,
  updated_at: "2024-01-14T10:00:00Z",
  github_app_slug: null,
  gitlab_enabled: false,
  slack_enabled: false,
};

const queryClient = new QueryClient();

const GitSettingsRouterStub = createRoutesStub([
  {
    Component: GitSettingsScreen,
    path: "/settings/integrations",
  },
]);

const renderGitSettingsScreen = () => {
  i18next.init({
    lng: "en",
    resources: {
      en: {
        translation: {
          GITHUB$TOKEN_HELP_TEXT: "Help text",
          GITHUB$TOKEN_LABEL: "GitHub Token",
          GITHUB$HOST_LABEL: "GitHub Host",
          GITLAB$TOKEN_LABEL: "GitLab Token",
          GITLAB$HOST_LABEL: "GitLab Host",
          BITBUCKET$TOKEN_LABEL: "Bitbucket Token",
          BITBUCKET$HOST_LABEL: "Bitbucket Host",
          SETTINGS$GITLAB: "GitLab",
          COMMON$STATUS: "Status",
          STATUS$CONNECTED: "Connected",
          SETTINGS$GITLAB_NOT_CONNECTED: "Not Connected",
          SETTINGS$CONNECT: "Connect",
          SETTINGS$INSTALL: "Install",
          GITLAB$CONNECT_TO_GITLAB: "Log in with GitLab",
          PROJECT_MANAGEMENT$CONFIGURE_BUTTON_LABEL: "Configure",
          SETTINGS$GITLAB_REINSTALL_WEBHOOK: "Reinstall Webhook",
          SETTINGS$GITLAB_INSTALLING_WEBHOOK:
            "Installing GitLab webhook, please wait a few minutes.",
          SETTINGS$SAVING: "Saving...",
          ERROR$GENERIC: "An error occurred",
          SETTINGS$INTEGRATIONS_EMPTY_ADD_GIT_PROVIDER:
            "To offer a Git provider here, add it under <a>Auth Providers</a> with Login IDP turned off.",
        },
      },
    },
  });

  const { rerender, ...rest } = render(
    <GitSettingsRouterStub initialEntries={["/settings/integrations"]} />,
    {
      wrapper: ({ children }) => (
        <I18nextProvider i18n={i18next}>
          <QueryClientProvider client={queryClient}>
            {children}
          </QueryClientProvider>
        </I18nextProvider>
      ),
    },
  );

  const rerenderGitSettingsScreen = () =>
    rerender(
      <I18nextProvider i18n={i18next}>
        <QueryClientProvider client={queryClient}>
          <GitSettingsRouterStub initialEntries={["/settings/integrations"]} />
        </QueryClientProvider>
      </I18nextProvider>,
    );

  return {
    ...rest,
    rerender: rerenderGitSettingsScreen,
  };
};

beforeEach(() => {
  // The query client is shared across tests; reset it to avoid state leaks.
  queryClient.invalidateQueries();
  useSelectedOrganizationStore.setState({ organizationId: null });
});

const mockOssSettings = () => {
  vi.spyOn(OptionService, "getConfig").mockResolvedValue(VALID_OSS_CONFIG);
  vi.spyOn(SettingsService, "getSettings").mockResolvedValue({
    ...MOCK_DEFAULT_USER_SETTINGS,
    provider_tokens_set: {},
  });
};

describe("Content", () => {
  it("should render", async () => {
    renderGitSettingsScreen();
    await screen.findByTestId("git-settings-screen");
  });

  it("should render the inputs if OSS mode", async () => {
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    getConfigSpy.mockResolvedValue(VALID_OSS_CONFIG);

    const { rerender } = renderGitSettingsScreen();

    await screen.findByTestId("github-token-input");
    await screen.findByTestId("github-token-help-anchor");

    await screen.findByTestId("gitlab-token-input");
    await screen.findByTestId("gitlab-token-help-anchor");

    await screen.findByTestId("bitbucket-token-input");
    await screen.findByTestId("bitbucket-token-help-anchor");

    await screen.findByTestId("azure-devops-token-input");
    await screen.findByTestId("azure-devops-token-help-anchor");

    getConfigSpy.mockResolvedValue(VALID_SAAS_CONFIG);
    queryClient.invalidateQueries();
    rerender();

    await waitFor(() => {
      expect(
        screen.queryByTestId("github-token-input"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("github-token-help-anchor"),
      ).not.toBeInTheDocument();

      expect(
        screen.queryByTestId("gitlab-token-input"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("gitlab-token-help-anchor"),
      ).not.toBeInTheDocument();

      expect(
        screen.queryByTestId("bitbucket-token-input"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("bitbucket-token-help-anchor"),
      ).not.toBeInTheDocument();

      expect(
        screen.queryByTestId("azure-devops-token-input"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("azure-devops-token-help-anchor"),
      ).not.toBeInTheDocument();
    });
  });

  it("should set '<hidden>' placeholder and indicator if the GitHub token is set", async () => {
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const getSettingsSpy = vi.spyOn(SettingsService, "getSettings");

    getConfigSpy.mockResolvedValue(VALID_OSS_CONFIG);
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
    });

    const { rerender } = renderGitSettingsScreen();

    await waitFor(() => {
      const githubInput = screen.getByTestId("github-token-input");
      expect(githubInput).toHaveProperty("placeholder", "");
      expect(
        screen.queryByTestId("gh-set-token-indicator"),
      ).not.toBeInTheDocument();

      const gitlabInput = screen.getByTestId("gitlab-token-input");
      expect(gitlabInput).toHaveProperty("placeholder", "");
      expect(
        screen.queryByTestId("gl-set-token-indicator"),
      ).not.toBeInTheDocument();
    });

    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {
        github: null,
        gitlab: null,
      },
    });
    queryClient.invalidateQueries();

    rerender();

    await waitFor(() => {
      const githubInput = screen.getByTestId("github-token-input");
      expect(githubInput).toHaveProperty("placeholder", "<hidden>");
      expect(
        screen.queryByTestId("gh-set-token-indicator"),
      ).toBeInTheDocument();

      const gitlabInput = screen.getByTestId("gitlab-token-input");
      expect(gitlabInput).toHaveProperty("placeholder", "<hidden>");
      expect(
        screen.queryByTestId("gl-set-token-indicator"),
      ).toBeInTheDocument();
    });

    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {
        gitlab: null,
      },
    });
    queryClient.invalidateQueries();

    rerender();

    await waitFor(() => {
      const githubInput = screen.getByTestId("github-token-input");
      expect(githubInput).toHaveProperty("placeholder", "");
      expect(
        screen.queryByTestId("gh-set-token-indicator"),
      ).not.toBeInTheDocument();

      const gitlabInput = screen.getByTestId("gitlab-token-input");
      expect(gitlabInput).toHaveProperty("placeholder", "<hidden>");
      expect(
        screen.queryByTestId("gl-set-token-indicator"),
      ).toBeInTheDocument();
    });
  });

  it("should render the 'Configure GitHub Repositories' button if SaaS mode and github_app_slug exists", async () => {
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const getSettingsSpy = vi.spyOn(SettingsService, "getSettings");

    getConfigSpy.mockResolvedValue(VALID_OSS_CONFIG);
    // GitHub must be connected: the Configure button is only offered then
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: { github: null },
    });

    const { rerender } = renderGitSettingsScreen();

    let button = screen.queryByTestId("configure-github-repositories-button");
    expect(button).not.toBeInTheDocument();

    expect(screen.getByTestId("submit-button")).toBeInTheDocument();
    expect(screen.getByTestId("disconnect-tokens-button")).toBeInTheDocument();

    getConfigSpy.mockResolvedValue(VALID_SAAS_CONFIG);
    queryClient.invalidateQueries();
    rerender();

    await waitFor(() => {
      button = screen.queryByTestId("configure-github-repositories-button");
      expect(button).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("gitlab-status-text"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("install-slack-app-button"),
      ).not.toBeInTheDocument();
      expect(screen.queryByTestId("submit-button")).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("disconnect-tokens-button"),
      ).not.toBeInTheDocument();
    });

    getConfigSpy.mockResolvedValue({
      ...VALID_SAAS_CONFIG,
      providers_configured: ["github", "gitlab"],
      github_app_slug: "test-slug",
      gitlab_enabled: true,
      slack_enabled: true,
    });
    queryClient.invalidateQueries();
    rerender();

    await waitFor(() => {
      button = screen.getByTestId("configure-github-repositories-button");
      expect(button).toBeInTheDocument();
      expect(button).toHaveClass("bg-base-secondary");
      expect(button.querySelector("svg")).toBeInTheDocument();
      expect(screen.getByTestId("github-status-text")).toHaveTextContent(
        /Connected|STATUS\$CONNECTED/,
      );
      expect(
        screen.getByTestId("disconnect-github-button"),
      ).toBeInTheDocument();
      expect(screen.getByTestId("gitlab-status-text")).toHaveTextContent(
        /Not Connected|SETTINGS\$GITLAB_NOT_CONNECTED/,
      );
      expect(screen.getByTestId("connect-gitlab-button")).toBeInTheDocument();
      expect(
        screen.getByTestId("install-slack-app-button"),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("submit-button")).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("disconnect-tokens-button"),
      ).not.toBeInTheDocument();
    });
  });

  it("should use secondary style, gear icon, and Connected chip when GitHub is installed", async () => {
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const getSettingsSpy = vi.spyOn(SettingsService, "getSettings");

    // SaaS settings queries require a selected org.
    useSelectedOrganizationStore.setState({ organizationId: "org-1" });

    getConfigSpy.mockResolvedValue({
      ...VALID_SAAS_CONFIG,
      providers_configured: ["github"],
      github_app_slug: "test-slug",
    });
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: { github: "github.com" },
    });

    renderGitSettingsScreen();

    await waitFor(() => {
      const button = screen.getByTestId("configure-github-repositories-button");
      expect(button).toHaveClass("bg-base-secondary");
      expect(button).toHaveClass("border");
      expect(button.querySelector("svg")).toBeInTheDocument();
      expect(screen.getByTestId("github-status-text")).toHaveTextContent(
        /Connected|STATUS\$CONNECTED/,
      );
    });
  });
});

describe("Form submission", () => {
  const typeTokenAndSave = async (inputTestId: string, token: string) => {
    const input = await screen.findByTestId(inputTestId);
    const submit = await screen.findByTestId("submit-button");

    // fireEvent.change reliably dirty-tracks the neo SettingsInput onChange.
    fireEvent.change(input, { target: { value: token } });
    await waitFor(() => expect(submit).toBeEnabled());
    await userEvent.click(submit);
  };

  it("should save the GitHub token", async () => {
    const saveProvidersSpy = vi.spyOn(SecretsService, "addGitProvider");
    saveProvidersSpy.mockImplementation(() => Promise.resolve(true));
    mockOssSettings();

    renderGitSettingsScreen();
    await typeTokenAndSave("github-token-input", "test-token");

    await waitFor(() => {
      expect(saveProvidersSpy).toHaveBeenCalledWith({
        github: { token: "test-token", host: "" },
        gitlab: { token: "", host: "" },
        bitbucket: { token: "", host: "" },
        bitbucket_data_center: { token: "", host: "" },
        azure_devops: { token: "", host: "" },
        forgejo: { token: "", host: "" },
      });
    });
  });

  it("should save GitLab tokens", async () => {
    const saveProvidersSpy = vi.spyOn(SecretsService, "addGitProvider");
    saveProvidersSpy.mockImplementation(() => Promise.resolve(true));
    mockOssSettings();

    renderGitSettingsScreen();
    await typeTokenAndSave("gitlab-token-input", "test-token");

    await waitFor(() => {
      expect(saveProvidersSpy).toHaveBeenCalledWith({
        github: { token: "", host: "" },
        gitlab: { token: "test-token", host: "" },
        bitbucket: { token: "", host: "" },
        bitbucket_data_center: { token: "", host: "" },
        azure_devops: { token: "", host: "" },
        forgejo: { token: "", host: "" },
      });
    });
  });

  it("should save the Bitbucket token", async () => {
    const saveProvidersSpy = vi.spyOn(SecretsService, "addGitProvider");
    saveProvidersSpy.mockImplementation(() => Promise.resolve(true));
    mockOssSettings();

    renderGitSettingsScreen();
    await typeTokenAndSave("bitbucket-token-input", "test-token");

    await waitFor(() => {
      expect(saveProvidersSpy).toHaveBeenCalledWith({
        github: { token: "", host: "" },
        gitlab: { token: "", host: "" },
        bitbucket: { token: "test-token", host: "" },
        bitbucket_data_center: { token: "", host: "" },
        azure_devops: { token: "", host: "" },
        forgejo: { token: "", host: "" },
      });
    });
  });

  it("should save the Azure DevOps token", async () => {
    const saveProvidersSpy = vi.spyOn(SecretsService, "addGitProvider");
    saveProvidersSpy.mockImplementation(() => Promise.resolve(true));
    mockOssSettings();

    renderGitSettingsScreen();
    await typeTokenAndSave("azure-devops-token-input", "test-token");

    await waitFor(() => {
      expect(saveProvidersSpy).toHaveBeenCalledWith({
        github: { token: "", host: "" },
        gitlab: { token: "", host: "" },
        bitbucket: { token: "", host: "" },
        bitbucket_data_center: { token: "", host: "" },
        azure_devops: { token: "test-token", host: "" },
        forgejo: { token: "", host: "" },
      });
    });
  });

  it("should disable the button if there is no input", async () => {
    mockOssSettings();

    renderGitSettingsScreen();

    const submit = await screen.findByTestId("submit-button");
    expect(submit).toBeDisabled();

    const githubInput = await screen.findByTestId("github-token-input");
    fireEvent.change(githubInput, { target: { value: "test-token" } });

    expect(submit).not.toBeDisabled();

    fireEvent.change(githubInput, { target: { value: "" } });
    expect(submit).toBeDisabled();

    const gitlabInput = await screen.findByTestId("gitlab-token-input");
    fireEvent.change(gitlabInput, { target: { value: "test-token" } });

    expect(submit).not.toBeDisabled();

    fireEvent.change(gitlabInput, { target: { value: "" } });
    expect(submit).toBeDisabled();
  });

  it("should enable a disconnect tokens button if there is at least one token set", async () => {
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const getSettingsSpy = vi.spyOn(SettingsService, "getSettings");

    getConfigSpy.mockResolvedValue(VALID_OSS_CONFIG);
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {
        github: null,
        gitlab: null,
      },
    });

    renderGitSettingsScreen();
    await screen.findByTestId("git-settings-screen");

    let disconnectButton = await screen.findByTestId(
      "disconnect-tokens-button",
    );
    await waitFor(() => expect(disconnectButton).not.toBeDisabled());

    // Mock settings with no tokens set
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {},
    });
    queryClient.invalidateQueries();

    disconnectButton = await screen.findByTestId("disconnect-tokens-button");
    await waitFor(() => expect(disconnectButton).toBeDisabled());
  });

  it("should delete git providers when pressing the disconnect tokens button", async () => {
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const deleteGitProvidersSpy = vi.spyOn(
      SecretsService,
      "deleteGitProviders",
    );
    const getSettingsSpy = vi.spyOn(SettingsService, "getSettings");

    deleteGitProvidersSpy.mockResolvedValue(true);
    getConfigSpy.mockResolvedValue(VALID_OSS_CONFIG);
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {
        github: null,
        gitlab: null,
      },
    });

    renderGitSettingsScreen();

    const disconnectButton = await screen.findByTestId(
      "disconnect-tokens-button",
    );
    await waitFor(() => expect(disconnectButton).not.toBeDisabled());
    await userEvent.click(disconnectButton);

    expect(deleteGitProvidersSpy).toHaveBeenCalled();
  });

  // flaky test
  it.skip("should disable the button when submitting changes", async () => {
    const saveSettingsSpy = vi.spyOn(SecretsService, "addGitProvider");
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    getConfigSpy.mockResolvedValue(VALID_OSS_CONFIG);

    renderGitSettingsScreen();

    const submit = await screen.findByTestId("submit-button");
    expect(submit).toBeDisabled();

    const githubInput = await screen.findByTestId("github-token-input");
    await userEvent.type(githubInput, "test-token");
    expect(submit).not.toBeDisabled();

    await userEvent.click(submit);
    expect(saveSettingsSpy).toHaveBeenCalled();

    expect(submit).toHaveTextContent("Saving...");
    expect(submit).toBeDisabled();

    await waitFor(() => expect(submit).toHaveTextContent("Save"));
  });

  it("should disable the button after submitting changes", async () => {
    const saveProvidersSpy = vi.spyOn(SecretsService, "addGitProvider");
    saveProvidersSpy.mockImplementation(() => Promise.resolve(true));
    mockOssSettings();

    renderGitSettingsScreen();
    await screen.findByTestId("git-settings-screen");

    const submit = await screen.findByTestId("submit-button");
    expect(submit).toBeDisabled();

    const githubInput = await screen.findByTestId("github-token-input");
    fireEvent.change(githubInput, { target: { value: "test-token" } });
    expect(submit).not.toBeDisabled();

    await userEvent.click(submit);
    expect(saveProvidersSpy).toHaveBeenCalled();
    expect(submit).toBeDisabled();

    const gitlabInput = await screen.findByTestId("gitlab-token-input");
    fireEvent.change(gitlabInput, { target: { value: "test-token" } });
    expect(gitlabInput).toHaveValue("test-token");
    expect(submit).not.toBeDisabled();

    await userEvent.click(submit);
    expect(saveProvidersSpy).toHaveBeenCalled();

    await waitFor(() => expect(submit).toBeDisabled());
  });
});

describe("Status toasts", () => {
  it("should call displaySuccessToast when the settings are saved", async () => {
    const saveProvidersSpy = vi.spyOn(SecretsService, "addGitProvider");
    saveProvidersSpy.mockImplementation(() => Promise.resolve(true));
    mockOssSettings();

    const displaySuccessToastSpy = vi.spyOn(
      ToastHandlers,
      "displaySuccessToast",
    );

    renderGitSettingsScreen();

    const githubInput = await screen.findByTestId("github-token-input");
    fireEvent.change(githubInput, { target: { value: "test-token" } });

    const submit = await screen.findByTestId("submit-button");
    await waitFor(() => expect(submit).toBeEnabled());
    await userEvent.click(submit);

    expect(saveProvidersSpy).toHaveBeenCalled();
    await waitFor(() => expect(displaySuccessToastSpy).toHaveBeenCalled());
  });

  it("should call displayErrorToast when the settings fail to save", async () => {
    const saveProvidersSpy = vi.spyOn(SecretsService, "addGitProvider");
    mockOssSettings();

    const displayErrorToastSpy = vi.spyOn(ToastHandlers, "displayErrorToast");

    saveProvidersSpy.mockRejectedValue(new Error("Failed to save settings"));

    renderGitSettingsScreen();

    const gitlabInput = await screen.findByTestId("gitlab-token-input");
    fireEvent.change(gitlabInput, { target: { value: "test-token" } });

    const submit = await screen.findByTestId("submit-button");
    await waitFor(() => expect(submit).toBeEnabled());
    await userEvent.click(submit);

    expect(saveProvidersSpy).toHaveBeenCalled();
    expect(displayErrorToastSpy).toHaveBeenCalled();
  });
});

describe("GitLab Webhook Manager Integration", () => {
  it("should not render GitLab webhook manager in OSS mode", async () => {
    // Arrange
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    getConfigSpy.mockResolvedValue(VALID_OSS_CONFIG);

    // Act
    renderGitSettingsScreen();
    await screen.findByTestId("git-settings-screen");

    // Assert
    await waitFor(() => {
      expect(
        screen.queryByText("GITLAB$WEBHOOK_MANAGER_TITLE"),
      ).not.toBeInTheDocument();
    });
  });

  it("should render configured GitLab and Slack sections in SaaS mode without APP_SLUG", async () => {
    // Arrange
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const getSettingsSpy = vi.spyOn(SettingsService, "getSettings");

    getConfigSpy.mockResolvedValue({
      ...VALID_SAAS_CONFIG,
      providers_configured: ["gitlab"],
      gitlab_enabled: true,
      slack_enabled: true,
    });
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {},
    });

    // Act
    renderGitSettingsScreen();
    await screen.findByTestId("git-settings-screen");

    // Assert
    await waitFor(() => {
      expect(
        screen.queryByTestId("configure-github-repositories-button"),
      ).not.toBeInTheDocument();
      expect(screen.getByTestId("gitlab-status-text")).toBeInTheDocument();
      expect(
        screen.getByTestId("install-slack-app-button"),
      ).toBeInTheDocument();
      expect(
        screen.queryByText("GITLAB$WEBHOOK_MANAGER_TITLE"),
      ).not.toBeInTheDocument();
    });
  });

  it("should not render GitLab or Slack sections when the backend does not enable them", async () => {
    // Arrange
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const getSettingsSpy = vi.spyOn(SettingsService, "getSettings");

    getConfigSpy.mockResolvedValue(VALID_SAAS_CONFIG);
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {},
    });

    // Act
    renderGitSettingsScreen();
    await screen.findByTestId("git-settings-screen");

    // Assert
    await waitFor(() => {
      expect(
        screen.queryByTestId("gitlab-status-text"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("install-slack-app-button"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText("GITLAB$WEBHOOK_MANAGER_TITLE"),
      ).not.toBeInTheDocument();
    });
  });

  it("should not render GitLab webhook manager when the token is not set", async () => {
    // Arrange
    const getConfigSpy = vi.spyOn(OptionService, "getConfig");
    const getSettingsSpy = vi.spyOn(SettingsService, "getSettings");

    getConfigSpy.mockResolvedValue({
      ...VALID_SAAS_CONFIG,
      providers_configured: ["gitlab"],
      gitlab_enabled: true,
    });
    getSettingsSpy.mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {},
    });

    // Act
    renderGitSettingsScreen();
    await screen.findByTestId("git-settings-screen");

    // Assert
    await waitFor(() => {
      expect(screen.getByTestId("gitlab-status-text")).toBeInTheDocument();
      expect(
        screen.queryByText("GITLAB$WEBHOOK_MANAGER_TITLE"),
      ).not.toBeInTheDocument();
    });
  });
});

describe("clientLoader permission checks", () => {
  it("should export a clientLoader for route protection", () => {
    expect(clientLoader).toBeDefined();
    expect(typeof clientLoader).toBe("function");
  });
});

describe("Git provider connections in SaaS mode", () => {
  it("should offer to connect each configured provider that is not connected", async () => {
    // Arrange
    vi.spyOn(OptionService, "getConfig").mockResolvedValue({
      ...VALID_SAAS_CONFIG,
      providers_configured: ["github", "gitlab", "bitbucket"],
      github_app_slug: "test-slug",
      gitlab_enabled: true,
    });
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {},
    });

    // Act
    renderGitSettingsScreen();

    // Assert
    await waitFor(() => {
      expect(screen.getByTestId("connect-github-button")).toBeInTheDocument();
      expect(screen.getByTestId("connect-gitlab-button")).toBeInTheDocument();
      expect(
        screen.getByTestId("connect-bitbucket-button"),
      ).toBeInTheDocument();
    });
    expect(
      screen.queryByTestId("configure-github-repositories-button"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("disconnect-github-button"),
    ).not.toBeInTheDocument();
  });

  it("should offer to connect Bitbucket Data Center when it is not connected", async () => {
    // Arrange
    vi.spyOn(OptionService, "getConfig").mockResolvedValue({
      ...VALID_SAAS_CONFIG,
      providers_configured: ["github", "bitbucket_data_center"],
    });
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: { github: null },
    });

    // Act
    renderGitSettingsScreen();

    // Assert
    expect(
      await screen.findByTestId("connect-bitbucket_data_center-button"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("disconnect-bitbucket_data_center-button"),
    ).not.toBeInTheDocument();
  });

  it("should offer to disconnect Bitbucket Data Center when it is connected", async () => {
    // Arrange
    useSelectedOrganizationStore.setState({ organizationId: "org-1" });
    vi.spyOn(OptionService, "getConfig").mockResolvedValue({
      ...VALID_SAAS_CONFIG,
      providers_configured: ["github", "bitbucket_data_center"],
    });
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {
        github: "github.com",
        bitbucket_data_center: "bitbucket.example.com",
      },
    });

    // Act
    renderGitSettingsScreen();

    // Assert
    expect(
      await screen.findByTestId("disconnect-bitbucket_data_center-button"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("connect-bitbucket_data_center-button"),
    ).not.toBeInTheDocument();
  });

  it("should show an error toast when returning from a failed provider link", async () => {
    // Arrange
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(VALID_SAAS_CONFIG);
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue(
      MOCK_DEFAULT_USER_SETTINGS,
    );
    const displayErrorToastSpy = vi.spyOn(ToastHandlers, "displayErrorToast");
    displayErrorToastSpy.mockClear();
    window.history.replaceState(
      null,
      "",
      "/settings/integrations?link_status=error",
    );

    // Act
    renderGitSettingsScreen();
    await screen.findByTestId("git-settings-screen");

    // Assert
    await waitFor(() =>
      expect(displayErrorToastSpy).toHaveBeenCalledWith(
        "GIT_PROVIDER$LINK_FAILED",
      ),
    );
    expect(window.location.search).toBe("");

    window.history.replaceState(null, "", "/");
  });
});

describe("Slack connection status", () => {
  const mockSlackStatusRequest = (result: { data: unknown } | Error) =>
    vi.spyOn(openHands, "get").mockImplementation(async (url: string) => {
      if (url !== "/slack/status") {
        return { data: null };
      }
      if (result instanceof Error) {
        throw result;
      }
      return result;
    });

  const waitForSlackStatusToSettle = async (
    getSpy: ReturnType<typeof mockSlackStatusRequest>,
  ) => {
    await waitFor(() => expect(getSpy).toHaveBeenCalledWith("/slack/status"));
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
  };

  beforeEach(() => {
    // The query client is shared: drop any status a previous test loaded, and
    // fail on the first error instead of retrying.
    queryClient.clear();
    queryClient.setDefaultOptions({ queries: { retry: false } });
    vi.spyOn(OptionService, "getConfig").mockResolvedValue({
      ...VALID_SAAS_CONFIG,
      slack_enabled: true,
    });
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {},
    });
  });

  afterEach(() => {
    queryClient.setDefaultOptions({});
    vi.restoreAllMocks();
  });

  it("should show Slack as connected when the user has linked their Slack account", async () => {
    // Arrange
    mockSlackStatusRequest({ data: { connected: true } });

    // Act
    renderGitSettingsScreen();

    // Assert
    expect(await screen.findByTestId("slack-status-text")).toHaveTextContent(
      "STATUS$CONNECTED",
    );
  });

  it("should show Slack as not connected when the user has not linked their Slack account", async () => {
    // Arrange
    mockSlackStatusRequest({ data: { connected: false } });

    // Act
    renderGitSettingsScreen();

    // Assert
    expect(await screen.findByTestId("slack-status-text")).toHaveTextContent(
      "STATUS$NOT_CONNECTED",
    );
  });

  it("should not show a Slack status when the status cannot be loaded", async () => {
    // Arrange
    const getSpy = mockSlackStatusRequest(new Error("Network Error"));

    // Act
    renderGitSettingsScreen();
    await waitForSlackStatusToSettle(getSpy);

    // Assert
    expect(screen.queryByTestId("slack-status-text")).not.toBeInTheDocument();
  });

  it("should not show a Slack status when the server does not return one", async () => {
    // Arrange
    const getSpy = mockSlackStatusRequest({
      data: "<!doctype html><html><body></body></html>",
    });

    // Act
    renderGitSettingsScreen();
    await waitForSlackStatusToSettle(getSpy);

    // Assert
    expect(screen.queryByTestId("slack-status-text")).not.toBeInTheDocument();
  });
});

describe("OAuth v2 provider cards", () => {
  const V2_CONFIG: WebClientConfig = {
    ...VALID_SAAS_CONFIG,
    feature_flags: {
      ...VALID_SAAS_CONFIG.feature_flags,
      enable_oauth_v2_login: true,
      enable_super_admin: true,
    },
    // Env-driven config must be ignored when v2 is on.
    providers_configured: ["bitbucket"],
    gitlab_enabled: true,
  };

  beforeEach(() => {
    queryClient.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const mockV2 = (
    rows: {
      id: number;
      title: string;
      provider_type: string;
      connected: boolean;
      needs_reconnect?: boolean;
    }[],
    permissions: string[] = [],
  ) => {
    useSelectedOrganizationStore.setState({ organizationId: "org-1" });
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(V2_CONFIG);
    vi.spyOn(SettingsService, "getSettings").mockResolvedValue({
      ...MOCK_DEFAULT_USER_SETTINGS,
      provider_tokens_set: {},
    });
    return vi.spyOn(openHands, "get").mockImplementation(async (url) => {
      if (url === "/oauth/git-providers") {
        return {
          data: rows.map((row) => ({
            icon: null,
            color: "#000",
            needs_reconnect: false,
            ...row,
          })),
        };
      }
      if (url === "/api/organizations/org-1/me") {
        return { data: { permissions } };
      }
      return { data: {} };
    });
  };

  it("renders cards from auth_providers rather than env-configured providers", async () => {
    mockV2([
      { id: 1, title: "GitHub", provider_type: "github", connected: true },
      { id: 2, title: "GitLab", provider_type: "gitlab", connected: false },
    ]);

    renderGitSettingsScreen();

    expect(await screen.findByTestId("github-status-text")).toHaveTextContent(
      /Connected|STATUS\$CONNECTED/,
    );
    expect(screen.getByTestId("disconnect-github-button")).toBeInTheDocument();
    expect(screen.getByTestId("connect-gitlab-button")).toBeInTheDocument();
    expect(
      screen.queryByTestId("bitbucket-status-text"),
    ).not.toBeInTheDocument();
  });

  it("does not render an empty extra row under a card with no extra content", async () => {
    mockV2([
      { id: 1, title: "GitHub", provider_type: "github", connected: true },
    ]);

    renderGitSettingsScreen();

    const card = (await screen.findByTestId("github-status-text")).closest(
      "section",
    );
    expect(card?.children).toHaveLength(1);
  });

  it("shows no git provider cards when none are defined", async () => {
    mockV2([]);

    renderGitSettingsScreen();

    await screen.findByTestId("git-settings-screen");
    await waitFor(() => {
      expect(
        screen.queryByTestId("gitlab-status-text"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("bitbucket-status-text"),
      ).not.toBeInTheDocument();
    });
  });

  it("points a super admin to Auth Providers when no git provider is defined", async () => {
    // Arrange
    mockV2([], ["manage_super_admins"]);

    // Act
    renderGitSettingsScreen();

    // Assert
    const emptyState = await screen.findByTestId("integrations-empty-state");
    expect(emptyState).toHaveTextContent("SETTINGS$INTEGRATIONS_EMPTY");
    expect(
      await screen.findByRole("link", { name: "Auth Providers" }),
    ).toHaveAttribute("href", "/super-admin/auth-providers");
  });

  it("asks other users to contact an administrator when no git provider is defined", async () => {
    // Arrange
    mockV2([]);

    // Act
    renderGitSettingsScreen();

    // Assert
    await waitFor(() =>
      expect(screen.getByTestId("integrations-empty-state")).toHaveTextContent(
        "SETTINGS$INTEGRATIONS_EMPTY_ASK_ADMIN",
      ),
    );
    expect(
      screen.queryByRole("link", { name: "Auth Providers" }),
    ).not.toBeInTheDocument();
  });

  it("does not show the empty state when a git provider is defined", async () => {
    // Arrange
    mockV2([
      { id: 1, title: "GitHub", provider_type: "github", connected: false },
    ]);

    // Act
    renderGitSettingsScreen();

    // Assert
    await screen.findByTestId("github-status-text");
    expect(
      screen.queryByTestId("integrations-empty-state"),
    ).not.toBeInTheDocument();
  });

  it("waits for the git providers to load before showing the empty state", async () => {
    // Arrange
    let resolveProviders: (response: { data: unknown[] }) => void = () => {};
    const getSpy = mockV2([]);
    getSpy.mockImplementation(async (url) =>
      url === "/oauth/git-providers"
        ? new Promise((resolve) => {
            resolveProviders = resolve;
          })
        : { data: {} },
    );
    renderGitSettingsScreen();
    await waitFor(() =>
      expect(getSpy).toHaveBeenCalledWith("/oauth/git-providers"),
    );
    expect(
      screen.queryByTestId("integrations-empty-state"),
    ).not.toBeInTheDocument();

    // Act
    resolveProviders({ data: [] });

    // Assert
    expect(
      await screen.findByTestId("integrations-empty-state"),
    ).toBeInTheDocument();
  });

  const CHECK_URL = /^\/oauth\/git-providers\/(\d+)\/check$/;

  /** Answers each provider's checks in order (then repeats the last one);
   * any other POST is the link flow. */
  const mockChecks = (
    results: Record<number, OAuthV2GitProviderCheckStatus[]> = {},
  ) => {
    const calls: Record<number, number> = {};
    return vi.spyOn(openHands, "post").mockImplementation(async (url) => {
      const match = CHECK_URL.exec(url);
      if (!match) return { data: { start_url: "about:blank" } };
      const id = Number(match[1]);
      const sequence = results[id] ?? ["valid"];
      const status = sequence[Math.min(calls[id] ?? 0, sequence.length - 1)];
      calls[id] = (calls[id] ?? 0) + 1;
      return {
        data: { id, status, needs_reconnect: status === "invalid" },
      };
    });
  };

  it("tests each linked provider's connection when the page loads", async () => {
    // Arrange
    mockV2([
      { id: 1, title: "GitHub", provider_type: "github", connected: true },
      { id: 2, title: "GitLab", provider_type: "gitlab", connected: false },
    ]);
    const postSpy = mockChecks();

    // Act
    renderGitSettingsScreen();

    // Assert
    await waitFor(() =>
      expect(postSpy).toHaveBeenCalledWith("/oauth/git-providers/1/check"),
    );
    expect(postSpy.mock.calls.filter(([url]) => CHECK_URL.test(url))).toEqual([
      ["/oauth/git-providers/1/check"],
    ]);
    expect(screen.getByTestId("github-status-text")).toHaveTextContent(
      /Connected|STATUS\$CONNECTED/,
    );
    expect(
      screen.queryByTestId("reconnect-github-button"),
    ).not.toBeInTheDocument();
  });

  it("asks the user to reconnect when the provider rejects the token", async () => {
    // Arrange
    mockV2([
      { id: 1, title: "GitHub", provider_type: "github", connected: true },
    ]);
    const postSpy = mockChecks({ 1: ["invalid"] });
    renderGitSettingsScreen();

    // Act
    await userEvent.click(await screen.findByTestId("reconnect-github-button"));

    // Assert
    expect(screen.getByTestId("github-status-text")).toHaveTextContent(
      "STATUS$RECONNECT_REQUIRED",
    );
    expect(screen.getByTestId("disconnect-github-button")).toBeInTheDocument();
    await waitFor(() => expect(postSpy).toHaveBeenCalledWith("/oauth/1/link"));
  });

  it("shows a recorded rejection before the check finishes", async () => {
    // Arrange
    mockV2([
      {
        id: 1,
        title: "GitHub",
        provider_type: "github",
        connected: true,
        needs_reconnect: true,
      },
    ]);
    vi.spyOn(openHands, "post").mockReturnValue(new Promise(() => {}));

    // Act
    renderGitSettingsScreen();

    // Assert
    expect(
      await screen.findByTestId("reconnect-github-button"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("github-status-text")).toHaveTextContent(
      "STATUS$RECONNECT_REQUIRED",
    );
  });

  it("hides a provider's webhook settings while it needs reconnecting", async () => {
    // Arrange
    mockV2([
      { id: 2, title: "GitLab", provider_type: "gitlab", connected: true },
    ]);
    mockChecks({ 2: ["invalid"] });

    // Act
    renderGitSettingsScreen();

    // Assert
    const card = (await screen.findByTestId("reconnect-gitlab-button")).closest(
      "section",
    );
    expect(card?.children).toHaveLength(1);
  });

  it.each([
    ["valid", "displaySuccessToast", "GIT_PROVIDER$CONNECTION_VALID"],
    ["invalid", "displayErrorToast", "GIT_PROVIDER$CONNECTION_INVALID"],
    ["unavailable", "displayErrorToast", "GIT_PROVIDER$CONNECTION_UNAVAILABLE"],
  ] as const)(
    "re-tests the connection on Test connection and reports %s",
    async (status, toast, message) => {
      // Arrange
      mockV2([
        { id: 1, title: "GitHub", provider_type: "github", connected: true },
      ]);
      const postSpy = mockChecks({ 1: ["valid", status] });
      const checkCalls = () =>
        postSpy.mock.calls.filter(([url]) => CHECK_URL.test(url));
      const toastSpy = vi.spyOn(ToastHandlers, toast);
      renderGitSettingsScreen();
      await waitFor(() => expect(checkCalls()).toHaveLength(1));

      // Act
      await userEvent.click(
        await screen.findByTestId("test-github-connection-button"),
      );

      // Assert
      await waitFor(() => expect(toastSpy).toHaveBeenCalledWith(message));
      expect(checkCalls()).toHaveLength(2);
      expect(screen.queryByTestId("reconnect-github-button") !== null).toBe(
        status === "invalid",
      );
    },
  );

  it("starts the v2 link flow with the auth_providers id on Connect", async () => {
    mockV2([
      { id: 7, title: "GitLab", provider_type: "gitlab", connected: false },
    ]);
    const postSpy = vi
      .spyOn(openHands, "post")
      .mockResolvedValue({ data: { start_url: "about:blank" } });

    renderGitSettingsScreen();
    await userEvent.click(await screen.findByTestId("connect-gitlab-button"));

    await waitFor(() => expect(postSpy).toHaveBeenCalledWith("/oauth/7/link"));
  });
});
