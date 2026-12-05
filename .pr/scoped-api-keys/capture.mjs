// Evidence capture for OHE-4326: access levels on Settings > API Keys.
//
// Runs against the frontend's mock API, whose current organization (Acme Corp)
// is a team organization owned by the mock user, so the dialog offers the
// organization levels as well. The mock `POST /api/keys` handler stores the
// level it is sent, so the script also records the request the dialog sends.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true npx react-router dev --port 3210
// Usage: node .pr/scoped-api-keys/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3210";
const output = process.argv[3] ?? ".pr/scoped-api-keys";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
page.setDefaultTimeout(30000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");
});

const created = [];
page.on("request", (request) => {
  if (
    request.method() === "POST" &&
    new URL(request.url()).pathname === "/api/keys"
  ) {
    created.push(`POST /api/keys ${request.postData()}`);
  }
});

try {
  await page.goto(`${baseUrl}/settings/api-keys`, {
    waitUntil: "domcontentloaded",
  });
  await page.getByRole("columnheader", { name: "Access level" }).waitFor();
  await page.screenshot({ path: `${output}/api-keys-list.png` });

  await page.getByRole("button", { name: "Create API Key" }).click();
  const dialog = page.getByTestId("create-api-key-modal");
  await dialog.waitFor();
  await page.getByTestId("api-key-name-input").fill("grafana-dashboard");
  await page.getByTestId("api-key-access-level-read_only").check();
  const create = page.getByRole("button", { name: "Create", exact: true });
  // Waits until the button is enabled, without clicking it.
  await create.click({ trial: true });
  // Let the button finish its transition out of the disabled style.
  await page.waitForTimeout(500);
  await page.screenshot({ path: `${output}/create-api-key-dialog.png` });

  // The rest of the form, below the access levels.
  await page.getByTestId("api-key-expires-at-input").scrollIntoViewIfNeeded();
  await page.screenshot({ path: `${output}/create-api-key-dialog-rest.png` });

  await create.click();
  await page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      new URL(response.url()).pathname === "/api/keys",
  );
  console.log(created.join("\n"));
} finally {
  await browser.close();
}
