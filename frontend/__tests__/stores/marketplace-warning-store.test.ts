import { afterEach, describe, expect, it } from "vitest";
import { useMarketplaceWarningStore } from "#/stores/marketplace-warning-store";
import { getConversationState } from "#/utils/conversation-local-storage";

const warning = (eventId: string, name = "acme") => ({
  eventId,
  name,
  detail: `Marketplace '${name}' (https://****@github.com/acme/skills.git) could not be loaded`,
});

const store = () => useMarketplaceWarningStore.getState();
const warningsOf = (conversationId: string) =>
  (store().warningsByConversation[conversationId] ?? []).map((w) => [
    w.eventId,
    w.name,
  ]);

afterEach(() => {
  useMarketplaceWarningStore.setState({
    warningsByConversation: {},
    seenEventIdsByConversation: {},
  });
  localStorage.clear();
});

describe("marketplace warning store", () => {
  it("adds a replayed event once", () => {
    store().addMarketplaceWarning("conv-a", warning("e1"));
    store().addMarketplaceWarning("conv-a", warning("e1"));

    expect(warningsOf("conv-a")).toEqual([["e1", "acme"]]);
  });

  it("does not let a replayed older failure replace a newer one", () => {
    store().addMarketplaceWarning("conv-a", warning("e1"));
    store().addMarketplaceWarning("conv-a", warning("e3"));
    // A reconnect replays every event in order, e1 included.
    store().addMarketplaceWarning("conv-a", warning("e1"));

    expect(warningsOf("conv-a")).toEqual([["e3", "acme"]]);
  });

  it("keeps one warning per marketplace, the newest", () => {
    store().addMarketplaceWarning("conv-a", warning("e1", "acme"));
    store().addMarketplaceWarning("conv-a", warning("e2", "platform"));
    store().addMarketplaceWarning("conv-a", warning("e3", "acme"));

    expect(warningsOf("conv-a")).toEqual([
      ["e2", "platform"],
      ["e3", "acme"],
    ]);
  });

  it("keeps each conversation's warnings to itself", () => {
    store().addMarketplaceWarning("conv-a", warning("e1"));

    expect(warningsOf("conv-b")).toEqual([]);
    expect(warningsOf("conv-a")).toEqual([["e1", "acme"]]);
  });

  it("remembers a dismissal for the conversation, across a reload", () => {
    store().addMarketplaceWarning("conv-a", warning("e1"));
    store().addMarketplaceWarning("conv-a", warning("e2", "platform"));

    store().dismissMarketplaceWarning("conv-a", "e1");
    expect(warningsOf("conv-a")).toEqual([["e2", "platform"]]);
    expect(getConversationState("conv-a").dismissedMarketplaceWarnings).toEqual(
      ["e1"],
    );

    // A reload empties the in-memory store; the replay brings e1 back.
    useMarketplaceWarningStore.setState({
      warningsByConversation: {},
      seenEventIdsByConversation: {},
    });
    store().addMarketplaceWarning("conv-a", warning("e1"));
    expect(warningsOf("conv-a")).toEqual([]);

    // The same marketplace failing again later is a new event: shown.
    store().addMarketplaceWarning("conv-a", warning("e9"));
    expect(warningsOf("conv-a")).toEqual([["e9", "acme"]]);
  });

  it("does not carry a dismissal to another conversation", () => {
    store().addMarketplaceWarning("conv-a", warning("e1"));
    store().dismissMarketplaceWarning("conv-a", "e1");

    store().addMarketplaceWarning("conv-b", warning("e1"));

    expect(warningsOf("conv-b")).toEqual([["e1", "acme"]]);
  });
});
