import { afterEach, describe, expect, it } from "vitest";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MarketplaceWarningBanner } from "#/components/features/chat/marketplace-warning-banner";
import { useMarketplaceWarningStore } from "#/stores/marketplace-warning-store";

const detail = (name: string) =>
  `Marketplace '${name}' (https://****@github.com/acme/${name}.git) could ` +
  "not be loaded, so its plugin skills, agents and hooks are unavailable: " +
  `Failed to fetch plugin from https://****@github.com/acme/${name}.git`;

const add = (conversationId: string, eventId: string, name: string) =>
  act(() => {
    useMarketplaceWarningStore
      .getState()
      .addMarketplaceWarning(conversationId, {
        eventId,
        name,
        detail: detail(name),
      });
  });

afterEach(() => {
  useMarketplaceWarningStore.setState({
    warningsByConversation: {},
    seenEventIdsByConversation: {},
  });
  localStorage.clear();
});

describe("MarketplaceWarningBanner", () => {
  it("shows nothing without warnings", () => {
    render(<MarketplaceWarningBanner conversationId="conv-a" />);

    expect(
      screen.queryByTestId("marketplace-warnings"),
    ).not.toBeInTheDocument();
  });

  it("shows the actionable copy for each marketplace, detail on request", async () => {
    const user = userEvent.setup();
    add("conv-a", "e1", "acme");
    add("conv-a", "e2", "platform");

    render(<MarketplaceWarningBanner conversationId="conv-a" />);

    const banners = screen.getAllByTestId("marketplace-warning-banner");
    expect(banners.map((b) => b.dataset.marketplace)).toEqual([
      "acme",
      "platform",
    ]);
    // The guidance is always visible; only the technical detail folds.
    expect(
      within(banners[0]).getByTestId("marketplace-warning-message"),
    ).toHaveTextContent("CONVERSATION$MARKETPLACE_LOAD_FAILED");
    expect(
      within(banners[0]).queryByTestId("marketplace-warning-detail"),
    ).not.toBeInTheDocument();

    await user.click(
      within(banners[0]).getByTestId("marketplace-warning-toggle"),
    );

    expect(
      within(banners[0]).getByTestId("marketplace-warning-detail"),
    ).toHaveTextContent(detail("acme"));
  });

  it("dismisses one marketplace's warning", async () => {
    const user = userEvent.setup();
    add("conv-a", "e1", "acme");
    add("conv-a", "e2", "platform");
    render(<MarketplaceWarningBanner conversationId="conv-a" />);

    const [acme] = screen.getAllByTestId("marketplace-warning-banner");
    await user.click(within(acme).getByTestId("marketplace-warning-dismiss"));

    expect(
      screen
        .getAllByTestId("marketplace-warning-banner")
        .map((b) => b.dataset.marketplace),
    ).toEqual(["platform"]);
  });

  it("shows only the open conversation's warnings", () => {
    add("conv-a", "e1", "acme");

    const { rerender } = render(
      <MarketplaceWarningBanner conversationId="conv-b" />,
    );
    expect(
      screen.queryByTestId("marketplace-warnings"),
    ).not.toBeInTheDocument();

    rerender(<MarketplaceWarningBanner conversationId="conv-a" />);
    expect(screen.getAllByTestId("marketplace-warning-banner")).toHaveLength(1);
  });
});
