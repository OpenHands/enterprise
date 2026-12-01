// Evidence capture for OHE-3843: the "All Hands Mode" switch on
// Settings > Organization.
//
// Runs against the frontend's mock API, whose current organization (Acme Corp)
// is a team organization owned by the mock user. The switch is offered only
// while service accounts are turned on for the instance, and the mock's
// web-client config does not carry that flag, so the script adds it to the
// config response the page reads. The mock
// `PATCH /api/organizations/:orgId` handler only accepts a name change, so the
// script records the request the switch sends rather than the mock's reply.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true npx react-router dev --port 3197
// Usage: node .pr/all-hands-mode/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/all-hands-mode";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
page.setDefaultTimeout(30000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");

  // Turn service accounts on in the web-client config, as a Super Admin does
  // on the Instance page of a real installation.
  const { open } = XMLHttpRequest.prototype;
  XMLHttpRequest.prototype.open = function patchedOpen(method, url, ...rest) {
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
      if (
        !this.requestedUrl?.includes("/api/v1/web-client/config") ||
        this.readyState !== XMLHttpRequest.DONE ||
        !text
      ) {
        return text;
      }
      const config = JSON.parse(text);
      config.feature_flags.enable_service_accounts = true;
      return JSON.stringify(config);
    },
  });
});

const updates = [];
page.on("request", (request) => {
  if (
    request.method() === "PATCH" &&
    /\/api\/organizations\/[^/]+$/.test(new URL(request.url()).pathname)
  ) {
    updates.push(
      `PATCH ${new URL(request.url()).pathname} ${request.postData()}`,
    );
  }
});

try {
  await page.goto(`${baseUrl}/settings/org`, {
    waitUntil: "domcontentloaded",
  });
  await page.getByTestId("manage-org-screen").waitFor();
  const input = page.getByTestId("all-hands-mode-switch");
  await input.waitFor({ state: "attached" });
  const label = input.locator("xpath=ancestor::label");
  await label.scrollIntoViewIfNeeded();
  console.log(
    "organization:",
    await page.getByTestId("org-name").locator(".truncate").innerText(),
  );
  console.log("switch:", (await label.innerText()).trim());
  console.log("on by default:", await input.isChecked());
  await page.screenshot({ path: `${output}/settings-organization.png` });

  await label.click();
  await page.waitForTimeout(1500);
  console.log("request sent when turned off:", updates);
} finally {
  await browser.close();
}
