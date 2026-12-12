// Evidence capture for OHE-4397: the event detail drawer of the Audit Log
// settings page and the no-access state a Member sees.
//
// Runs against the frontend's mock API, which serves sample audit events and
// reports the audit log as turned on when VITE_MOCK_AUDIT_LOG is set. The mock
// user is an Owner of Acme Corp and a Member of Beta LLC (org 3).
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true VITE_MOCK_AUDIT_LOG=true npx react-router dev --port 3197
// Usage: node .pr/ohe-4397/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-4397";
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
  // The second sample event is an edit: a rename and a description change.
  await page.getByTestId("audit-event-row").nth(1).click();
  await page.getByTestId("audit-event-drawer").waitFor();
  await page.screenshot({ path: `${output}/drawer.png` });

  await page.goto(`${baseUrl}/settings/audit-log?org=3`, {
    waitUntil: "domcontentloaded",
  });
  await page.getByTestId("audit-log-no-access").waitFor();
  await page.screenshot({ path: `${output}/no-access.png` });
} finally {
  await browser.close();
}
