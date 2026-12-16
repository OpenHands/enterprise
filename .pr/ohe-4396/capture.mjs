// Evidence capture for OHE-4396: the filters of the organization Audit Log
// and of the Super Admin Audit Log.
//
// Runs against the frontend's mock API, which serves sample audit events,
// applies the filters of the real API, and reports the audit log as turned on
// when VITE_MOCK_AUDIT_LOG is set. Each page is opened by its address, which
// is where the filters live.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true VITE_MOCK_AUDIT_LOG=true npx react-router dev --port 3197
// Usage: node .pr/ohe-4396/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-4396";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
// The dev server compiles on the first request, which can take minutes.
page.setDefaultTimeout(300000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");
});

/** Opens `path`, waits for `testId` to show, and saves the page as `name`. */
async function capture(path, testId, name) {
  await page.goto(`${baseUrl}${path}`, { waitUntil: "domcontentloaded" });
  await page.getByTestId(testId).first().waitFor();
  await page.waitForLoadState("networkidle");
  await page.screenshot({ path: `${output}/${name}.png` });
}

try {
  // Two days of secret events whose actor or target contains "token".
  await capture(
    "/settings/audit-log?from=2026-11-30&to=2026-12-01&category=secret&search=token",
    "audit-event-row",
    "org-filters",
  );
  // The history of one secret, as "View history" will link to it.
  await capture(
    "/settings/audit-log?target_type=org_secret&target_id=STRIPE_KEY",
    "audit-event-row",
    "org-target",
  );
  await capture(
    "/settings/audit-log?category=secret&outcome=denied&search=stripe",
    "audit-log-no-match",
    "org-no-match",
  );
  // One organization's secret events on the Super Admin page.
  await capture(
    "/super-admin/audit-log?org_id=3&category=secret&outcome=success",
    "audit-event-row",
    "super-admin-filters",
  );
} finally {
  await browser.close();
}
