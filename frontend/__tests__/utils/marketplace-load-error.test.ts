import { describe, expect, it } from "vitest";
import { getMarketplaceLoadErrorMessage } from "#/utils/marketplace-load-error";

// The detail the pinned agent-server sends for an auto-load marketplace it
// could not load (credentials already redacted by the agent-server).
const DETAIL =
  "Marketplace 'acme' (https://github.com/acme/private-skills.git) could not " +
  "be loaded, so its plugin skills, agents and hooks are unavailable: " +
  "Failed to fetch plugin";

describe("getMarketplaceLoadErrorMessage", () => {
  it("adds actionable copy naming the marketplace and keeps the detail", () => {
    const message = getMarketplaceLoadErrorMessage({
      code: "MarketplaceLoadError",
      detail: DETAIL,
    });

    expect(message).toContain("CONVERSATION$MARKETPLACE_LOAD_FAILED");
    expect(message).toContain(DETAIL);
  });

  it("leaves other conversation errors alone", () => {
    expect(
      getMarketplaceLoadErrorMessage({
        code: "PluginLoadError",
        detail: DETAIL,
      }),
    ).toBeNull();
    expect(
      getMarketplaceLoadErrorMessage({ code: "LLMError", detail: "boom" }),
    ).toBeNull();
  });

  it("falls back to the raw detail when the marketplace is not named", () => {
    expect(
      getMarketplaceLoadErrorMessage({
        code: "MarketplaceLoadError",
        detail: "unexpected shape",
      }),
    ).toBeNull();
  });
});
