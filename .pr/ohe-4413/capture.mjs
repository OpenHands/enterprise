// Evidence capture for OHE-4413: the changes to an automation, as the
// automation service reports them, in the organization Audit Log.
//
// Runs against the frontend's mock API, which serves sample audit events and
// reports the audit log as turned on when VITE_MOCK_AUDIT_LOG is set. The
// samples include an edit by a person and a disable by the service itself.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true VITE_MOCK_AUDIT_LOG=true npx react-router dev --port 3197
// Usage: node .pr/ohe-4413/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-4413";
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
  // The Automations category: each action has a label, an edit lists the
  // fields that changed, and a change that no person made shows `System`.
  await page.goto(`${baseUrl}/settings/audit-log?category=automation`, {
    waitUntil: "domcontentloaded",
  });
  await page.getByTestId("audit-event-row").first().waitFor();
  await page.waitForLoadState("networkidle");
  await page.screenshot({ path: `${output}/org-automation-events.png` });
} finally {
  await browser.close();
}
