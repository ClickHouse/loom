// Re-capture the three dashboard shots other docs pages embed:
//   docs/assets/screenshots/code-callers.webp
//   docs/assets/screenshots/memory-linked-code.webp
//   docs/assets/screenshots/document-search.webp
//
// Point it at a Loom server built from this checkout, already seeded the way
// record-dashboard.mjs expects: a lesson linked to a function and flagged
// changed, an indexed repository the signed-in user has joined, and a
// document the library can cite. This script only drives the page.
//
//   node docs/assets/readme/scripts/capture-screenshots.mjs
//
// LOOM_BASE_URL         default http://127.0.0.1:7790
// LOOM_DEMO_MEMORY_KEY  default billing/fetch-page-retries
// LOOM_DEMO_REPO        default acme/billing
// LOOM_DEMO_CODE_QUERY  default fetch_page
// LOOM_DEMO_DOC_QUERY   default second approver
//
// Uses the Playwright already installed for the frontend tests.

import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import path from "node:path";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../../../..");
const { chromium } = createRequire(path.join(root, "frontend/package.json"))("playwright");

const base = process.env.LOOM_BASE_URL ?? "http://127.0.0.1:7790";
const memoryKey = process.env.LOOM_DEMO_MEMORY_KEY ?? "billing/fetch-page-retries";
const repoName = process.env.LOOM_DEMO_REPO ?? "acme/billing";
const codeQuery = process.env.LOOM_DEMO_CODE_QUERY ?? "fetch_page";
const docQuery = process.env.LOOM_DEMO_DOC_QUERY ?? "second approver";
const outDir = path.join(root, "docs/assets/screenshots");
console.log(`${base} ${repoName} ${memoryKey}`);

const browser = await chromium.launch({ headless: true });
const context = await browser.newContext({
  viewport: { width: 1440, height: 900 },
  deviceScaleFactor: 1,
  colorScheme: "dark",
});
const page = await context.newPage();
page.setDefaultTimeout(20000);

async function dismiss() {
  await page
    .getByRole("button", { name: "Dismiss for this session" })
    .click({ timeout: 3000 })
    .catch(() => {});
}

async function webp(name) {
  const png = (await page.screenshot({ fullPage: false })).toString("base64");
  const blank = await context.newPage();
  const data = await blank.evaluate(async (encoded) => {
    const img = new Image();
    img.src = `data:image/png;base64,${encoded}`;
    await img.decode();
    const canvas = document.createElement("canvas");
    canvas.width = img.naturalWidth;
    canvas.height = img.naturalHeight;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("no 2d canvas");
    ctx.drawImage(img, 0, 0);
    return canvas.toDataURL("image/webp", 0.85);
  }, png);
  await blank.close();
  const file = path.join(outDir, `${name}.webp`);
  await import("node:fs").then((fs) => fs.writeFileSync(file, Buffer.from(data.split(",", 2)[1], "base64")));
  console.log(file);
}

await page.goto(`${base}/memories?namespace=local`, { waitUntil: "networkidle" });
await dismiss();
await page.getByRole("heading", { name: "Memories", exact: true }).waitFor();
await page.getByText(memoryKey, { exact: true }).first().click();
await page.getByText(/Code changed since/).waitFor();
await webp("memory-linked-code");
await page.keyboard.press("Escape");

await page.getByRole("link", { name: "Repositories", exact: true }).click();
await page.getByRole("heading", { name: "Repositories", exact: true }).waitFor();
await page.getByRole("button", { name: "Open", exact: true }).click();
await page.getByText("Explore", { exact: true }).click();
const codeBox = page.getByPlaceholder("Search code:");
await codeBox.click();
await codeBox.fill(codeQuery);
await page.getByRole("button", { name: "Search", exact: true }).click();
await page
  .getByText(/billing\.py/)
  .first()
  .waitFor();
const symbol = page.getByRole("button", { name: /fetch_page/ }).first();
if (await symbol.count()) await symbol.click();
const callers = page.getByText(/^Callers \(\d+\)$/).first();
await callers.waitFor({ timeout: 8000 });
await callers.scrollIntoViewIfNeeded();
await webp("code-callers");

await page.getByRole("link", { name: "Library", exact: true }).click();
await page.getByRole("heading", { name: "Library", exact: true }).waitFor();
await page.getByRole("button", { name: "Find a passage" }).click();
const docBox = page.getByPlaceholder("What the passage says or names");
await docBox.click();
await docBox.fill(docQuery);
await page.getByRole("button", { name: "Find", exact: true }).click();
const passage = page.getByText(/second approver/).last();
await passage.waitFor();
await passage.scrollIntoViewIfNeeded();
await webp("document-search");

await browser.close();
