import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "test-utils";
import ExperimentalSettingsScreen from "#/routes/experimental-settings";
import ExperimentalFeaturesService, {
  type ExperimentalFeature,
} from "#/api/experimental-features-service/experimental-features-service.api";

vi.mock("#/hooks/query/use-is-authed", () => ({
  useIsAuthed: () => ({ data: true }),
}));

const FEATURES: ExperimentalFeature[] = [
  {
    key: "conversation_reactions",
    label: "Conversation reactions",
    description: "The agent can react to your messages.",
    enabled: false,
  },
  {
    key: "ask_user",
    label: "Decision cards",
    description: "The agent can ask you one question with options.",
    enabled: true,
  },
];

describe("ExperimentalSettingsScreen", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("lists the switches the server returns with their state", async () => {
    vi.spyOn(ExperimentalFeaturesService, "listFeatures").mockResolvedValue(
      FEATURES,
    );

    renderWithProviders(<ExperimentalSettingsScreen />);

    const reactions = await screen.findByTestId(
      "experimental-feature-conversation_reactions",
    );
    expect(reactions).not.toBeChecked();
    expect(screen.getByTestId("experimental-feature-ask_user")).toBeChecked();
    expect(screen.getByText("Conversation reactions")).toBeInTheDocument();
    expect(
      screen.getByText("The agent can ask you one question with options."),
    ).toBeInTheDocument();
  });

  it("saves a switch as soon as it is toggled and shows the saved state", async () => {
    const user = userEvent.setup();
    vi.spyOn(ExperimentalFeaturesService, "listFeatures").mockResolvedValue(
      FEATURES,
    );
    const updateSpy = vi
      .spyOn(ExperimentalFeaturesService, "updateFeature")
      .mockResolvedValue({ ...FEATURES[0], enabled: true });

    renderWithProviders(<ExperimentalSettingsScreen />);
    const reactions = await screen.findByTestId(
      "experimental-feature-conversation_reactions",
    );
    await user.click(reactions);

    await waitFor(() =>
      expect(updateSpy).toHaveBeenCalledWith("conversation_reactions", true),
    );
    await waitFor(() =>
      expect(
        screen.getByTestId("experimental-feature-conversation_reactions"),
      ).toBeChecked(),
    );
    expect(updateSpy).toHaveBeenCalledTimes(1);
  });
});
