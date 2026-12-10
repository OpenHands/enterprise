// Evidence capture for OHE-4371: deleting an organization LLM profile.
//
// Runs against the frontend's mock API. The mock has no personal agent
// profiles and never refuses a delete, so the script answers the delete
// itself with the server's 409:
//   after   the refusal that is left with this change (members' personal agent
//           profiles use the profile and there is no other default)
//   before  the refusal the server sent before it; run it with the frontend
//           source change reverted
// It also gives the two listed profiles plain names.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true npx react-router dev --port 3371
// Usage: node .pr/ohe-4371/capture.mjs [after|before] [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const state = process.argv[2] ?? "after";
const baseUrl = process.argv[3] ?? "http://127.0.0.1:3371";
const output = process.argv[4] ?? ".pr/ohe-4371";
await mkdir(output, { recursive: true });

const refusal =
  state === "before"
    ? "LLM profile 'Team default' is referenced by the personal agent " +
      "profiles of 2 member(s); they must repoint those profiles first."
    : "LLM profile 'Team default' is used by the personal agent profiles of " +
      "2 member(s), and there is no other default LLM profile to move them " +
      "to. Set another LLM profile as the default first.";

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
page.setDefaultTimeout(120000);
await page.addInitScript((detail) => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");

  const listed = {
    profiles: [
      {
        name: "Team default",
        model: "provider/model-a",
        base_url: null,
        api_key_set: true,
      },
      {
        name: "Research",
        model: "provider/model-b",
        base_url: null,
        api_key_set: true,
      },
    ],
    active_profile: "Team default",
  };

  const rewrite = (method, url, text) => {
    const { pathname } = new URL(url, window.location.origin);
    if (!/^\/api\/organizations\/[^/]+\/profiles(\/|$)/.test(pathname)) {
      return text;
    }
    if (method === "GET" && pathname.endsWith("/profiles")) {
      return JSON.stringify(listed);
    }
    if (method === "DELETE") {
      return JSON.stringify({ detail });
    }
    return text;
  };

  const { open } = XMLHttpRequest.prototype;
  XMLHttpRequest.prototype.open = function patchedOpen(method, url, ...rest) {
    this.requestedMethod = String(method).toUpperCase();
    this.requestedUrl = String(url);
    return open.call(this, method, url, ...rest);
  };
  const responseText = Object.getOwnPropertyDescriptor(
    XMLHttpRequest.prototype,
    "responseText",
  );
  Object.defineProperty(XMLHttpRequest.prototype, "responseText", {
    get() {
      const text = responseText.get.call(this);
      if (this.readyState !== XMLHttpRequest.DONE || !text) {
        return text;
      }
      return rewrite(this.requestedMethod, this.requestedUrl ?? "", text);
    },
  });
}, refusal);

try {
  const row = page
    .getByTestId("profile-row")
    .filter({ hasText: "Team default" });
  // A dev server that has just started can need a few loads to serve the page.
  for (let attempt = 1; ; attempt += 1) {
    await page.goto(`${baseUrl}/settings/org-defaults`, {
      waitUntil: "domcontentloaded",
    });
    try {
      await row.waitFor({ timeout: 30000 });
      break;
    } catch (error) {
      if (attempt === 4) throw error;
    }
  }
  await row.getByTestId("profile-menu-trigger").click();
  await page.getByTestId("profile-delete").click();
  await page.getByTestId("delete-profile-confirm").click();

  const toasts = page.getByText(refusal);
  await toasts.first().waitFor();
  // A second, global toast arrives with the first when it is shown at all.
  await page.waitForTimeout(500);
  console.log(`${state}: error toasts shown:`, await toasts.count());
  await page.screenshot({ path: `${output}/${state}-refused-delete.png` });
} finally {
  await browser.close();
}
