import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import {
  catalogPages,
  COMPOSITE_FILE,
  compositeDigest,
  installApi,
  installComposites,
  knowledgeSourcesFixture,
  mineAs,
  type InstallOptions,
} from "./fixtures";

// Library → Sources → Catalogue: a viewer's cards and an admin's, the empty state, a failed
// read, a server without the catalogue, an admin's Edit card refused by the card lint, an
// admin applying a card's mode advice, on this server and on one a release behind, and a
// composite read added from a file, approved, changed, discarded and removed. The pages are
// the server-written answers the unit tests read.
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
  await expect(page.getByText("No source in this namespace", { exact: true })).toBeVisible();
  await expect(page.getByText("Add a source from the Sources tab.")).toBeVisible();
  await expect(page.getByText(/knowledge\.source\.add/)).toHaveCount(0);
  await page.getByRole("button", { name: "Show Sources" }).click();
  const sources = page.getByRole("tab", { name: "Sources", exact: true });
  await expect(sources).toHaveAttribute("aria-selected", "true");
  await expect(sources).toBeFocused();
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
  await openCatalogue(page, { catalog: [admin] });
  // Register these routes last so they take precedence over the shared API fixture.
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
  await page.getByRole("region", { name }).getByRole("button", { name: "Edit card…" }).click();
  const dialog = page.getByRole("dialog", { name: `Edit card: ${name}` });
  await dialog.getByLabel("Description", { exact: true }).fill("Agents must call loom_query first");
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

/** Add a composite read from a file in the open Catalogue tab, and Save it. */
async function addFromFile(page: Page, file: Record<string, unknown>, check: boolean) {
  await page.getByRole("region", { name: "Composite reads" }).getByRole("button", { name: "Add from file" }).click();
  const add = page.getByRole("dialog", { name: "Add a composite read from a file" });
  await add.getByLabel("Choose a file").setInputFiles({
    name: "blocker_fixes.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(file)),
  });
  if (check) {
    await add.getByRole("button", { name: "Check" }).click();
    const parts = add.getByRole("list", { name: "Checked parts" });
    await expect(parts.getByRole("listitem")).toHaveText(["blockers · search ok", "fixes · fetch ok"]);
    await expect(add.getByText(compositeDigest(1))).toBeVisible();
  }
  await add.getByRole("button", { name: "Save" }).click();
  await expect(add).toBeHidden();
}

test("a composite read is added from a file, approved by a person, and shows once", async ({ page }) => {
  await installApi(page, { knowledgeRows: 4, knowledgeSources: knowledgeSourcesFixture() });
  const server = await installComposites(page, PAGES.admin);
  await page.goto("/library?sources=open");
  await page.getByRole("tab", { name: "Catalogue" }).click();
  const section = page.getByRole("region", { name: "Composite reads" });
  await expect(section).toContainText("No composite read in this namespace yet");

  // Check sends a dry run; Save stores the version pending, which the catalogue lacks.
  await addFromFile(page, COMPOSITE_FILE, true);
  const [first, second] = [compositeDigest(1), compositeDigest(2)];
  await expect(section.getByRole("status")).toHaveText(`Saved as pending approval, version ${first.slice(0, 12)}`);
  const sets = server.calls.filter((c) => c.op === "knowledge.composite.set");
  expect(sets.map((c) => c.dry_run)).toEqual([true, false]);
  const pending = section.getByRole("region", { name: /^blocker_fixes, Pending approval/ });
  await expect(pending).toContainText(`Pending approval · version ${first.slice(0, 12)}`);
  await expect(page.getByRole("region", { name: "blocker_fixes", exact: true })).toHaveCount(0);

  // Approve shows what is published, then the findings and the digest, before Approve.
  await pending.getByRole("button", { name: "Approve" }).click();
  const dialog = page.getByRole("dialog", { name: "Approve blocker_fixes" });
  await expect(dialog).toContainText(COMPOSITE_FILE.description);
  await expect(dialog.getByRole("table", { name: "Parameters of blocker_fixes" })).toContainText("topic");
  await expect(dialog.getByText("blockers · search · search.query · bench")).toBeVisible();
  await expect(dialog.getByText("fixes · fetch · knowledge.get · bench")).toBeVisible();
  await expect(dialog.getByText(/"top_k": 20/)).toBeVisible();
  await expect(dialog.getByRole("list", { name: "Lint findings" })).toContainText("missing_limits");
  await expect(dialog.getByText(first)).toBeVisible();
  const approve = dialog.getByRole("button", { name: "Approve" });
  await expect(approve).toBeDisabled();
  await dialog
    .getByRole("checkbox", { name: `I approve version ${first.slice(0, 12)} for every reader of this namespace` })
    .click();
  await approve.click();
  await expect(dialog).toBeHidden();

  // The card is in the catalogue, and the tab shows it once, in the Composite reads.
  const approved = section.getByRole("region", { name: /^blocker_fixes, Approved/ });
  await expect(approved.getByRole("table", { name: "Parameters of blocker_fixes" })).toBeVisible();
  await expect.poll(() => server.catalog.length).toBe(2);
  await expect(page.getByText("blocker_fixes", { exact: true })).toHaveCount(1);
  await expect(page.getByRole("region", { name: "blocker_fixes", exact: true })).toHaveCount(0);

  // A second version shows what it changes; discarding it leaves the serving one.
  await addFromFile(page, { ...COMPOSITE_FILE, description: "Blocker issues of a topic and their fixes." }, false);
  const changed = section.getByRole("region", { name: /^blocker_fixes, Pending approval/ });
  await expect(changed.getByRole("list", { name: "Changes from the serving version" })).toContainText(
    "Description changed",
  );
  await changed.getByRole("button", { name: "Discard this version" }).click();
  const discard = page.getByRole("dialog", { name: `Discard version ${second.slice(0, 12)} of blocker_fixes?` });
  await expect(discard).toContainText("The serving version is unchanged.");
  await discard.getByRole("button", { name: "Discard" }).click();
  await expect(changed).toHaveCount(0);
  await expect(approved).toBeVisible();

  // Remove asks first; Cancel sends nothing.
  await approved.getByRole("button", { name: "Remove" }).click();
  const remove = page.getByRole("dialog", { name: "Remove blocker_fixes?" });
  await remove.getByRole("button", { name: "Cancel" }).click();
  await expect(remove).toBeHidden();
  const removes = server.calls.filter((c) => c.op === "knowledge.composite.remove");
  expect(removes).toEqual([expect.objectContaining({ name: "blocker_fixes", digest: second })]);
  expect(await violations(page)).toEqual([]);
});
