// Evidence capture for OHE-4398: the retention the Audit Log page states and
// the field a Super Admin sets it with on Instance Settings.
//
// Runs against the frontend's mock API, which serves sample audit events,
// reports the audit log as turned on when VITE_MOCK_AUDIT_LOG is set, and
// answers a retention of 365 days.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true VITE_MOCK_AUDIT_LOG=true npx react-router dev --port 3198
// Usage: node .pr/ohe-4398/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3198";
const output = process.argv[3] ?? ".pr/ohe-4398";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
// The dev server compiles on the first request, which can take minutes.
page.setDefaultTimeout(300000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");
});

try {
  await page.goto(`${baseUrl}/settings/audit-log`, {
    waitUntil: "domcontentloaded",
  });
  await page.getByTestId("audit-event-row").first().waitFor();
  await page.getByTestId("audit-log-retention").waitFor();
  await page.screenshot({ path: `${output}/audit-log.png` });

  await page.goto(`${baseUrl}/super-admin/instance`, {
    waitUntil: "domcontentloaded",
  });
  // A changed value, so the Save button shows enabled.
  await page.getByTestId("instance-audit-log-retention-days").fill("90");
  await page
    .getByTestId("instance-audit-log-retention-submit")
    .scrollIntoViewIfNeeded();
  await page.screenshot({ path: `${output}/retention-setting.png` });
} finally {
  await browser.close();
}
