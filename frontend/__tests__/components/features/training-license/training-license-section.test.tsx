import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TrainingLicenseSection } from "#/components/features/training-license/training-license-section";
import OptionService from "#/api/option-service/option-service.api";
import { trainingLicenseService } from "#/api/training-license-service/training-license-service.api";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";
import * as toastHandlers from "#/utils/custom-toast-handlers";

const status = (overrides = {}) => ({
  enabled: true,
  opted_in: false,
  credits_granted: false,
  credit_amount: 100,
  ...overrides,
});

const renderSection = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TrainingLicenseSection />
    </QueryClientProvider>,
  );
};

describe("TrainingLicenseSection", () => {
  beforeEach(() => {
    vi.spyOn(OptionService, "getConfig").mockResolvedValue(
      createMockWebClientConfig({ app_mode: "saas" }),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders nothing while the program is off", async () => {
    const getStatus = vi
      .spyOn(trainingLicenseService, "getStatus")
      .mockResolvedValue(status({ enabled: false }));

    renderSection();

    await waitFor(() => expect(getStatus).toHaveBeenCalled());
    expect(
      screen.queryByTestId("training-license-section"),
    ).not.toBeInTheDocument();
  });

  it("opts in from settings", async () => {
    vi.spyOn(trainingLicenseService, "getStatus").mockResolvedValue(status());
    const update = vi
      .spyOn(trainingLicenseService, "update")
      .mockResolvedValue(status({ opted_in: true, credits_granted: true }));
    const user = userEvent.setup();

    renderSection();
    await screen.findByTestId("training-license-section");
    expect(
      screen.getByText("TRAINING_LICENSE$SETTINGS_DESCRIPTION", {
        exact: false,
      }),
    ).toBeInTheDocument();

    await user.click(screen.getByText("TRAINING_LICENSE$SETTINGS_TITLE"));

    await waitFor(() => expect(update).toHaveBeenCalled());
    expect(update.mock.calls[0][0]).toBe(true);
    await waitFor(() =>
      expect(screen.getByTestId("training-license-toggle")).toBeChecked(),
    );
  });

  it("shows the saved choice when the credits could not be updated", async () => {
    const getStatus = vi
      .spyOn(trainingLicenseService, "getStatus")
      .mockResolvedValueOnce(status())
      .mockResolvedValue(status({ opted_in: true }));
    vi.spyOn(trainingLicenseService, "update").mockRejectedValue(
      new Error("Request failed with status code 503"),
    );
    const errorToast = vi.spyOn(toastHandlers, "displayErrorToast");
    const user = userEvent.setup();

    renderSection();
    await screen.findByTestId("training-license-section");
    await user.click(screen.getByText("TRAINING_LICENSE$SETTINGS_TITLE"));

    await waitFor(() => expect(errorToast).toHaveBeenCalled());
    await waitFor(() => expect(getStatus).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.getByTestId("training-license-toggle")).toBeChecked(),
    );
  });
});
