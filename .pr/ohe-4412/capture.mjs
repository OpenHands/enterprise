// Evidence capture for OHE-4412: "Created by", "Last changed" and "View
// history" on the organization secrets of the Secrets page, and the history of
// one secret on the Audit Log page with its summary line.
//
// Runs against the frontend's mock API. With VITE_MOCK_AUDIT_LOG set it reports
// the audit log as turned on, serves sample audit events and lists the
// organization secrets those events name, plus one they do not (SENTRY_DSN).
// The mock history is every event under the secret's names; the real API also
// leaves out an earlier secret that had one of them.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true VITE_MOCK_AUDIT_LOG=true npx react-router dev --port 3197
// Usage: node .pr/ohe-4412/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-4412";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const context = await browser.newContext({
  viewport: { width: 1440, height: 900 },
});
// The dev server compiles on the first request, which can take minutes.
context.setDefaultTimeout(300000);
await context.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");
});

/**
 * Opens the address of a "View history" link, waits for the summary line and
 * the events of the secret, and saves the page as `name`.
 */
async function captureHistory(href, name) {
  const page = await context.newPage();
  await page.goto(`${baseUrl}${href}`, { waitUntil: "domcontentloaded" });
  await page.getByTestId("audit-log-secret-summary").waitFor();
  await page.getByTestId("audit-event-row").first().waitFor();
  await page.waitForLoadState("networkidle");
  await page.screenshot({ path: `${output}/${name}.png` });
  await page.close();
}

try {
  // The organization secrets with who created each and who changed it last.
  const page = await context.newPage();
  await page.goto(`${baseUrl}/settings/secrets`, {
    waitUntil: "domcontentloaded",
  });
  const section = page.getByTestId("org-secrets-section");
  await section.getByText("bob@acme.org").first().waitFor();
  await page.screenshot({
    path: `${output}/secrets-created-by-last-changed.png`,
  });
  const historyOf = (secret) =>
    section
      .getByTestId("secret-item")
      .filter({ hasText: secret })
      .getByTestId("view-secret-history-link")
      .getAttribute("href");
  // A history whose creation is in the log and whose value was never replaced.
  await captureHistory(
    await historyOf("STRIPE_KEY"),
    "secret-history-created-by",
  );
  // A history with no creation in the log and a replaced value.
  await captureHistory(
    await historyOf("OPENAI_API_KEY"),
    "secret-history-value-replaced",
  );
} finally {
  await browser.close();
}
