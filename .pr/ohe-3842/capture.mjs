// Evidence capture for OHE-3842: the MCP servers and Secrets pickers of a
// personal Agent Profile on Settings > Agent Profiles.
//
// Runs against the frontend's mock API. That API has no Agent Profiles
// endpoints and no organization-shared secrets, so the script answers
// GET /api/agent-profiles and GET /api/agent-profiles/reviewer itself (one
// personal profile saved before this change, with no lists and no scope),
// turns the Agent Profiles page on in the web-client config, and adds two
// organization-shared secrets to the secrets search.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true \
//     VITE_MOCK_ORG_MCP_SERVERS=true npx react-router dev --port 3197
// Usage: node .pr/ohe-3842/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-3842";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ channel: "chrome", headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
// The dev server compiles on the first request, which can take minutes.
page.setDefaultTimeout(300000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");

  const stored = {
    agent_kind: "openhands",
    id: "5f0c1c5e-2b7d-4e0a-9d39-6a1f3c2b7e10",
    name: "reviewer",
    revision: 3,
    // The LLM profile the mock API has.
    llm_profile_ref: "default",
    mcp_server_refs: null,
    secret_refs: null,
  };
  // Endpoints the mock API does not have: answered here.
  const answers = [
    [
      /\/api\/agent-profiles\/reviewer(\?|$)/,
      () => ({ name: "reviewer", scope: "personal", profile: stored }),
    ],
    [
      /\/api\/agent-profiles(\?|$)/,
      () => ({
        profiles: [
          {
            id: stored.id,
            name: stored.name,
            agent_kind: stored.agent_kind,
            revision: stored.revision,
            llm_profile_ref: stored.llm_profile_ref,
            mcp_server_refs: stored.mcp_server_refs,
            scope: "personal",
          },
        ],
        active_agent_profile_id: null,
        org_default_agent_profile_id: null,
      }),
    ],
  ];
  // Endpoints the mock API has: its answer is extended.
  const rewrites = [
    [
      /\/api\/v1\/web-client\/config/,
      (config) => ({
        ...config,
        feature_flags: {
          ...config.feature_flags,
          enable_agent_profiles_page: true,
        },
      }),
    ],
    [
      /\/api\/v1\/secrets\/search/,
      (page) => ({
        ...page,
        items: [
          ...page.items.map((secret) => ({ ...secret, scope: "personal" })),
          {
            name: "SHARED_DATADOG_KEY",
            description: "Shared Datadog API key",
            scope: "organization",
          },
          {
            name: "SHARED_POSTHOG_KEY",
            description: "Shared PostHog API key",
            scope: "organization",
          },
        ],
      }),
    ],
  ];
  const lookup = (table, url) =>
    table.find(([pattern]) => pattern.test(url ?? ""))?.[1];

  const { open } = XMLHttpRequest.prototype;
  XMLHttpRequest.prototype.open = function patchedOpen(method, url, ...rest) {
    this.requestedMethod = String(method).toUpperCase();
    this.requestedUrl = String(url);
    return open.call(this, method, url, ...rest);
  };
  const isRead = (request) =>
    request.requestedMethod === "GET" &&
    request.readyState === XMLHttpRequest.DONE;
  const status = Object.getOwnPropertyDescriptor(
    XMLHttpRequest.prototype,
    "status",
  );
  Object.defineProperty(XMLHttpRequest.prototype, "status", {
    get() {
      return isRead(this) && lookup(answers, this.requestedUrl)
        ? 200
        : status.get.call(this);
    },
  });
  const responseText = Object.getOwnPropertyDescriptor(
    XMLHttpRequest.prototype,
    "responseText",
  );
  Object.defineProperty(XMLHttpRequest.prototype, "responseText", {
    get() {
      const text = responseText.get.call(this);
      if (!isRead(this)) return text;
      const answer = lookup(answers, this.requestedUrl);
      if (answer) return JSON.stringify(answer());
      const rewrite = lookup(rewrites, this.requestedUrl);
      if (!rewrite || !text) return text;
      try {
        return JSON.stringify(rewrite(JSON.parse(text)));
      } catch {
        return text;
      }
    },
  });
});

/** The value a picker's dropdown shows. */
const shown = (testId) =>
  page
    .getByTestId(testId)
    .evaluate((el) => el.value ?? el.querySelector("input")?.value ?? "");

/** Scrolls the MCP servers picker to the top, so both pickers are in view. */
const showPickers = async () => {
  const mcp = page.getByTestId("agent-profile-mcp-mode");
  await mcp.waitFor();
  await mcp.evaluate((el) =>
    el.scrollIntoView({ block: "start", behavior: "instant" }),
  );
  await page.mouse.wheel(0, -90);
  await page.waitForTimeout(500);
};

try {
  // 1. A new personal profile: nothing is selected until the user chooses.
  await page.goto(`${baseUrl}/settings/agents`, {
    waitUntil: "domcontentloaded",
  });
  await page.getByTestId("add-agent-profile").click();
  await page.getByTestId("agent-profile-editor").waitFor();
  await page.getByTestId("agent-profile-name-input").fill("docs-writer");
  await showPickers();
  console.log(
    "new profile, MCP servers:",
    await shown("agent-profile-mcp-mode"),
  );
  console.log(
    "new profile, Secrets:",
    await shown("agent-profile-secrets-mode"),
  );
  await page.screenshot({
    path: `${output}/01-new-profile-nothing-selected.png`,
  });

  // 2. The three choices of the Secrets picker.
  await page.getByTestId("agent-profile-secrets-mode").click();
  const options = page.getByRole("option");
  await options.first().waitFor();
  // Let the list finish opening.
  await page.waitForTimeout(800);
  console.log("Secrets choices:", await options.allInnerTexts());
  await page.screenshot({ path: `${output}/02-secrets-choices.png` });
  await page.keyboard.press("Escape");

  // 3. The three choices of the MCP servers picker.
  await page.getByTestId("agent-profile-mcp-mode").click();
  await options.first().waitFor();
  await page.waitForTimeout(800);
  console.log("MCP servers choices:", await options.allInnerTexts());
  await page.screenshot({ path: `${output}/03-mcp-server-choices.png` });
  await page.keyboard.press("Escape");

  // 4. A profile saved before this change, with no lists: personal only.
  await page.getByTestId("back-to-agent-profiles").click();
  await page.getByTestId("agent-profile-menu-trigger").first().click();
  await page.getByTestId("profile-edit").click();
  await page.getByTestId("agent-profile-editor").waitFor();
  await showPickers();
  console.log(
    "stored profile, MCP servers:",
    await shown("agent-profile-mcp-mode"),
  );
  console.log(
    "stored profile, Secrets:",
    await shown("agent-profile-secrets-mode"),
  );
  console.log(
    "stored profile, save offered:",
    await page.getByTestId("save-agent-profile-btn").isEnabled(),
  );
  await page.screenshot({
    path: `${output}/04-existing-profile-personal-only.png`,
  });
} finally {
  await browser.close();
}
