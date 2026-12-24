import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// Library › Find a passage: the facet panel shows each value's count exactly as
// knowledge.search answers it, and a value it picks filters the next search through the
// address.

const counts = (values: [string, number][], missing: number) => ({
  component: {
    values: values.map(([value, count]) => ({ value, count })),
    other_count: 0,
    distinct_values: values.length,
    missing,
  },
});

test("the facet panel shows the op's counts and filters by a value", async ({ page }) => {
  await installApi(page, { knowledgeRows: 4 });
  await page.route("**/v1/knowledge.source.list", (route) =>
    route.fulfill({
      json: {
        sources: [],
        enabled: true,
        facet_fields: [{ field: "component", types: ["keyword"] }],
        facet_count_fields_max: 8,
      },
    }),
  );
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
  await page.goto("/documents");
  await expect(page.locator("main [data-doc-row]").first()).toBeVisible();
  await page.getByRole("button", { name: "Find a passage" }).click();
  const panel = page.getByRole("region", { name: "Find a passage" });
  const field = panel.getByRole("textbox", { name: "Passage to find" });
  await field.fill("outage");
  await field.press("Enter");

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
