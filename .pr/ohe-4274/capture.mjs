// Evidence capture for OHE-4274: proxy delivery on Settings > Secrets.
//
// Runs against the frontend's mock API. The proxy option is offered only on a
// deployment that runs the secret proxy, and the mock's web-client config does
// not carry that flag, so the script adds it to the config response the page
// reads. It also marks one of the mock's secrets as proxy-delivered, as the
// secrets API reports one, so the list shows the badge.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true npx react-router dev --port 3197
// Usage: node .pr/ohe-4274/capture.mjs [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const baseUrl = process.argv[2] ?? "http://127.0.0.1:3197";
const output = process.argv[3] ?? ".pr/ohe-4274";
await mkdir(output, { recursive: true });

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
page.setDefaultTimeout(120000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");

  const rewrite = (url, text) => {
    if (url.includes("/api/v1/web-client/config")) {
      const config = JSON.parse(text);
      config.feature_flags.enable_secret_proxy = true;
      return JSON.stringify(config);
    }
    if (url.includes("/api/v1/secrets/search")) {
      const page = JSON.parse(text);
      page.items = page.items.map((secret) =>
        secret.name === "OpenAI_API_Key"
          ? { ...secret, delivery: "proxy", proxy_hosts: ["api.openai.com"] }
          : secret,
      );
      return JSON.stringify(page);
    }
    return text;
  };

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
      if (this.readyState !== XMLHttpRequest.DONE || !text) {
        return text;
      }
      return rewrite(this.requestedUrl ?? "", text);
    },
  });
});

try {
  await page.goto(`${baseUrl}/settings/secrets`, {
    waitUntil: "domcontentloaded",
  });
  await page.getByTestId("secret-proxy-badge").waitFor();
  console.log(
    "secrets listed:",
    await page.getByTestId("secret-item").allInnerTexts(),
  );
  await page.screenshot({ path: `${output}/secrets-list.png` });

  await page.getByTestId("add-secret-button").click();
  const form = page.getByTestId("add-secret-form");
  await form.getByTestId("name-input").fill("INTERNAL_API_TOKEN");
  await form.getByTestId("value-input").fill("example-value");
  await form.getByTestId("description-input").fill("Internal API");
  await form.getByTestId("proxy-delivery-checkbox").check();
  await form
    .getByTestId("proxy-hosts-input")
    .fill("api.internal.example.com, *.example.org");
  await form.getByTestId("submit-button").scrollIntoViewIfNeeded();
  await page.screenshot({ path: `${output}/secret-form-proxy.png` });
  console.log("proxy option offered:", true);
} finally {
  await browser.close();
}
