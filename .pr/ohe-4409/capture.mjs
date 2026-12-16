// Evidence capture for OHE-4409: instance admin events on the Audit Log
// settings page.
//
// Runs against the frontend's mock API, which serves sample audit events,
// among them what a Super Admin did to the organization: a changed status, an
// added member, a suspended membership and a sign-up link. It reports the
// audit log as turned on when VITE_MOCK_AUDIT_LOG is set.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true VITE_MOCK_AUDIT_LOG=true npx react-router dev --port 3197
// Usage: node .pr/ohe-4409/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-4409";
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
  // The row of the sign-up link: the last of the four sample events for what
  // a Super Admin did to the organization.
  const signUpLink = page
    .getByTestId("audit-event-row")
    .filter({ hasText: "Created sign-up link" })
    .first();
  await signUpLink.waitFor();
  await signUpLink.scrollIntoViewIfNeeded();
  await page.screenshot({ path: `${output}/audit-log.png` });
} finally {
  await browser.close();
}
