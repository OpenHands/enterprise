// Evidence capture for OHE-4416: the authentication method of a personal MCP
// server on Settings > MCP.
//
// Runs against the frontend's mock API and opens the "Add Server" form on an
// SHTTP server:
//   after   the four methods, then the fields of Bearer token, Header and OAuth
//   before  the form as it was; run it with the frontend source change reverted
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true npx react-router dev --port 3416
// Usage: node .pr/ohe-4416/capture.mjs [after|before] [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const state = process.argv[2] ?? "after";
const baseUrl = process.argv[3] ?? "http://127.0.0.1:3416";
const output = process.argv[4] ?? ".pr/ohe-4416";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
page.setDefaultTimeout(120000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");
});

const modal = page.getByTestId("add-mcp-server-modal");

/** Pick an option of one of the form's dropdowns. */
const choose = async (testId, label) => {
  await modal.getByTestId(testId).click();
  await page.getByRole("option", { name: label, exact: true }).click();
  // Let the option list finish closing before a picture is taken.
  await page.waitForTimeout(500);
};

try {
  // A dev server that has just started can need a few loads to serve the page.
  for (let attempt = 1; ; attempt += 1) {
    await page.goto(`${baseUrl}/settings/mcp`, {
      waitUntil: "domcontentloaded",
    });
    try {
      await page.getByTestId("mcp-settings-screen").waitFor({ timeout: 30000 });
      break;
    } catch (error) {
      if (attempt === 4) throw error;
    }
  }

  await page.getByRole("button", { name: "Add Server", exact: true }).click();
  await choose("server-type-dropdown", "SHTTP");
  await modal.getByTestId("name-input").fill("slack-oauth");
  await modal.getByTestId("url-input").fill("https://mcp.slack.com/mcp");

  if (state === "before") {
    await modal.screenshot({ path: `${output}/before-add-server.png` });
  } else {
    // The open option list is drawn outside the form, so this picture is cut
    // from the page around the form.
    await modal.getByTestId("auth-mode-dropdown").click();
    await page.getByRole("option", { name: "OAuth", exact: true }).waitFor();
    await page.waitForTimeout(500);
    const box = await modal.boundingBox();
    await page.screenshot({
      path: `${output}/after-methods.png`,
      clip: {
        x: box.x - 16,
        y: box.y - 16,
        width: box.width + 32,
        height: box.height + 32,
      },
    });
    await page
      .getByRole("option", { name: "Bearer token", exact: true })
      .click();
    await page.waitForTimeout(500);
    await modal.screenshot({ path: `${output}/after-bearer.png` });

    await choose("auth-mode-dropdown", "Header");
    await modal.getByTestId("headers-input").fill("X-API-Key=example-key");
    await modal.screenshot({ path: `${output}/after-header.png` });

    await choose("auth-mode-dropdown", "OAuth");
    await modal.screenshot({ path: `${output}/after-oauth.png` });
  }
} finally {
  await browser.close();
}
