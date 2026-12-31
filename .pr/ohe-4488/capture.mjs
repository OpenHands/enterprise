// Evidence capture for OHE-4488: Super Admin > Instance Settings no longer
// has the "Enable Service Accounts", "Enable Agent Profiles" and "Enable
// Organization MCP Servers" switches.
//
// Runs against the frontend's mock API. The same script captures the page
// before the change (a dev server started from a checkout of main) and after
// it (a dev server started from this branch).
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true npx react-router dev --port 3198
// Usage: node .pr/ohe-4488/capture.mjs [baseUrl] [outputFile]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
import { dirname } from "node:path";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3198";
const output = process.argv[3] ?? ".pr/ohe-4488/02-after.png";
await mkdir(dirname(output), { recursive: true });

const SWITCHES = [
  "super-admin-instance-enable-service-accounts",
  "super-admin-instance-enable-agent-profiles",
  "super-admin-instance-enable-org-mcp-servers",
];

const browser = await chromium.launch({ headless: true });
// Tall enough to show every section of the page in one screenshot.
const page = await browser.newPage({ viewport: { width: 1280, height: 2200 } });
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");
});

/**
 * Opens Instance Settings and waits for its last control. The dev server
 * compiles on the first request, which can stall that load, so it is retried.
 */
const openInstanceSettings = async () => {
  for (let attempt = 1; ; attempt += 1) {
    try {
      await page.goto(`${baseUrl}/super-admin/instance`, {
        waitUntil: "domcontentloaded",
        timeout: 120000,
      });
      await page
        .getByTestId("instance-resolver-label")
        .waitFor({ timeout: 60000 });
      return;
    } catch (error) {
      if (attempt === 5) throw error;
    }
  }
};

try {
  await openInstanceSettings();
  await page.waitForTimeout(500);

  for (const testId of SWITCHES) {
    console.log(`${testId}:`, await page.getByTestId(testId).count());
  }
  await page.screenshot({ path: output });
} finally {
  await browser.close();
}
