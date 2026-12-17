// Evidence capture for OHE-4356: the "OpenHands Resolver Label" field on
// Super Admin > Instance Settings.
//
// Runs against the frontend's mock API, which answers
// GET /api/admin/resolver-label with the default label and no deployment
// label. For the third screenshot the script rewrites that response, as the
// server answers once OH_RESOLVER_LABEL is set and a Super Admin has saved
// another label: `?saved=<label>&env=<label>` on the page URL.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true npx react-router dev --port 3198
// Usage: node .pr/ohe-4356/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3198";
const output = process.argv[3] ?? ".pr/ohe-4356";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
// The dev server compiles on the first request, which can take minutes.
page.setDefaultTimeout(300000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");

  // The state survives the app's own navigation within a page load.
  const params = new URL(location.href).searchParams;
  if (params.get("env")) {
    sessionStorage.setItem("resolverLabelEnv", params.get("env"));
    sessionStorage.setItem("resolverLabelSaved", params.get("saved"));
  }

  // Report the label the deployment sets, as the server does when
  // OH_RESOLVER_LABEL is set.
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
      const env = sessionStorage.getItem("resolverLabelEnv");
      if (
        !env ||
        !this.requestedUrl?.includes("/api/admin/resolver-label") ||
        this.readyState !== XMLHttpRequest.DONE ||
        !text
      ) {
        return text;
      }
      return JSON.stringify({
        resolver_label: sessionStorage.getItem("resolverLabelSaved"),
        env_resolver_label: env,
      });
    },
  });
});

/** Opens Instance Settings and scrolls the resolver label field into view. */
const openResolverLabel = async (query = "") => {
  await page.goto(`${baseUrl}/super-admin/instance${query}`, {
    waitUntil: "domcontentloaded",
  });
  const form = page.getByTestId("instance-resolver-label");
  await form.waitFor();
  await form.scrollIntoViewIfNeeded();
  await page.waitForTimeout(500);
  return page.getByTestId("instance-resolver-label-input");
};

try {
  // 1. The label in use on a new install.
  let field = await openResolverLabel();
  console.log("label in use:", await field.inputValue());
  await page.screenshot({ path: `${output}/01-resolver-label.png` });

  // 2. A label a provider would reject cannot be saved.
  await field.fill("oh agent");
  console.log(
    "save offered for an invalid label:",
    await page.getByTestId("instance-resolver-label-submit").isEnabled(),
  );
  await page.screenshot({ path: `${output}/02-invalid-label.png` });

  // 3. The deployment sets a label and a Super Admin has saved another.
  field = await openResolverLabel("?saved=oh-agent&env=openhands");
  console.log("label in use:", await field.inputValue());
  console.log(
    "notice:",
    await page.getByTestId("instance-resolver-label-env-notice").innerText(),
  );
  await page.screenshot({ path: `${output}/03-deployment-label.png` });
} finally {
  await browser.close();
}
