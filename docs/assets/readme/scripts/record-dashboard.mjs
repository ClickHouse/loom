// Re-record the dashboard walkthrough in docs/assets/readme/dashboard.gif.
//
// Point it at a Loom server built from this checkout (the dashboard the README
// shows), already seeded: a memory namespace with a lesson linked to a function
// and flagged changed, an indexed repository the signed-in user has joined, and
// a document the library can cite. This script only drives the page.
//
//   node docs/assets/readme/scripts/record-dashboard.mjs
//
// LOOM_BASE_URL          default http://127.0.0.1:7790
// LOOM_DEMO_MEMORY_KEY   default billing/fetch-page-retries
// LOOM_DEMO_REPO         default acme/billing
// LOOM_DEMO_CODE_QUERY   default fetch_page
// LOOM_DEMO_DOC_QUERY    default second approver
//
// Uses the Playwright already installed for the frontend tests, and ffmpeg.

import { spawnSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../../../..");
const { chromium } = createRequire(path.join(root, "frontend/package.json"))("playwright");

const base = process.env.LOOM_BASE_URL ?? "http://127.0.0.1:7790";
const memoryKey = process.env.LOOM_DEMO_MEMORY_KEY ?? "billing/fetch-page-retries";
const repoName = process.env.LOOM_DEMO_REPO ?? "acme/billing";
const codeQuery = process.env.LOOM_DEMO_CODE_QUERY ?? "fetch_page";
const docQuery = process.env.LOOM_DEMO_DOC_QUERY ?? "second approver";
const gif = path.join(root, "docs/assets/readme/dashboard.gif");

const WIDTH = 1120;
const HEIGHT = 700;

const browser = await chromium.launch({ headless: true });
const videoDir = mkdtempSync(path.join(tmpdir(), "loom-dashboard-"));
const context = await browser.newContext({
  viewport: { width: WIDTH, height: HEIGHT },
  recordVideo: { dir: videoDir, size: { width: WIDTH, height: HEIGHT } },
});
const page = await context.newPage();
page.setDefaultTimeout(15000);

await page.addInitScript(() => {
  const paint = () => {
    if (document.getElementById("loom-rec-cursor")) return;
    const cursor = document.createElement("div");
    cursor.id = "loom-rec-cursor";
    cursor.style.cssText = [
      "position:fixed",
      "z-index:2147483647",
      "width:14px",
      "height:14px",
      "margin:-2px 0 0 -2px",
      "border-radius:50%",
      "background:#e8f25a",
      "box-shadow:0 0 0 2px #161616",
      "pointer-events:none",
      "left:0",
      "top:0",
    ].join(";");
    document.documentElement.appendChild(cursor);
    window.addEventListener(
      "mousemove",
      (event) => {
        cursor.style.left = `${event.clientX}px`;
        cursor.style.top = `${event.clientY}px`;
      },
      true,
    );
  };
  paint();
  document.addEventListener("DOMContentLoaded", paint);
});

async function moveTo(locator) {
  const box = await locator.boundingBox();
  if (!box) throw new Error("nothing to point at");
  await page.mouse.move(box.x + box.width / 2, box.y + Math.min(box.height / 2, 18), { steps: 18 });
}

async function point(locator) {
  await moveTo(locator);
  await locator.click();
}

async function nav(name) {
  await point(page.getByRole("link", { name, exact: true }));
}

const started = Date.now();
const mark = (label) => console.log(`${((Date.now() - started) / 1000).toFixed(1)}s ${label}`);

await page.goto(`${base}/memories?namespace=local`, { waitUntil: "networkidle" });
await page.getByRole("button", { name: "Dismiss for this session" }).click({ timeout: 3000 }).catch(() => {});
await page.getByRole("heading", { name: "Memories", exact: true }).waitFor();
mark("memories");
await page.waitForTimeout(1600);

const lesson = page.getByText(memoryKey, { exact: true }).first();
await point(lesson);
await page.getByText(/Code changed since/).waitFor();
mark("lesson");
await page.waitForTimeout(3400);
await page.keyboard.press("Escape");
await page.waitForTimeout(400);

await nav("Repositories");
await page.getByRole("heading", { name: "Repositories", exact: true }).waitFor();
mark("repositories");
await page.waitForTimeout(500);
await point(page.getByRole("button", { name: "Open", exact: true }));
await page.getByRole("tab", { name: "Explore" }).or(page.getByText("Explore", { exact: true })).first().waitFor();
await page.waitForTimeout(500);
await point(page.getByText("Explore", { exact: true }));
await page.waitForTimeout(300);
mark("explore");

const codeBox = page.getByPlaceholder("Search code:");
await moveTo(codeBox);
await codeBox.click();
await codeBox.pressSequentially(codeQuery, { delay: 55 });
await page.waitForTimeout(250);
await point(page.getByRole("button", { name: "Search", exact: true }));
await page.getByText(`${codeQuery}`, { exact: false }).first().waitFor();
await page.getByText(/billing\.py/).first().waitFor();
mark("code search");
await page.waitForTimeout(2600);

await nav("Library");
await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
await page.waitForTimeout(400);
await point(page.getByRole("button", { name: "Find a passage" }));
const docBox = page.getByPlaceholder("What the passage says or names");
await docBox.waitFor();
await moveTo(docBox);
await docBox.click();
await docBox.pressSequentially(docQuery, { delay: 40 });
await page.waitForTimeout(200);
await point(page.getByRole("button", { name: "Find", exact: true }));
const passage = page.getByText(/second approver/).last();
await passage.waitFor();
await passage.scrollIntoViewIfNeeded();
mark("doc search");
await page.waitForTimeout(2400);

const video = page.video();
await context.close();
await browser.close();
const webm = await video.path();
mark("recorded");

const encoded = spawnSync(
  "ffmpeg",
  [
    "-y",
    "-ss",
    "0.6",
    "-i",
    webm,
    "-vf",
    "fps=8,scale=960:-1:flags=lanczos,split[s0][s1];[s0]palettegen=stats_mode=diff:max_colors=64[p];[s1][p]paletteuse=dither=none",
    "-loop",
    "0",
    gif,
  ],
  { stdio: "inherit" },
);
if (encoded.status !== 0) process.exit(encoded.status ?? 1);
console.log(gif);
