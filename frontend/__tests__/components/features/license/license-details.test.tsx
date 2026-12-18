import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  licenseService,
  type ConfiguredLicense,
} from "#/api/license-service/license-service.api";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { LicenseDetails } from "#/components/features/license/license-details";

const VALID_KEY: ConfiguredLicense = {
  source: "environment",
  kind: "key",
  key_hint: "ohe_lic_AbCd<secret-hidden>",
  last_checked_at: "2026-12-15T10:30:00Z",
  last_check_succeeded: true,
  last_check_recorded: null,
  type: "paid",
  license_ends_at: "2027-06-30T12:00:00Z",
  features: { sso: true, worklogs: false, factory_dashboards: false },
  limits: { users: 50, orgs: null, conversations: 5000, sandboxes: null },
};

function renderDetails(license: ConfiguredLicense) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <LicenseDetails license={license} />
    </QueryClientProvider>,
  );
}

vi.mock("#/utils/custom-toast-handlers", () => ({
  displayErrorToast: vi.fn(),
  displaySuccessToast: vi.fn(),
}));

describe("LicenseDetails", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.clearAllMocks();
  });

  it("shows the last check and that it succeeded", () => {
    renderDetails(VALID_KEY);

    expect(screen.getByTestId("license-last-check")).toHaveTextContent(
      "LICENSE$LAST_CHECKED",
    );
    expect(screen.getByTestId("license-last-check-result")).toHaveTextContent(
      "LICENSE$CHECK_SUCCEEDED",
    );
  });

  it("shows that the last check failed", () => {
    renderDetails({ ...VALID_KEY, last_check_succeeded: false });

    expect(screen.getByTestId("license-last-check-result")).toHaveTextContent(
      "LICENSE$CHECK_FAILED",
    );
  });

  it("warns when the check could not be saved to the database", () => {
    renderDetails({ ...VALID_KEY, last_check_recorded: false });

    expect(screen.getByTestId("license-check-not-saved")).toHaveTextContent(
      "LICENSE$CHECK_NOT_SAVED",
    );
  });

  it("shows no warning when the check was saved", () => {
    renderDetails({ ...VALID_KEY, last_check_recorded: true });

    expect(
      screen.queryByTestId("license-check-not-saved"),
    ).not.toBeInTheDocument();
  });

  it("says when the license has not been checked yet", () => {
    renderDetails({
      ...VALID_KEY,
      last_checked_at: null,
      last_check_succeeded: null,
      last_check_recorded: null,
    });

    expect(screen.getByTestId("license-last-check")).toHaveTextContent(
      "LICENSE$NOT_CHECKED_YET",
    );
  });

  it("lists only the capabilities that are on", () => {
    renderDetails(VALID_KEY);

    const capabilities = screen.getByTestId("license-capabilities");
    expect(capabilities).toHaveTextContent("LICENSE$FEATURE_SSO");
    expect(capabilities).not.toHaveTextContent("LICENSE$FEATURE_WORKLOGS");
  });

  it("lists the factory dashboards capability when it is on", () => {
    renderDetails({
      ...VALID_KEY,
      features: { sso: false, worklogs: false, factory_dashboards: true },
    });

    expect(screen.getByTestId("license-capabilities")).toHaveTextContent(
      "LICENSE$FEATURE_FACTORY_DASHBOARDS",
    );
  });

  it("omits the capabilities list when every capability is off", () => {
    renderDetails({
      ...VALID_KEY,
      features: {
        sso: false,
        worklogs: false,
        factory_dashboards: false,
      },
    });

    expect(
      screen.queryByTestId("license-capabilities"),
    ).not.toBeInTheDocument();
  });

  it("lists only the limits that are not unlimited", () => {
    renderDetails(VALID_KEY);

    expect(screen.getByTestId("license-limit-users")).toHaveTextContent("50");
    expect(screen.getByTestId("license-limit-conversations")).toHaveTextContent(
      "5,000",
    );
    expect(screen.queryByTestId("license-limit-orgs")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("license-limit-sandboxes"),
    ).not.toBeInTheDocument();
  });

  it("omits the limits list when every limit is unlimited", () => {
    renderDetails({
      ...VALID_KEY,
      limits: { users: null, orgs: null, conversations: null, sandboxes: null },
    });

    expect(screen.queryByTestId("license-limits")).not.toBeInTheDocument();
  });

  it("shows the expiration date", () => {
    renderDetails(VALID_KEY);

    expect(screen.getByTestId("license-expiration")).toHaveTextContent("2027");
  });

  it("says a license without an end date never expires", () => {
    renderDetails({ ...VALID_KEY, license_ends_at: null });

    expect(screen.getByTestId("license-expiration")).toHaveTextContent(
      "LICENSE$NEVER_EXPIRES",
    );
  });

  it("shows no expiration when the license is not valid", () => {
    renderDetails({
      ...VALID_KEY,
      type: null,
      license_ends_at: null,
      features: null,
      limits: null,
    });

    expect(screen.queryByTestId("license-expiration")).not.toBeInTheDocument();
  });

  it("checks the license again when Refresh is clicked", async () => {
    const user = userEvent.setup();
    const refresh = vi
      .spyOn(licenseService, "refreshLicense")
      .mockResolvedValue({
        ...VALID_KEY,
        last_checked_at: "2026-12-15T11:00:00Z",
      });
    renderDetails(VALID_KEY);

    await user.click(screen.getByTestId("license-refresh"));

    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
  });

  it.each([
    [
      "the check failed",
      { last_check_succeeded: false },
      "LICENSE$REFRESH_FAILED",
    ],
    [
      "the result could not be saved",
      { last_check_recorded: false },
      "LICENSE$REFRESH_NOT_SAVED",
    ],
    ["everything worked", { last_check_recorded: true }, "LICENSE$REFRESHED"],
  ] as const)(
    "tells the admin what happened when %s",
    async (_, result, message) => {
      const user = userEvent.setup();
      vi.spyOn(licenseService, "refreshLicense").mockResolvedValue({
        ...VALID_KEY,
        ...result,
      });
      renderDetails(VALID_KEY);

      await user.click(screen.getByTestId("license-refresh"));

      await waitFor(() =>
        expect(
          message === "LICENSE$REFRESHED"
            ? displaySuccessToast
            : displayErrorToast,
        ).toHaveBeenCalledWith(message),
      );
    },
  );

  it("has no Customer Center check or refresh for an offline license", () => {
    renderDetails({
      ...VALID_KEY,
      kind: "offline",
      key_hint: null,
      last_checked_at: null,
      last_check_succeeded: null,
      last_check_recorded: null,
    });

    expect(screen.queryByTestId("license-last-check")).not.toBeInTheDocument();
    expect(screen.queryByTestId("license-refresh")).not.toBeInTheDocument();
    expect(screen.getByTestId("license-expiration")).toBeInTheDocument();
  });
});
