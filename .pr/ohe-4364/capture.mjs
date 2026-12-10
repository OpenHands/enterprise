// Evidence capture for OHE-4364: returning to the Slack link callback from the
// login page.
//
// Runs against the frontend's mock API, where the visitor is signed in. It
// opens the login page the way the backend redirects to it when
// /slack/link-callback sees no session, then records which documents the
// browser asks the server for and what the visitor ends up looking at.
//
// The mock dev server has no backend, so the script answers
// /slack/link-callback itself, with the page the backend renders once the
// account is linked (_html_response in server/routes/integration/slack.py).
// The picture taken with the fix therefore shows where the browser goes, not a
// real link being stored.
//
// Requires the mock dev server, started from frontend/:
//   VITE_DO_NOT_TRACK=1 VITE_MOCK_API=true VITE_MOCK_SAAS=true npx react-router dev --port 3264
// Usage: node .pr/ohe-4364/capture.mjs <fileName> [baseUrl] [outputDir]
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";

// Playwright is installed with the frontend's dependencies.
const require = createRequire(
  new URL("../../frontend/package.json", import.meta.url),
);
const { chromium } = require("@playwright/test");

const fileName = process.argv[2] ?? "link-callback.png";
const baseUrl = process.argv[3] ?? "http://127.0.0.1:3264";
const output = process.argv[4] ?? ".pr/ohe-4364";
await mkdir(output, { recursive: true });

const linkCallback = "/slack/link-callback?state=demo-state";
const linkedPage =
  "<style>body{background:#0d0f11;color:#ecedee;font-family:sans-serif;display:flex;justify-content:center;align-items:center;}</style>" +
  '<div style="box-sizing:border-box;border:1px solid #454545;padding:24px;width:384px;background:#24272e;border-radius:0.75rem;text-align:center;">' +
  '<h1 style="font-size:24px;">OpenHands Authentication Successful!</h1>' +
  "<p>It is now safe to close this tab.</p>" +
  "<div>";

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
page.setDefaultTimeout(180000);
await page.addInitScript(() => {
  localStorage.setItem("analytics-consent", "false");
  localStorage.setItem("openhands-telemetry-consent", "denied");
});

const documents = [];
page.on("request", (request) => {
  if (request.resourceType() === "document") {
    const { pathname, search } = new URL(request.url());
    documents.push(`${pathname}${search}`);
  }
});
await page.route("**/slack/link-callback**", (route) =>
  route.request().resourceType() === "document"
    ? route.fulfill({ contentType: "text/html", body: linkedPage })
    : route.continue(),
);

try {
  // The first load compiles the app; do it before the run that is recorded.
  await page.goto(`${baseUrl}/login`, { waitUntil: "load" });
  await page.waitForURL((url) => url.pathname !== "/login", {
    waitUntil: "commit",
  });
  documents.length = 0;

  await page.goto(
    `${baseUrl}/login?returnTo=${encodeURIComponent(linkCallback)}`,
    { waitUntil: "domcontentloaded" },
  );
  await page.waitForURL((url) => url.pathname === "/slack/link-callback", {
    waitUntil: "commit",
  });
  await page
    .getByRole("heading", {
      name: /404 Not Found|OpenHands Authentication Successful!/,
    })
    .waitFor();

  console.log("address bar:", page.url().replace(baseUrl, ""));
  console.log("documents requested:", documents);
  console.log("heading:", await page.getByRole("heading").first().innerText());
  await page.screenshot({ path: `${output}/${fileName}` });
} finally {
  await browser.close();
}
