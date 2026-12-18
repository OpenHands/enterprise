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

  // A marketplace that failed twice (e1, then e3) and was dismissed: after a
  // reload the main and planning sockets may replay the failures in either
  // order, and neither may come back.
  const reload = () =>
    useMarketplaceWarningStore.setState({
      warningsByConversation: {},
      seenEventIdsByConversation: {},
    });

  it.each([
    ["older first", ["e1", "e3"], ["e1", "e3"]],
    ["older first, replayed newest first", ["e1", "e3"], ["e3", "e1"]],
    ["newest first", ["e3", "e1"], ["e1", "e3"]],
    ["newest first, replayed newest first", ["e3", "e1"], ["e3", "e1"]],
  ])(
    "keeps every earlier failure of a dismissed marketplace dismissed (%s)",
    (_label, arrival, replay) => {
      arrival.forEach((id) =>
        store().addMarketplaceWarning("conv-a", warning(id)),
      );
      store().addMarketplaceWarning("conv-a", warning("p1", "platform"));
      const [shown] = store().warningsByConversation["conv-a"];
      expect(shown.name).toBe("acme");

      store().dismissMarketplaceWarning("conv-a", shown.eventId);
      expect(
        [
          ...(getConversationState("conv-a").dismissedMarketplaceWarnings ??
            []),
        ].sort(),
      ).toEqual(["e1", "e3"]);

      reload();
      replay.forEach((id) =>
        store().addMarketplaceWarning("conv-a", warning(id)),
      );
      store().addMarketplaceWarning("conv-a", warning("p1", "platform"));

      // Only the other marketplace's warning is back.
      expect(warningsOf("conv-a")).toEqual([["p1", "platform"]]);

      // A genuinely new failure of the dismissed marketplace is shown.
      store().addMarketplaceWarning("conv-a", warning("e9"));
      expect(warningsOf("conv-a")).toEqual([
        ["p1", "platform"],
        ["e9", "acme"],
      ]);

      // Another conversation is untouched.
      store().addMarketplaceWarning("conv-b", warning("e1"));
      expect(warningsOf("conv-b")).toEqual([["e1", "acme"]]);
    },
  );

  it("does not carry a dismissal to another conversation", () => {
    store().addMarketplaceWarning("conv-a", warning("e1"));
    store().dismissMarketplaceWarning("conv-a", "e1");

    store().addMarketplaceWarning("conv-b", warning("e1"));

    expect(warningsOf("conv-b")).toEqual([["e1", "acme"]]);
  });
});
