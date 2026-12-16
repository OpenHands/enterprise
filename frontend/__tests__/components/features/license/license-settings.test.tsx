import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  licenseService,
  type ConfiguredLicense,
  type LicenseStatus,
} from "#/api/license-service/license-service.api";
import OptionService from "#/api/option-service/option-service.api";
import { LicenseSettings } from "#/components/features/license/license-settings";
import { QUERY_KEYS } from "#/hooks/query/query-keys";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";

const LICENSE_KEY = `ohe_lic_AbCd1234${"x".repeat(24)}`;

const NO_DETAILS = {
  last_checked_at: null,
  last_check_succeeded: null,
  last_check_recorded: null,
  type: null,
  license_ends_at: null,
  features: null,
  limits: null,
  invalid_reason: null,
};

const NO_LICENSE: ConfiguredLicense = {
  ...NO_DETAILS,
  source: null,
  kind: null,
  key_hint: null,
};

const SAVED_KEY: ConfiguredLicense = {
  ...NO_DETAILS,
  source: "saved",
  kind: "key",
  key_hint: "ohe_lic_AbCd1234",
};

const SAVED_OFFLINE: ConfiguredLicense = {
  ...NO_DETAILS,
  source: "saved",
  kind: "offline",
  key_hint: null,
};

const ENFORCEMENT_OFF: LicenseStatus = {
  state: "disabled",
  reason: null,
  offline: false,
  type: null,
  license_ends_at: null,
  expires_at: null,
  last_checked_at: null,
  customer_center_url: "https://customercenter.openhands.dev",
  features: { sso: true },
};

async function renderLicenseSettings(onSaved?: () => void) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // The pages that show the license render once the config has loaded.
  await queryClient.prefetchQuery({
    queryKey: QUERY_KEYS.WEB_CLIENT_CONFIG,
    queryFn: OptionService.getConfig,
  });
  render(
    <QueryClientProvider client={queryClient}>
      <LicenseSettings onSaved={onSaved} />
    </QueryClientProvider>,
  );
}

describe("LicenseSettings", () => {
  beforeEach(() => {
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      createMockWebClientConfig({ app_mode: "saas" }),
    );
    vi.spyOn(licenseService, "getStatus").mockResolvedValue(ENFORCEMENT_OFF);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("says when no license is set", async () => {
    // Arrange
    vi.spyOn(licenseService, "getLicense").mockResolvedValue(NO_LICENSE);

    // Act
    await renderLicenseSettings();

    // Assert
    expect(await screen.findByTestId("license-current")).toHaveTextContent(
      "LICENSE$NONE_SET",
    );
  });

  it("saves a typed license key and shows it as the current license", async () => {
    // Arrange
    const user = userEvent.setup();
    const onSaved = vi.fn();
    vi.spyOn(licenseService, "getLicense").mockResolvedValue(NO_LICENSE);
    const saveLicense = vi
      .spyOn(licenseService, "saveLicense")
      .mockResolvedValue(SAVED_KEY);
    await renderLicenseSettings(onSaved);

    // Act
    await user.type(
      await screen.findByTestId("license-key-input"),
      ` ${LICENSE_KEY} `,
    );
    await user.click(screen.getByTestId("license-key-save"));

    // Assert
    await waitFor(() =>
      expect(saveLicense).toHaveBeenCalledWith({ license_key: LICENSE_KEY }),
    );
    expect(await screen.findByTestId("license-key-hint")).toHaveTextContent(
      "ohe_lic_AbCd1234",
    );
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  });

  it("does not call onSaved when the server finds the saved license invalid", async () => {
    const user = userEvent.setup();
    const onSaved = vi.fn();
    vi.spyOn(licenseService, "getLicense").mockResolvedValue(NO_LICENSE);
    const saveLicense = vi
      .spyOn(licenseService, "saveLicense")
      .mockResolvedValue(SAVED_KEY);
    vi.spyOn(licenseService, "getStatus").mockResolvedValue({
      ...ENFORCEMENT_OFF,
      state: "invalid",
      reason: "invalid_key",
    });
    await renderLicenseSettings(onSaved);

    await user.type(
      await screen.findByTestId("license-key-input"),
      LICENSE_KEY,
    );
    await user.click(screen.getByTestId("license-key-save"));

    await waitFor(() => expect(saveLicense).toHaveBeenCalledTimes(1));
    expect(await screen.findByTestId("license-status")).toHaveTextContent(
      "LICENSE$INVALID_KEY",
    );
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("does not call onSaved when the check with Customer Center failed", async () => {
    // Arrange
    const user = userEvent.setup();
    const onSaved = vi.fn();
    vi.spyOn(licenseService, "getLicense").mockResolvedValue(NO_LICENSE);
    const saveLicense = vi
      .spyOn(licenseService, "saveLicense")
      .mockResolvedValue({ ...SAVED_KEY, last_check_succeeded: false });
    await renderLicenseSettings(onSaved);

    // Act
    await user.type(
      await screen.findByTestId("license-key-input"),
      LICENSE_KEY,
    );
    await user.click(screen.getByTestId("license-key-save"));

    // Assert
    await waitFor(() => expect(saveLicense).toHaveBeenCalledTimes(1));
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("does not call onSaved when Customer Center says the key is not valid", async () => {
    // Arrange
    const user = userEvent.setup();
    const onSaved = vi.fn();
    vi.spyOn(licenseService, "getLicense").mockResolvedValue(NO_LICENSE);
    const saveLicense = vi
      .spyOn(licenseService, "saveLicense")
      .mockResolvedValue({ ...SAVED_KEY, invalid_reason: "invalid_key" });
    await renderLicenseSettings(onSaved);

    // Act
    await user.type(
      await screen.findByTestId("license-key-input"),
      LICENSE_KEY,
    );
    await user.click(screen.getByTestId("license-key-save"));

    // Assert
    await waitFor(() => expect(saveLicense).toHaveBeenCalledTimes(1));
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("does not call onSaved when the license status cannot be checked", async () => {
    const user = userEvent.setup();
    const onSaved = vi.fn();
    vi.spyOn(licenseService, "getLicense").mockResolvedValue(NO_LICENSE);
    const saveLicense = vi
      .spyOn(licenseService, "saveLicense")
      .mockResolvedValue(SAVED_KEY);
    const getStatus = vi
      .spyOn(licenseService, "getStatus")
      .mockRejectedValue(new Error("status unavailable"));
    await renderLicenseSettings(onSaved);

    await user.type(
      await screen.findByTestId("license-key-input"),
      LICENSE_KEY,
    );
    await user.click(screen.getByTestId("license-key-save"));

    await waitFor(() => expect(saveLicense).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(getStatus).toHaveBeenCalled());
    expect(onSaved).not.toHaveBeenCalled();
  });

  it.each([
    ["valid", "invalid", 0],
    ["invalid", "valid", 1],
  ] as const)(
    "uses the post-save status when %s changes to %s",
    async (before, after, calls) => {
      const user = userEvent.setup();
      const onSaved = vi.fn();
      vi.spyOn(licenseService, "getLicense").mockResolvedValue(SAVED_KEY);
      const getStatus = vi.spyOn(licenseService, "getStatus");
      const status = (state: "valid" | "invalid"): LicenseStatus => ({
        ...ENFORCEMENT_OFF,
        state,
        reason: state === "invalid" ? "invalid_key" : null,
      });
      getStatus.mockResolvedValue(status(before));
      vi.spyOn(licenseService, "saveLicense").mockImplementation(async () => {
        getStatus.mockResolvedValue(status(after));
        return SAVED_KEY;
      });
      const expectStatus = async (state: "valid" | "invalid") => {
        if (state === "valid") {
          expect(await screen.findByText("LICENSE$VALID")).toBeVisible();
        } else {
          expect(await screen.findByTestId("license-status")).toHaveTextContent(
            "LICENSE$INVALID_KEY",
          );
        }
      };
      await renderLicenseSettings(onSaved);
      await expectStatus(before);
      await user.type(screen.getByTestId("license-key-input"), LICENSE_KEY);
      await user.click(screen.getByTestId("license-key-save"));
      await expectStatus(after);
      await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(calls));
    },
  );

  it.each(["valid", "pending", "unverified", "disabled"] as const)(
    "calls onSaved for a saved license with %s status",
    async (state) => {
      const user = userEvent.setup();
      const onSaved = vi.fn();
      vi.spyOn(licenseService, "getLicense").mockResolvedValue(NO_LICENSE);
      vi.spyOn(licenseService, "saveLicense").mockResolvedValue(SAVED_KEY);
      vi.spyOn(licenseService, "getStatus").mockResolvedValue({
        ...ENFORCEMENT_OFF,
        state,
      });
      await renderLicenseSettings(onSaved);
      await user.type(
        await screen.findByTestId("license-key-input"),
        LICENSE_KEY,
      );
      await user.click(screen.getByTestId("license-key-save"));
      await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    },
  );

  it("saves the contents of an uploaded offline license file", async () => {
    // Arrange
    const user = userEvent.setup();
    const contents = JSON.stringify({ key_id: "prod-1", payload: "{}" });
    const file = new File([contents], "openhands-license.json", {
      type: "application/json",
    });
    // jsdom's File cannot read itself as text.
    file.text = async () => contents;
    vi.spyOn(licenseService, "getLicense").mockResolvedValue(SAVED_KEY);
    const saveLicense = vi
      .spyOn(licenseService, "saveLicense")
      .mockResolvedValue(SAVED_OFFLINE);
    await renderLicenseSettings();

    // Act
    await user.upload(await screen.findByTestId("license-offline-input"), file);

    // Assert
    await waitFor(() =>
      expect(saveLicense).toHaveBeenCalledWith({ offline_license: contents }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("license-current")).toHaveTextContent(
        "SUPER_ADMIN$INSTANCE_OFFLINE_LICENSE",
      ),
    );
  });

  it("cannot be changed when the license is set in the environment", async () => {
    // Arrange
    vi.spyOn(licenseService, "getLicense").mockResolvedValue({
      ...SAVED_KEY,
      source: "environment",
    });

    // Act
    await renderLicenseSettings();

    // Assert
    expect(
      await screen.findByTestId("license-from-environment"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("license-key-hint")).toHaveTextContent(
      "ohe_lic_AbCd1234",
    );
    expect(screen.queryByTestId("license-key-input")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("license-offline-input"),
    ).not.toBeInTheDocument();
  });

  it("reports a saved license that is not valid", async () => {
    // Arrange
    vi.spyOn(licenseService, "getLicense").mockResolvedValue(SAVED_KEY);
    vi.spyOn(licenseService, "getStatus").mockResolvedValue({
      ...ENFORCEMENT_OFF,
      state: "invalid",
      reason: "invalid_key",
    });

    // Act
    await renderLicenseSettings();

    // Assert
    expect(await screen.findByTestId("license-status")).toHaveTextContent(
      "LICENSE$INVALID_KEY",
    );
  });
});
