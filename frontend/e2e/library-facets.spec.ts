import { expect, type Locator, type Page, test } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// Library › Find a passage: the facet panel shows each value's count exactly as
// knowledge.search answers it, and a value it picks filters the next search through the
// address. Where the place denies person grouping, a person field is a filter only.

const counts = (values: [string, number][], missing: number) => ({
  component: {
    values: values.map(([value, count]) => ({ value, count })),
    other_count: 0,
    distinct_values: values.length,
    missing,
  },
});

/** Answers `knowledge.source.list` with the facet fields `fields` declares. Routed after
 *  `installApi`, whose catch-all it overrides. */
async function declares(page: Page, fields: { field: string; types: string[] }[]): Promise<void> {
  await page.route("**/v1/knowledge.source.list", (route) =>
    route.fulfill({ json: { sources: [], enabled: true, facet_fields: fields, facet_count_fields_max: 8 } }),
  );
}

/** Opens Library › Find a passage and searches for `query`: the passage panel. */
async function findPassage(page: Page, query: string): Promise<Locator> {
  await page.goto("/documents");
  await expect(page.locator("main [data-doc-row]").first()).toBeVisible();
  await page.getByRole("button", { name: "Find a passage" }).click();
  const panel = page.getByRole("region", { name: "Find a passage" });
  const field = panel.getByRole("textbox", { name: "Passage to find" });
  await field.fill(query);
  await field.press("Enter");
  return panel;
}

test("the facet panel shows the op's counts and filters by a value", async ({ page }) => {
  await installApi(page, { knowledgeRows: 4 });
  await declares(page, [{ field: "component", types: ["keyword"] }]);
  const sent: Record<string, unknown>[] = [];
  await page.route("**/v1/knowledge.search", (route) => {
    const body = route.request().postDataJSON() as Record<string, unknown>;
    sent.push(body);
    // What the op answers for the filter sent: the panel adds nothing of its own.
    const facet_counts = body.facets
      ? counts([["billing", 7]], 0)
      : counts(
          [
            ["checkout", 12],
            ["billing", 7],
          ],
          3,
        );
    return route.fulfill({ json: { results: [], facet_counts } });
  });
  const panel = await findPassage(page, "outage");

  const facets = panel.getByRole("region", { name: "Facets" });
  const values = facets.getByRole("list", { name: "Values of component" });
  await expect(values.getByRole("button", { name: "checkout, 12" })).toBeVisible();
  await expect(values.getByRole("button", { name: "billing, 7" })).toBeVisible();
  await expect(facets).toContainText("No value 3");
  expect(sent.at(-1)).toMatchObject({ query: "outage", facet_counts: ["component"] });
  expect(sent.at(-1)).not.toHaveProperty("facets");

  await values.getByRole("button", { name: "billing, 7" }).click();
  await expect.poll(() => sent.at(-1)?.facets).toEqual({ component: "billing" });
  await expect.poll(() => new URL(page.url()).searchParams.get("passage_facets")).toBe("component:billing");
  await expect(values.getByRole("button", { name: "billing, 7" })).toHaveAttribute("aria-pressed", "true");
  await expect(values.getByRole("button", { name: "checkout, 12" })).toHaveCount(0);
  await expect(facets).not.toContainText("No value");
  expect(await violations(page)).toEqual([]);
});

test("a place that denies person grouping offers no person count and filters by one person", async ({ page }) => {
  await installApi(page, { knowledgeRows: 4 });
  await declares(page, [
    { field: "assignee", types: ["person"] },
    { field: "component", types: ["keyword"] },
  ]);
  // Every namespace denies person grouping; the rest of each row reads as unset.
  const asked: string[] = [];
  await page.route("**/v1/namespace.get", (route) => {
    const { namespace } = route.request().postDataJSON() as { namespace: string };
    asked.push(namespace);
    return route.fulfill({ json: { found: true, namespace, facet_person_grouping: "deny" } });
  });
  const sent: Record<string, unknown>[] = [];
  await page.route("**/v1/knowledge.search", (route) => {
    sent.push(route.request().postDataJSON() as Record<string, unknown>);
    return route.fulfill({ json: { results: [], facet_counts: counts([["checkout", 4]], 0) } });
  });
  const panel = await findPassage(page, "outage");

  const facets = panel.getByRole("region", { name: "Facets" });
  const off = facets.getByText(/^Person grouping is off in /);
  await expect(off).toBeVisible();
  expect(asked).toContain((await off.innerText()).replace("Person grouping is off in ", ""));
  const values = facets.getByRole("list", { name: "Values of component" });
  await expect(values.getByRole("button", { name: "checkout, 4" })).toBeVisible();
  await expect.poll(() => sent.at(-1)).toMatchObject({ query: "outage", facet_counts: ["component"] });
  await facets.getByText("More fields").click();
  await expect(facets.getByLabel("Filter by assignee")).toBeVisible();
  await expect(facets.getByRole("button", { name: "Count assignee" })).toHaveCount(0);

  await facets.getByLabel("Filter by assignee").fill("ana@example.com");
  await expect.poll(() => sent.at(-1)?.facets).toEqual({ assignee: "ana@example.com" });
  expect(sent.flatMap((body) => body.facet_counts ?? [])).not.toContain("assignee");
  expect(await violations(page)).toEqual([]);
});
