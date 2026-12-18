// Evidence capture for OHE-4276: the "All Hands Mode (beta)" switch on Super
// Admin > Instance, and the "All Hands Mode" switch on Settings > Organization
// that shows only while that flag is on.
//
// Runs against the frontend's mock API, whose current organization (Acme Corp)
// is a team organization owned by the mock user. The mock's web-client config
// carries neither service accounts nor the new flag, so the script adds both
// to the config response the page reads: service accounts on, and the Super
// Admin flag as `?allHands=on` or `?allHands=off` says for that page load.
// The mock `PATCH /api/organizations/:orgId` handler only accepts a name
// change, so the script records the request the switch sends rather than the
// mock's reply.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true npx react-router dev --port 3197
// Usage: node .pr/ohe-4276/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-4276";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
// The dev server compiles on the first request, which can take minutes.
page.setDefaultTimeout(300000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");

  // The state survives the app's own navigation within a page load.
  const requested = new URL(location.href).searchParams.get("allHands");
  if (requested) sessionStorage.setItem("allHands", requested);

  // Report the instance flags in the web-client config, as the server does
  // once a Super Admin has set them on the Instance page.
  const { open } = XMLHttpRequest.prototype;
  XMLHttpRequest.prototype.open = function patchedOpen(method, url, ...rest) {
    this.requestedUrl = String(url);
    return open.call(this, method, url, ...rest);
  };
  const responseText = Object.getOwnPropertyDescriptor(
    XMLHttpRequest.prototype,
    "responseText",
  );
  Object.defineProperty(XMLHttpRequest.prototype, "responseText", {
    get() {
      const text = responseText.get.call(this);
      if (
        !this.requestedUrl?.includes("/api/v1/web-client/config") ||
        this.readyState !== XMLHttpRequest.DONE ||
        !text
      ) {
        return text;
      }
      const config = JSON.parse(text);
      config.feature_flags.enable_service_accounts = true;
      config.feature_flags.enable_all_hands_mode =
        sessionStorage.getItem("allHands") === "on";
      return JSON.stringify(config);
    },
  });
});

const updates = [];
page.on("request", (request) => {
  if (
    request.method() === "PATCH" &&
    /\/api\/organizations\/[^/]+$/.test(new URL(request.url()).pathname)
  ) {
    updates.push(
      `PATCH ${new URL(request.url()).pathname} ${request.postData()}`,
    );
  }
});

/** Opens Settings > Organization with the Super Admin flag `on` or `off`. */
const openOrganizationSettings = async (flag) => {
  await page.goto(`${baseUrl}/settings/org?allHands=${flag}`, {
    waitUntil: "domcontentloaded",
  });
  await page.getByTestId("manage-org-screen").waitFor();
  await page.getByTestId("discover-shared-conversations-switch").waitFor({
    state: "attached",
  });
  await page.waitForTimeout(1000);
  return page.getByTestId("all-hands-mode-switch");
};

try {
  // 1. The Super Admin switch.
  await page.goto(`${baseUrl}/super-admin/instance?allHands=off`, {
    waitUntil: "domcontentloaded",
  });
  const instanceSwitch = page.getByTestId(
    "super-admin-instance-enable-all-hands-mode",
  );
  await instanceSwitch.waitFor({ state: "attached" });
  const instanceLabel = instanceSwitch.locator("xpath=ancestor::label");
  await instanceLabel.scrollIntoViewIfNeeded();
  console.log("instance switch:", (await instanceLabel.innerText()).trim());
  console.log(
    "instance switch on by default:",
    await instanceSwitch.isChecked(),
  );
  await page.screenshot({ path: `${output}/01-super-admin-instance.png` });

  // 2. Settings > Organization while the Super Admin flag is off.
  let orgSwitch = await openOrganizationSettings("off");
  console.log(
    "organization:",
    await page.getByTestId("org-name").locator(".truncate").innerText(),
  );
  console.log(
    "flag off: organization switches offered",
    await orgSwitch.count(),
  );
  await page
    .getByTestId("discover-shared-conversations-switch")
    .locator("xpath=ancestor::label")
    .scrollIntoViewIfNeeded();
  await page.screenshot({ path: `${output}/02-organization-flag-off.png` });

  // 3. The same page once the flag is on.
  orgSwitch = await openOrganizationSettings("on");
  await orgSwitch.waitFor({ state: "attached" });
  const orgLabel = orgSwitch.locator("xpath=ancestor::label");
  await orgLabel.scrollIntoViewIfNeeded();
  console.log(
    "flag on: organization switches offered",
    await orgSwitch.count(),
  );
  console.log(
    "organization switch on by default:",
    await orgSwitch.isChecked(),
  );
  await page.screenshot({ path: `${output}/03-organization-flag-on.png` });

  await orgLabel.click();
  await page.waitForTimeout(1500);
  console.log("request sent when turned on:", updates);
} finally {
  await browser.close();
}
