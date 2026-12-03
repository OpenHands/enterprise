import { describe, expect, it } from "vitest";
import translations from "#/i18n/translation.json";
import { getMarketplaceLoadErrorMessage } from "#/utils/marketplace-load-error";

// The detail the pinned agent-server (SDK 1.66.0) sends for an auto-load
// marketplace it could not load: its own format, with credentials in the
// source and in the error already redacted by the agent-server.
const sdkDetail = (name: string, redactedSource: string) =>
  `Marketplace '${name}' (${redactedSource}) could not be loaded, so its ` +
  "plugin skills, agents and hooks are unavailable: Failed to fetch plugin " +
  `from ${redactedSource}`;

const DETAIL = sdkDetail("acme", "https://github.com/acme/private-skills.git");

// One synthetic source per provider form a marketplace can use, shaped as
// conversation start resolves it for the member (credentials redacted).
const PROVIDER_SOURCES = [
  ["GitHub cloud", "https://****@github.com/acme/skills.git"],
  ["GitHub Enterprise Server", "https://****@ghe.example.com/acme/skills.git"],
  ["GitLab.com", "https://****@gitlab.com/acme/skills.git"],
  ["GitLab self-managed", "https://****@gitlab.example.com/acme/skills.git"],
  ["Bitbucket Cloud", "https://****@bitbucket.org/acme/skills.git"],
  [
    "Bitbucket Data Center",
    "https://****@bitbucket.example.com/scm/acme/skills.git",
  ],
  ["Azure DevOps", "https://dev.azure.com/acme/Platform/_git/skills"],
  ["Forgejo", "https://****@forgejo.example.com/acme/skills.git"],
  ["Unresolved owner/repo", "acme/skills"],
] as const;

describe("getMarketplaceLoadErrorMessage", () => {
  it("adds actionable copy naming the marketplace and keeps the detail", () => {
    const message = getMarketplaceLoadErrorMessage({
      code: "MarketplaceLoadError",
      detail: DETAIL,
    });

    expect(message).toContain("CONVERSATION$MARKETPLACE_LOAD_FAILED");
    expect(message).toContain(DETAIL);
  });

  it.each(PROVIDER_SOURCES)(
    "handles a %s marketplace failure the same way",
    (_provider, source) => {
      const detail = sdkDetail("acme-skills", source);

      const message = getMarketplaceLoadErrorMessage({
        code: "MarketplaceLoadError",
        detail,
      });

      expect(message).toBe(`CONVERSATION$MARKETPLACE_LOAD_FAILED\n\n${detail}`);
    },
  );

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

describe("marketplace warning copy", () => {
  const PROVIDER_NAMES =
    /github|gitlab|bitbucket|azure|forgejo|gitea|codeberg/i;
  // The warnings name no provider: the same copy serves every provider, and
  // never says access was denied, only what to check.
  it.each([
    "SETTINGS$MARKETPLACE_ORG_ACCESS_NOTE",
    "SETTINGS$MARKETPLACE_CHECK_PRIVATE_ORG",
    "CONVERSATION$MARKETPLACE_LOAD_FAILED",
  ] as const)("%s is provider-neutral in every language", (key) => {
    const entry = (translations as Record<string, Record<string, string>>)[key];
    expect(Object.keys(entry)).toHaveLength(15);
    for (const text of Object.values(entry)) {
      expect(text).not.toMatch(PROVIDER_NAMES);
    }
    expect(entry.en).not.toMatch(/denied|forbidden|no access/i);
  });
});
