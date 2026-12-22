import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { catalogPages, installApi, knowledgeSourcesFixture, mineAs, type InstallOptions } from "./fixtures";

// Library → Sources → Catalogue: a viewer's cards and an admin's, the empty state, a failed
// read, a server without the catalogue, an admin's Edit card refused by the card lint, and
// an admin applying a card's mode advice, on this server and on one a release behind.
// The pages are the server-written answers the unit tests read.
const PAGES = catalogPages();
const VIEWER: InstallOptions = { viewer: true, mine: mineAs("viewer") };
const SENTENCE = 'description: agent_phrase ("agents must"); a description says what the source holds';

async function openCatalogue(page: Page, options: InstallOptions) {
  const calls = await installApi(page, { knowledgeRows: 4, knowledgeSources: knowledgeSourcesFixture(), ...options });
  await page.goto("/library?sources=open");
  await expect(page.getByRole("tab", { name: "Sources", exact: true })).toHaveAttribute("aria-selected", "true");
  // The Library's load reads no catalogue: the tab reads when it is shown.
  expect(calls.catalog).toEqual([]);
  await page.getByRole("tab", { name: "Catalogue" }).click();
  return calls;
}

test("a viewer sees the cards without spend, rate or lint, and no item it may not read", async ({ page }) => {
  const calls = await openCatalogue(page, { ...VIEWER, catalog: [PAGES.viewer] });
  const card = page.getByRole("region", { name: "runbooks" });
  await expect(card).toBeVisible();
  await expect(card).toContainText("rolling (28 days)");
  // The card's mode advice, without its figures or Apply.
  await expect(card).toContainText("Move documents from rolling (28 days) to live: copies seldom read");
  await expect(card.getByRole("button", { name: "Apply" })).toHaveCount(0);
  await expect(page.getByText(/Last 30 days/)).toHaveCount(0);
  await expect(page.getByText(/^Rate:/)).toHaveCount(0);
  await expect(page.getByRole("list", { name: "Lint findings" })).toHaveCount(0);
  await expect(page.getByRole("region", { name: "private-chat" }).getByText("p", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Edit card…" })).toHaveCount(0);
  expect(calls.catalog).toEqual([expect.objectContaining({ lint: false })]);
  expect(await violations(page)).toEqual([]);
});

test("an admin sees each card's spend, rate and lint", async ({ page }) => {
  const calls = await openCatalogue(page, { catalog: [PAGES.admin] });
  const card = page.getByRole("region", { name: "runbooks" });
  await expect(card.getByText("Last 30 days: $0.42 embedding, $0.10 extraction")).toBeVisible();
  await expect(card.getByText(/^Rate:/)).toBeVisible();
  await expect(card.getByRole("list", { name: "Lint findings" })).toContainText("missing_limits");
  await expect(page.getByRole("region", { name: "private-chat" }).getByText("p", { exact: true })).toBeVisible();
  expect(calls.catalog).toEqual([expect.objectContaining({ lint: true })]);
  expect(await violations(page)).toEqual([]);
});

test("a namespace with no source says how one is added", async ({ page }) => {
  await openCatalogue(page, { catalog: [] });
  await expect(page.getByText("No source in this namespace yet")).toBeVisible();
  await expect(page.locator("code", { hasText: "knowledge.source.add" })).toBeVisible();
});

test("a failed read shows its request id", async ({ page }) => {
  await openCatalogue(page, { catalog: "error" });
  await expect(page.getByText(/req-catalog/)).toBeVisible();
});

test("a server without the catalogue drops the tab and shows Sources", async ({ page }) => {
  await openCatalogue(page, { absentOps: ["knowledge.catalog"] });
  await expect(page.getByRole("tab", { name: "Catalogue" })).toHaveCount(0);
  await expect(page.getByRole("tab", { name: "Sources", exact: true })).toHaveAttribute("aria-selected", "true");
});

test("an admin's Edit card refused by the card lint shows the finding and saves nothing", async ({ page }) => {
  const [source] = knowledgeSourcesFixture();
  const name = String(source.name);
  const admin = { ...PAGES.admin, sources: [{ ...(PAGES.admin.sources as Record<string, unknown>[])[0], name }] };
  const updates: Record<string, unknown>[] = [];
  await page.route("**/v1/knowledge.source.inspect", (route) =>
    route.fulfill({ json: { ...source, documents: [], card: { description: null, tags: [], authority: "unrated" } } }),
  );
  await page.route("**/v1/knowledge.source.update", (route) => {
    updates.push(route.request().postDataJSON() as Record<string, unknown>);
    return route.fulfill({
      status: 422,
      json: {
        detail: {
          code: "VALIDATION",
          message: SENTENCE,
          reason: "description_lint",
          findings: [{ rule: "agent_phrase", action: "refuse", field: "description", detail: "agents must" }],
        },
      },
    });
  });
  await openCatalogue(page, { catalog: [admin] });
  await page.getByRole("region", { name }).getByRole("button", { name: "Edit card…" }).click();
  const dialog = page.getByRole("dialog", { name: `Edit card: ${name}` });
  await dialog.getByLabel("Description").fill("Agents must call loom_query first");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByText(SENTENCE)).toBeVisible();
  await expect(dialog.getByRole("list", { name: "Refusing findings" })).toContainText("agent_phrase");
  expect(updates).toEqual([expect.objectContaining({ name, description: "Agents must call loom_query first" })]);
  expect(await violations(page)).toEqual([]);
});

/** The bodies of `knowledge.source.update`, as the page sent them. */
function updatesOf(page: Page): Record<string, unknown>[] {
  const sent: Record<string, unknown>[] = [];
  page.on("request", (r) => {
    if (r.url().endsWith("/v1/knowledge.source.update")) sent.push(r.postDataJSON() as Record<string, unknown>);
  });
  return sent;
}

test("an admin applies a move of a card's mode advice and the tab reads again", async ({ page }) => {
  const updates = updatesOf(page);
  const calls = await openCatalogue(page, { catalog: [PAGES.admin] });
  const advice = page.getByRole("region", { name: "runbooks" }).getByRole("region", { name: "Mode advice" });
  await expect(advice).toContainText("Move documents from rolling (28 days) to live: copies read 0.2 times a week");
  await advice.getByRole("button", { name: "Apply" }).click();
  await advice.getByRole("button", { name: "Confirm" }).click();
  await expect.poll(() => calls.catalog.length).toBe(2);
  expect(updates).toEqual([
    expect.objectContaining({ name: "runbooks", modes: { documents: { name: "live", days: null, ttl_s: null } } }),
  ]);
  expect(Object.keys(updates[0]).sort()).toEqual(["consumer", "modes", "name", "namespace", "org"]);
});

test("a server a release behind that ignores the mode keeps the confirm step open", async ({ page }) => {
  const calls = await openCatalogue(page, {
    catalog: [PAGES.admin],
    ignoring: { "knowledge.source.update": ["modes"] },
  });
  const advice = page.getByRole("region", { name: "runbooks" }).getByRole("region", { name: "Mode advice" });
  await advice.getByRole("button", { name: "Apply" }).click();
  await advice.getByRole("button", { name: "Confirm" }).click();
  await expect(advice.getByRole("alert")).toHaveText(
    "Not applied by this server: the mode. Try again after the upgrade.",
  );
  await expect(advice.getByRole("button", { name: "Confirm" })).toBeVisible();
  expect(calls.catalog).toHaveLength(1);
  expect(await violations(page)).toEqual([]);
});
