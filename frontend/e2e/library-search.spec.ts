import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, knowledgeSourcesFixture } from "./fixtures";

// The Library's passage search through the real page: an exact text matched only as a whole
// identifier, and a search narrowed to one source's documents by when each was created.
// Each request carries the fields chosen and no other new one, the choice stays in the
// page's address, and each hit says when its item was created, where its copy came from
// and its source's grade, as the answer serves them.

const SOURCE = String(knowledgeSourcesFixture()[0].name);
const HIT = {
  source_uri: "docs/orders.md",
  chunk_idx: 0,
  content: "Order x-ab-12 shipped on the second day.",
  section: "Orders",
  score: 0.8,
  revision: 1,
};
const COPY = {
  ...HIT,
  source_uri: "source-doc:00000000-0000-0000-0000-00000000000a:page-1",
  content: "The release notes of the spring build.",
  created_at: "2026-03-04T05:06:07+00:00",
  authority: "primary",
  synced_from: {
    name: SOURCE,
    kind: "gdrive",
    document_id: "page-1",
    synced_at: "2026-03-05T00:00:00+00:00",
    uploaded_by: "",
  },
};

/** The Documents page with its passage panel open; each search answers `hit`, and its
 *  body is kept in `sent`. */
async function openPassages(page: Page, hit: Record<string, unknown>, sent: Record<string, unknown>[]) {
  await installApi(page, { knowledgeRows: 4, knowledgeSources: knowledgeSourcesFixture() });
  await page.route("**/v1/knowledge.search", (route) => {
    sent.push(route.request().postDataJSON() as Record<string, unknown>);
    return route.fulfill({ json: { results: [hit] } });
  });
  await page.goto("/documents");
  await expect(page.locator("main [data-doc-row]").first()).toBeVisible();
  await page.getByRole("button", { name: "Find a passage" }).click();
  const panel = page.getByRole("region", { name: "Find a passage" });
  return { panel, filters: panel.getByRole("group", { name: "Passage filters" }) };
}

/** The last search sent, once it carries `fields`. */
async function lastSent(sent: Record<string, unknown>[], fields: Record<string, unknown>) {
  await expect.poll(() => sent.at(-1)).toMatchObject(fields);
  return sent.at(-1) ?? {};
}

test("an exact text matched as a whole identifier is sent with its text alone and lists the answer's hits", async ({
  page,
}) => {
  const sent: Record<string, unknown>[] = [];
  const { panel, filters } = await openPassages(page, HIT, sent);
  await filters.getByRole("checkbox", { name: "Whole identifier" }).click();
  await filters.getByRole("textbox", { name: "Exact text" }).fill("x-ab-12");
  const field = panel.getByRole("textbox", { name: "Passage to find" });
  await field.fill("order shipped");
  await field.press("Enter");
  const hits = panel.getByRole("list", { name: "Passages found" }).getByRole("listitem");
  await expect(hits).toHaveCount(1);
  await expect(hits.first()).toContainText("Order x-ab-12 shipped");
  const body = await lastSent(sent, { query: "order shipped", contains: "x-ab-12", contains_whole: true });
  for (const field of ["sources", "date", "order", "search_mode"]) expect(body).not.toHaveProperty(field);
  await expect(page).toHaveURL(/passage_whole=whole/);
  expect(await violations(page)).toEqual([]);
});

test("a source and the creation date narrow the search, and a hit says when its item was created and where it came from", async ({
  page,
}) => {
  const sent: Record<string, unknown>[] = [];
  const { panel, filters } = await openPassages(page, COPY, sent);
  await filters.getByRole("checkbox", { name: SOURCE }).click();
  await filters.getByRole("radiogroup", { name: "Dates by" }).getByRole("radio", { name: "Created" }).click();
  await filters.getByLabel("From").fill("2026-03-01");
  const field = panel.getByRole("textbox", { name: "Passage to find" });
  await field.fill("release notes");
  await field.press("Enter");
  const body = await lastSent(sent, { query: "release notes", sources: [SOURCE], date: "created" });
  expect(body.since).toEqual(expect.any(String));
  expect(body).not.toHaveProperty("contains_whole");
  const hit = panel.getByRole("list", { name: "Passages found" }).getByRole("listitem").first();
  await expect(hit).toContainText("Created");
  await expect(hit).toContainText(`synced from ${SOURCE}`);
  await expect(hit.getByText("Authority: primary")).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`passage_source=${SOURCE}`));
  await expect(page).toHaveURL(/passage_date=created/);
  expect(await violations(page)).toEqual([]);
});
