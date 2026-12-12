import { describe, expect, it } from "vitest";
import translations from "#/i18n/translation.json";
import { parseMarketplaceLoadError } from "#/utils/marketplace-load-error";
import sdkEvent from "../fixtures/marketplace-load-error-event.json";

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

const event = (overrides: Record<string, unknown> = {}) => ({
  id: "event-1",
  kind: "ConversationErrorEvent",
  source: "environment",
  code: "MarketplaceLoadError",
  detail: DETAIL,
  ...overrides,
});

describe("parseMarketplaceLoadError", () => {
  it("reads the event the pinned SDK emits", () => {
    // The fixture is the SDK's own output, checked by the backend contract
    // test (tests/unit/app_server/test_marketplace_load_error_contract.py).
    expect(parseMarketplaceLoadError(sdkEvent)).toEqual({
      eventId: sdkEvent.id,
      name: "acme",
      detail: sdkEvent.detail,
    });
    expect(sdkEvent.detail).not.toMatch(/synthetic-token|x-token-auth/);
  });

  it.each(PROVIDER_SOURCES)(
    "reads a %s marketplace failure the same way",
    (_provider, source) => {
      const detail = sdkDetail("acme-skills", source);

      expect(parseMarketplaceLoadError(event({ detail }))).toEqual({
        eventId: "event-1",
        name: "acme-skills",
        detail,
      });
    },
  );

  it("ignores every other error", () => {
    expect(
      parseMarketplaceLoadError(event({ code: "PluginLoadError" })),
    ).toBeNull();
    expect(
      parseMarketplaceLoadError(event({ code: "LLMError", detail: "boom" })),
    ).toBeNull();
    expect(
      parseMarketplaceLoadError(event({ kind: "ServerErrorEvent" })),
    ).toBeNull();
  });

  it("ignores a marketplace error it cannot identify", () => {
    expect(
      parseMarketplaceLoadError(event({ detail: "unexpected shape" })),
    ).toBeNull();
    expect(parseMarketplaceLoadError(event({ id: undefined }))).toBeNull();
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
