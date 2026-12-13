// Evidence capture for OHE-4402: the request ID in the event detail drawer of
// the Audit Log settings page.
//
// Runs against the frontend's mock API, which serves sample audit events and
// reports the audit log as turned on when VITE_MOCK_AUDIT_LOG is set.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true VITE_MOCK_AUDIT_LOG=true npx react-router dev --port 3198
// Usage: node .pr/ohe-4402/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3198";
const output = process.argv[3] ?? ".pr/ohe-4402";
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
} finally {
  await browser.close();
}
