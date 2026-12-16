// Evidence capture for OHE-4408: the Super Admin Audit Log page, with the
// Organization column, and its "Instance-wide only" quick view.
//
// Runs against the frontend's mock API, which serves sample audit events for
// three organizations and for the instance, and reports the audit log as
// turned on when VITE_MOCK_AUDIT_LOG is set.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true VITE_MOCK_AUDIT_LOG=true npx react-router dev --port 3197
// Usage: node .pr/ohe-4408/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-4408";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
// The dev server compiles on the first request, which can take minutes.
page.setDefaultTimeout(300000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");
});

try {
  await page.goto(`${baseUrl}/super-admin/audit-log`, {
    waitUntil: "domcontentloaded",
  });
  // The first two sample events are instance-wide.
  await page.getByTestId("audit-event-instance").nth(1).waitFor();
  await page.screenshot({ path: `${output}/audit-log.png` });

  await page.getByTestId("super-admin-audit-log-view-instance").click();
  await page.waitForFunction(
    () =>
      document.querySelectorAll('[data-testid="audit-event-row"]').length === 2,
  );
  await page.screenshot({ path: `${output}/instance-only.png` });
} finally {
  await browser.close();
}
