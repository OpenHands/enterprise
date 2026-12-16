import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import { createRoutesStub } from "react-router";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  licenseService,
  type LicenseStatus,
} from "#/api/license-service/license-service.api";
import OptionService from "#/api/option-service/option-service.api";
import { QUERY_KEYS } from "#/hooks/query/query-keys";
import translations from "#/i18n/translation.json";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";
import SuperAdminInstallLicense from "#/routes/super-admin-install-license";
import {
  getSuperAdminNuxStep,
  setSuperAdminNuxStep,
} from "#/utils/org/super-admin-nux";

const LICENSE_KEY = `ohe_lic_AbCd1234${"x".repeat(24)}`;

// The step's text links Customer Center through <Trans>, which needs a real
// i18n instance.
beforeAll(async () => {
  await i18n.use(initReactI18next).init({
    lng: "en",
    resources: {
      en: {
        translation: {
          SA_NUX$LICENSE_BODY: translations.SA_NUX$LICENSE_BODY.en,
        },
      },
    },
    interpolation: { escapeValue: false },
  });
});

async function renderLicenseStep() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // The install layout's loader caches the config before this step renders.
  await queryClient.prefetchQuery({
    queryKey: QUERY_KEYS.WEB_CLIENT_CONFIG,
    queryFn: OptionService.getConfig,
  });
  const RouterStub = createRoutesStub([
    { path: "/install/license", Component: SuperAdminInstallLicense },
    {
      path: "/install/company",
      Component: () => <div data-testid="install-company-step" />,
    },
  ]);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterStub initialEntries={["/install/license"]} />
    </QueryClientProvider>,
  );
  await screen.findByTestId("super-admin-install-license");
}

describe("super admin install license step", () => {
  beforeEach(() => {
    setSuperAdminNuxStep("license");
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      createMockWebClientConfig(),
    );
    vi.spyOn(licenseService, "getLicense").mockResolvedValue({
      source: null,
      kind: null,
      key_hint: null,
      last_checked_at: null,
      last_check_succeeded: null,
      last_check_recorded: null,
      type: null,
      license_ends_at: null,
      features: null,
      limits: null,
      invalid_reason: null,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("links Customer Center in the step's text", async () => {
    // Arrange
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      createMockWebClientConfig({ app_mode: "saas" }),
    );
    vi.spyOn(licenseService, "getStatus").mockResolvedValue({
      state: "disabled",
      reason: null,
      offline: false,
      type: null,
      license_ends_at: null,
      expires_at: null,
      last_checked_at: null,
      customer_center_url: "https://customercenter.example.com",
      features: { sso: true },
    });

    // Act
    await renderLicenseStep();

    // Assert
    const link = await screen.findByTestId("customer-center-link");
    expect(link).toHaveTextContent("Customer Center");
    expect(link).toHaveAttribute("href", "https://customercenter.example.com");
  });

  it("opens the company step without a license when the admin skips", async () => {
    // Arrange
    const user = userEvent.setup();
    const saveLicense = vi.spyOn(licenseService, "saveLicense");
    await renderLicenseStep();

    // Act
    await user.click(screen.getByTestId("sa-nux-license-continue"));

    // Assert
    expect(await screen.findByTestId("install-company-step")).toBeVisible();
    expect(saveLicense).not.toHaveBeenCalled();
    expect(getSuperAdminNuxStep()).toBe("company");
  });

  it("saves a license key, then opens the company step", async () => {
    // Arrange
    const user = userEvent.setup();
    const saveLicense = vi
      .spyOn(licenseService, "saveLicense")
      .mockResolvedValue({
        source: "saved",
        kind: "key",
        key_hint: "ohe_lic_AbCd1234",
        last_checked_at: null,
        last_check_succeeded: null,
        last_check_recorded: null,
        type: null,
        license_ends_at: null,
        features: null,
        limits: null,
        invalid_reason: null,
      });
    await renderLicenseStep();

    // Act
    await user.type(
      await screen.findByTestId("license-key-input"),
      LICENSE_KEY,
    );
    await user.click(screen.getByTestId("license-key-save"));

    // Assert
    expect(await screen.findByTestId("install-company-step")).toBeVisible();
    expect(saveLicense).toHaveBeenCalledWith({ license_key: LICENSE_KEY });
    expect(getSuperAdminNuxStep()).toBe("company");
  });

  it("waits for a saved license's status before offering Next", async () => {
    const user = userEvent.setup();
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      createMockWebClientConfig({ app_mode: "saas" }),
    );
    vi.spyOn(licenseService, "getLicense").mockResolvedValue({
      source: "saved",
      kind: "key",
      key_hint: "ohe_lic_AbCd1234",
      last_checked_at: null,
      last_check_succeeded: null,
      last_check_recorded: null,
      type: null,
      license_ends_at: null,
      features: null,
      limits: null,
      invalid_reason: null,
    });
    let resolveStatus: (value: LicenseStatus) => void = () => {};
    vi.spyOn(licenseService, "getStatus").mockReturnValue(
      new Promise((resolve) => {
        resolveStatus = resolve;
      }),
    );
    await renderLicenseStep();

    const button = screen.getByTestId("sa-nux-license-continue");
    await waitFor(() => expect(button).toBeDisabled());
    await user.click(button);
    expect(
      screen.queryByTestId("install-company-step"),
    ).not.toBeInTheDocument();

    resolveStatus({
      state: "valid",
      reason: null,
      offline: false,
      type: "paid",
      license_ends_at: null,
      expires_at: null,
      last_checked_at: null,
      customer_center_url: "https://customercenter.example.com",
      features: { sso: true },
    });

    await waitFor(() => expect(button).toBeEnabled());
    expect(button).toHaveTextContent("SA_NUX$NEXT");
  });

  it("stays on the license step when the saved license is invalid", async () => {
    const user = userEvent.setup();
    const savedKey = {
      source: "saved",
      kind: "key",
      key_hint: "ohe_lic_AbCd1234",
      last_checked_at: null,
      last_check_succeeded: null,
      last_check_recorded: null,
      type: null,
      license_ends_at: null,
      features: null,
      limits: null,
      invalid_reason: null,
    } as const;
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      createMockWebClientConfig({ app_mode: "saas" }),
    );
    const getLicense = vi.spyOn(licenseService, "getLicense");
    const saveLicense = vi
      .spyOn(licenseService, "saveLicense")
      .mockImplementation(async () => {
        getLicense.mockResolvedValue(savedKey);
        return savedKey;
      });
    vi.spyOn(licenseService, "getStatus").mockResolvedValue({
      state: "invalid",
      reason: "invalid_key",
      offline: false,
      type: null,
      license_ends_at: null,
      expires_at: null,
      last_checked_at: null,
      customer_center_url: "https://customercenter.example.com",
      features: { sso: false },
    });
    await renderLicenseStep();

    await user.type(
      await screen.findByTestId("license-key-input"),
      LICENSE_KEY,
    );
    await user.click(screen.getByTestId("license-key-save"));

    await waitFor(() => expect(saveLicense).toHaveBeenCalledTimes(1));
    expect(await screen.findByTestId("license-status")).toHaveTextContent(
      "LICENSE$INVALID_KEY",
    );
    expect(
      screen.queryByTestId("install-company-step"),
    ).not.toBeInTheDocument();
    expect(getSuperAdminNuxStep()).toBe("license");
    expect(screen.getByTestId("sa-nux-license-continue")).toHaveTextContent(
      "SA_NUX$LICENSE_CONTINUE_ANYWAY",
    );
    await user.click(screen.getByTestId("sa-nux-license-continue"));
    expect(await screen.findByTestId("install-company-step")).toBeVisible();
    expect(getSuperAdminNuxStep()).toBe("company");
  });

  describe("when Customer Center cannot be reached", () => {
    const unreachable = {
      source: "saved",
      kind: "key",
      key_hint: "ohe_lic_AbCd<secret-hidden>",
      last_checked_at: "2026-12-16T10:00:00Z",
      last_check_succeeded: false,
      last_check_recorded: true,
      type: null,
      license_ends_at: null,
      features: null,
      limits: null,
      invalid_reason: null,
    } as const;

    it("stays on the step and shows the problem, even with enforcement off", async () => {
      // Arrange
      const user = userEvent.setup();
      const getLicense = vi.spyOn(licenseService, "getLicense");
      const saveLicense = vi
        .spyOn(licenseService, "saveLicense")
        .mockImplementation(async () => {
          getLicense.mockResolvedValue(unreachable);
          return unreachable;
        });
      vi.spyOn(OptionService, "getConfig").mockResolvedValue(
        createMockWebClientConfig({ app_mode: "saas" }),
      );
      vi.spyOn(licenseService, "getStatus").mockResolvedValue({
        state: "disabled",
        reason: null,
        offline: false,
        type: null,
        license_ends_at: null,
        expires_at: null,
        last_checked_at: null,
        customer_center_url: "https://customercenter.example.com",
        features: { sso: true },
      });
      await renderLicenseStep();

      // Act
      await user.type(
        await screen.findByTestId("license-key-input"),
        LICENSE_KEY,
      );
      await user.click(screen.getByTestId("license-key-save"));

      // Assert
      await waitFor(() => expect(saveLicense).toHaveBeenCalledTimes(1));
      expect(await screen.findByTestId("license-status")).toHaveTextContent(
        "LICENSE$UNVERIFIED",
      );
      expect(
        screen.queryByTestId("install-company-step"),
      ).not.toBeInTheDocument();
      expect(getSuperAdminNuxStep()).toBe("license");
      expect(screen.getByTestId("sa-nux-license-continue")).toHaveTextContent(
        "SA_NUX$LICENSE_CONTINUE_ANYWAY",
      );
    });

    it("lets the admin retry the check, then continue", async () => {
      // Arrange
      const user = userEvent.setup();
      const checked = {
        ...unreachable,
        last_check_succeeded: true,
        type: "paid",
        features: { sso: true, worklogs: false },
      };
      vi.spyOn(licenseService, "getLicense").mockResolvedValue(unreachable);
      const refresh = vi
        .spyOn(licenseService, "refreshLicense")
        .mockResolvedValueOnce(unreachable)
        .mockResolvedValue(checked);
      await renderLicenseStep();
      await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));

      // Act
      await user.click(await screen.findByTestId("license-refresh"));

      // Assert
      await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
      await waitFor(() =>
        expect(screen.getByTestId("sa-nux-license-continue")).toHaveTextContent(
          "SA_NUX$NEXT",
        ),
      );
      expect(screen.queryByTestId("license-status")).not.toBeInTheDocument();
    });
  });

  describe("a license already set when the step opens", () => {
    const fromEnvironment = {
      source: "environment",
      kind: "key",
      key_hint: "ohe_lic_AbCd<secret-hidden>",
      last_checked_at: null,
      last_check_succeeded: null,
      last_check_recorded: null,
      type: null,
      license_ends_at: null,
      features: null,
      limits: null,
      invalid_reason: null,
    } as const;

    it("is checked once, so Customer Center hears from the install at once", async () => {
      // Arrange
      vi.spyOn(licenseService, "getLicense").mockResolvedValue(fromEnvironment);
      const refresh = vi
        .spyOn(licenseService, "refreshLicense")
        .mockResolvedValue({ ...fromEnvironment, last_check_succeeded: true });

      // Act
      await renderLicenseStep();

      // Assert
      await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
      await new Promise((resolve) => {
        setTimeout(resolve, 50);
      });
      expect(refresh).toHaveBeenCalledTimes(1);
    });

    it("is not checked when no license is set", async () => {
      // Arrange
      const refresh = vi.spyOn(licenseService, "refreshLicense");

      // Act
      await renderLicenseStep();

      // Assert
      await screen.findByTestId("license-key-input");
      expect(refresh).not.toHaveBeenCalled();
    });

    it("is not checked when it is an offline license", async () => {
      // Arrange
      vi.spyOn(licenseService, "getLicense").mockResolvedValue({
        ...fromEnvironment,
        kind: "offline",
        key_hint: null,
      });
      const refresh = vi.spyOn(licenseService, "refreshLicense");

      // Act
      await renderLicenseStep();

      // Assert
      await screen.findByTestId("license-current");
      expect(refresh).not.toHaveBeenCalled();
    });
  });
});
