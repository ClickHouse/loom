import { expect, type Locator, type Page, test } from "@playwright/test";
import {
  DERIVED_LINKS,
  type DerivedLinksOption,
  FINDING_RECORD,
  FINDING_SUMMARY,
  installApi,
  type InstallOptions,
  knowledgeSourcesFixture,
  type LinksConfirm,
  mineAs,
  NAMESPACE,
  routeDocumentLinks,
  UNRESOLVED_REPORT,
} from "./fixtures";

const SOURCE = "design-docs";
const ITEM = "issue://example/app/7";
const PERSON = "bob@example.com";

/** Library → Sources, then a source's details, answered from the sources fixture. */
async function openDetails(page: Page, options: InstallOptions) {
  const sources = knowledgeSourcesFixture();
  const calls = await installApi(page, { knowledgeRows: 4, knowledgeSources: sources, ...options });
  await page.route("**/v1/knowledge.source.inspect", (route) =>
    route.fulfill({ json: { ...sources[0], documents: [] } }),
  );
  await page.goto("/library?sources=open");
  await page.getByRole("button", { name: SOURCE, exact: true }).click();
  const dialog = page.getByRole("dialog", { name: SOURCE });
  await expect(dialog.getByRole("heading", { name: "Overview", exact: true })).toBeVisible();
  return { calls, dialog };
}

// A namespace admin asks, in a source's Access section, why a person cannot read an item:
// one call with the place, the item and the person, and the answer's codes in its order,
// each with its sentence. An edit clears the answer.
test("Explain access answers with the reason codes of the item and the person", async ({ page }) => {
  const { calls, dialog } = await openDetails(page, {
    accessExplain: { reads: false, codes: ["namespace_grant", "not_listed"] },
  });
  const explain = dialog.getByRole("form", { name: "Explain access" });
  const before = page.url();
  await explain.getByLabel("Item").fill(ITEM);
  await explain.getByLabel("Person").fill(PERSON);
  await explain.getByRole("button", { name: "Explain", exact: true }).click();

  await expect(dialog.getByText("Cannot read", { exact: true })).toBeVisible();
  await expect(dialog.getByText(`For ${PERSON} on ${ITEM}`)).toBeVisible();
  const reasons = dialog.getByRole("list", { name: "Reasons" }).getByRole("listitem");
  await expect(reasons.locator("code")).toHaveText(["namespace_grant", "not_listed"]);
  await expect(reasons.nth(1)).toContainText("No entry of a copy's access list names the person");
  expect(calls.explain).toEqual([
    { consumer: "loom-ui", org: "dev", namespace: NAMESPACE, item: ITEM, principal: PERSON },
  ]);
  expect(page.url()).toBe(before);

  await explain.getByLabel("Person").fill("ana@example.com");
  await expect(dialog.getByRole("list", { name: "Reasons" })).toHaveCount(0);
  expect(calls.explain).toHaveLength(1);
});

// A server a release behind answers 404 for the op: the panel says it does not explain
// access yet, and shows no answer.
test("Explain access against a server that does not serve it says so and shows no answer", async ({ page }) => {
  const { dialog } = await openDetails(page, { absentOps: ["knowledge.access.explain"] });
  const explain = dialog.getByRole("form", { name: "Explain access" });
  await explain.getByLabel("Item").fill(ITEM);
  await explain.getByLabel("Person").fill(PERSON);
  await explain.getByRole("button", { name: "Explain", exact: true }).click();
  await expect(dialog.getByText("This server does not explain access yet. Try again after the upgrade.")).toBeVisible();
  await expect(dialog.getByText(/^(Can|Cannot) read$/)).toHaveCount(0);
  await expect(dialog.getByRole("list", { name: "Reasons" })).toHaveCount(0);
});

// A namespace admin opens Unresolved references in a source's Coverage section: the report
// is read then, once, and shown as served.
test("Unresolved references reads the report when it opens and shows it as served", async ({ page }) => {
  const { calls, dialog } = await openDetails(page, { unresolved: { [SOURCE]: UNRESOLVED_REPORT } });
  expect(calls.unresolved).toEqual([]);
  await dialog.getByRole("button", { name: "Unresolved references", exact: true }).click();

  await expect(dialog.getByText("5 unresolved of 35 links")).toBeVisible();
  await expect(dialog.getByText("30 point to schemes declared unresolvable and are counted apart.")).toBeVisible();
  const groups = dialog.getByRole("table", { name: "Unresolved references by relation, scheme and container" });
  await expect(groups.locator("li code")).toHaveText(["issue://example/app/99"]);
  expect(calls.unresolved).toEqual([{ consumer: "loom-ui", org: "dev", namespace: NAMESPACE, unresolved: true }]);
});

// A server a release behind answers the plain list and names the field as ignored: the
// panel says it does not support the report, and shows no count.
test("Unresolved references against a server a release behind shows no count", async ({ page }) => {
  const { dialog } = await openDetails(page, { ignoring: { "knowledge.source.list": ["unresolved"] } });
  await dialog.getByRole("button", { name: "Unresolved references", exact: true }).click();
  await expect(
    dialog.getByText("This server does not support the unresolved report; nothing was listed."),
  ).toBeVisible();
  await expect(dialog.getByText(/unresolved of|resolves\./)).toHaveCount(0);
});

// A viewer of the place sees no Access section, so no Explain access, and no Unresolved
// references in Coverage.
test("a viewer's source details offer neither Explain access nor Unresolved references", async ({ page }) => {
  const { calls, dialog } = await openDetails(page, { viewer: true, mine: mineAs("viewer") });
  await expect(dialog.getByRole("heading", { name: "Explain access" })).toHaveCount(0);
  await expect(dialog.getByRole("heading", { name: "Access", exact: true })).toHaveCount(0);
  await expect(dialog.getByRole("heading", { name: "Coverage", exact: true })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Unresolved references" })).toHaveCount(0);
  expect(calls.explain).toEqual([]);
  expect(calls.unresolved).toEqual([]);
});

/** A document's Links section in the Library, its links answered by `routeDocumentLinks`. */
async function openLinks(page: Page, derivedLinks: DerivedLinksOption) {
  await installApi(page, { knowledgeRows: 4 });
  const { links: sent } = await routeDocumentLinks(page, { derivedLinks });
  await page.goto("/documents");
  await page.getByRole("button", { name: "Preview Runbook 0: lane 0 recovery", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: /^Links/ }).click();
  await expect(dialog.getByRole("region", { name: "Directly linked" })).toBeVisible();
  return { sent, dialog };
}

// Include derived reads the links again with `derived: true` and nothing else changed, and
// lists the derived links apart, each with its rule, the items its path passed and the
// rule's facet values; the stored list keeps its one link.
test("Include derived lists the derived links apart from the stored ones", async ({ page }) => {
  const { sent, dialog } = await openLinks(page, DERIVED_LINKS);
  expect(sent).toEqual([{}]);
  await dialog.getByRole("checkbox", { name: "Include derived" }).click();
  const derived = dialog.getByRole("region", { name: "Derived", exact: true }).getByRole("listitem");
  await expect(derived).toHaveText([
    "fix_lines→Batch cart price lookupstarget_branch: main",
    "fix_lines→Batch cart price lookups for release 2.3via Batch cart price lookupstarget_branch: release-2.3",
  ]);
  expect(sent).toEqual([{}, { derived: true }]);
  await expect(dialog.getByRole("region", { name: "Directly linked" }).getByRole("listitem")).toHaveCount(1);
});

// A server that predates derived rules names `links.derived` as ignored: the section says
// the derived links were not applied, never that there are none.
test("Include derived against a server that ignores it says it was not applied", async ({ page }) => {
  const { dialog } = await openLinks(page, "dropped");
  await dialog.getByRole("checkbox", { name: "Include derived" }).click();
  const derived = dialog.getByRole("region", { name: "Derived", exact: true });
  await expect(derived.getByRole("status")).toContainText(
    "Not applied by this server: derived links. Try again after the upgrade.",
  );
  await expect(derived.getByText("No derived links.")).toHaveCount(0);
  await expect(dialog.getByRole("region", { name: "Directly linked" }).getByRole("listitem")).toHaveCount(1);
});

const DOCUMENT = "docs/runbooks/handbook-000.md";

/** The Library's first document, previewed, with its Links section open and the leads
 *  shown: the row of the fixture's agent finding. */
async function openFinding(page: Page, options: InstallOptions, linksConfirm: LinksConfirm) {
  const absentOps = linksConfirm === "absent" ? ["knowledge.links.confirm"] : [];
  await installApi(page, { knowledgeRows: 4, absentOps, ...options });
  const route = await routeDocumentLinks(page, { linksConfirm });
  await page.goto("/documents");
  await page.getByRole("button", { name: "Preview Runbook 0: lane 0 recovery", exact: true }).click();
  const preview = page.getByRole("dialog");
  await preview.getByRole("button", { name: /^Links/ }).click();
  await preview.getByRole("checkbox", { name: "Show leads" }).click();
  const row = preview.getByRole("listitem").filter({ hasText: "Agent finding" });
  await expect(row).toBeVisible();
  return { route, preview, row };
}

/** Confirm on the row, then Confirm in the confirm that names the item and the record. */
async function confirmFinding(page: Page, row: Locator) {
  await row.getByRole("button", { name: "Confirm", exact: true }).click();
  const confirm = page.getByRole("dialog", { name: "Confirm this finding?" });
  await expect(confirm).toContainText(
    `It becomes a decided link between Runbook 0: lane 0 recovery and the finding "${FINDING_SUMMARY}"`,
  );
  await confirm.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(confirm).toHaveCount(0);
}

// A namespace admin reads an agent's finding with the leads, confirms it, and the links read
// again show it decided: one call naming the record's namespace, the record and the item.
test("a namespace admin confirms an agent's finding in the Links section, which then reads decided", async ({
  page,
}) => {
  const { route, row } = await openFinding(page, {}, "ok");
  await expect(row).toContainText(FINDING_SUMMARY);
  await expect(row).toContainText("by triage-bot");
  await expect(row.getByText("Lead", { exact: true })).toBeVisible();
  await confirmFinding(page, row);
  await expect(row.getByText("Decided", { exact: true })).toBeVisible();
  await expect(row).toContainText("confirmed by admin@example.com");
  await expect(row.getByRole("button", { name: "Confirm", exact: true })).toHaveCount(0);
  expect(route.confirms).toEqual([
    { consumer: "loom-ui", org: "dev", namespace: NAMESPACE, finding: FINDING_RECORD, from_address: DOCUMENT },
  ]);
  expect(route.links.at(-1)).toEqual({ authority: "all" });
});

// A server a release behind answers 404 for the op: the row says it does not confirm findings
// yet, and the finding stays a lead.
test("Confirm against a server that does not serve it says so and leaves the finding a lead", async ({ page }) => {
  const { route, row } = await openFinding(page, {}, "absent");
  const reads = route.links.length;
  await confirmFinding(page, row);
  await expect(row.getByRole("alert")).toHaveText(
    "This server does not confirm findings yet. Try again after the upgrade.",
  );
  await expect(row.getByText("Lead", { exact: true })).toBeVisible();
  await expect(row.getByText("Decided", { exact: true })).toHaveCount(0);
  expect(route.links).toHaveLength(reads);
});

// A finding whose record names another item since it was read is not confirmed: the links
// read again, without the finding, under a line that says it changed and takes the focus.
test("a finding that changed since it was read is read again under a line that says so", async ({ page }) => {
  const { route, preview, row } = await openFinding(page, {}, "changed");
  const reads = route.links.length;
  await confirmFinding(page, row);
  const line = preview.getByRole("alert");
  await expect(line).toHaveText("The finding changed since it was shown. The links were read again.");
  await expect(row).toHaveCount(0);
  await expect(line).toBeFocused();
  expect(route.links.length).toBe(reads + 1);
});

// A viewer reads the finding, with Confirm unavailable and the role it needs.
test("a viewer's Links section shows the finding with Confirm unavailable", async ({ page }) => {
  const { route, row } = await openFinding(page, { viewer: true, mine: mineAs("viewer") }, "ok");
  const confirm = row.getByRole("button", { name: "Confirm", exact: true });
  await expect(confirm).toHaveAttribute("aria-disabled", "true");
  await expect(confirm).toHaveAccessibleDescription(`Needs admin on ${NAMESPACE}. An admin of it can grant that.`);
  expect(route.confirms).toEqual([]);
});
