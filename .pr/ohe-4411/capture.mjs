// Evidence capture for OHE-4411: the Export menu of the organization Audit Log
// and of the Super Admin Audit Log, and an export as it shows in the list.
//
// Runs against the frontend's mock API, which serves sample audit events and
// reports the audit log as turned on when VITE_MOCK_AUDIT_LOG is set. The mock
// API has no export route, so the menu is shown and no file is downloaded.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true VITE_MOCK_AUDIT_LOG=true npx react-router dev --port 3197
// Usage: node .pr/ohe-4411/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-4411";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
// The dev server compiles on the first request, which can take minutes.
page.setDefaultTimeout(300000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");
});

/**
 * Opens `path`, waits for an event to show, opens the Export menu when
 * `withMenu` is set, and saves the page as `name`.
 */
async function capture(path, name, { withMenu = false } = {}) {
  await page.goto(`${baseUrl}${path}`, { waitUntil: "domcontentloaded" });
  await page.getByTestId("audit-event-row").first().waitFor();
  await page.waitForLoadState("networkidle");
  if (withMenu) {
    await page.getByTestId("audit-log-export").click();
    await page.getByTestId("audit-log-export-menu").waitFor();
  }
  await page.screenshot({ path: `${output}/${name}.png` });
}

try {
  // The menu over a filtered list: the file gets the events of these filters.
  await capture(
    "/settings/audit-log?category=secret&search=stripe",
    "org-export-menu",
    { withMenu: true },
  );
  // The exports themselves, each with its format and filters.
  await capture("/settings/audit-log?category=audit_log", "org-export-events");
  // The same menu on the Super Admin page, over one organization's events.
  await capture(
    "/super-admin/audit-log?org_id=3&category=secret",
    "super-admin-export-menu",
    { withMenu: true },
  );
} finally {
  await browser.close();
}
