import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { dockAssistant, installApi, NAMESPACE, namespaceInfo, posted } from "./fixtures";

// Ask AI's Reads chip and the Answers tab of a namespace's and a collection's settings,
// against fake routes: `namespace.get` serves the subject's default answer set, `list_mine`
// the namespaces the person reads, the chat route records what each ask sends, and a
// settings save stores the set the next `namespace.get` serves. A manager who does not
// administer the namespace is served only the members they read, so the set is locked.

const COLLECTION = "col-handbook";

const row = (namespace: string, extra: Record<string, unknown> = {}) => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  kind: "memory",
  description: "",
  joined_at: "2026-01-01T00:00:00Z",
  is_new: false,
  ...extra,
});
// The person reads the home, one more namespace and one collection.
const MINE = [
  row(NAMESPACE, { role: "admin" }),
  row("docs-public"),
  row("col-ab12", { kind: "collection", title: "Release notes" }),
];

/** Answers `namespace.get` for any namespace with `set` as its default answer set, and both
 *  settings calls by storing the set they send; the bodies saved. Routed after `installApi`,
 *  whose catch-all it overrides. */
async function serve(page: Page, set: string[]): Promise<Record<string, unknown>[]> {
  let stored = set;
  await page.route("**/v1/namespace.get", (route) =>
    route.fulfill({ json: namespaceInfo(String(posted(route).namespace), { assistant_default_namespaces: stored }) }),
  );
  const saved: Record<string, unknown>[] = [];
  for (const op of ["namespace.register", "collection.settings_set"])
    await page.route(`**/v1/${op}`, (route) => {
      const body = posted(route);
      saved.push(body);
      stored = body.assistant_default_namespaces as string[];
      return route.fulfill({
        json: {
          namespace: body.namespace,
          registered: true,
          changed: true,
          archived_on: null,
          preferred_namespaces: [],
          archived_down_rank_factor: null,
        },
      });
    });
  return saved;
}

/** The panel docked open on `/memories` with the assistant ready, against `serve`'s
 *  default set; the chat bodies sent. */
async function openPanel(page: Page): Promise<Record<string, unknown>[]> {
  await dockAssistant(page);
  await installApi(page, { mine: MINE });
  await serve(page, ["docs-public", "docs-restricted"]);
  await page.route("**/v1/health/ready", (r) =>
    r.fulfill({ status: 200, json: { ready: true, checks: { assistant: { ok: true, required: false } } } }),
  );
  const asked: Record<string, unknown>[] = [];
  const events = [
    { id: "chatcmpl-1", choices: [{ index: 0, delta: { content: "Here is what changed." } }] },
    {
      object: "loom.citations",
      id: "chatcmpl-1",
      choices: [],
      citations: [],
      namespaces_read: [NAMESPACE, "docs-public"],
      namespaces_unread_count: 0,
    },
  ];
  await page.route("**/v1/assistant/chat/completions", (route) => {
    asked.push(posted(route));
    return route.fulfill({
      status: 200,
      contentType: "text/event-stream",
      body: `${events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join("")}data: [DONE]\n\n`,
    });
  });
  await page.goto("/memories");
  return asked;
}

const chip = (page: Page) => page.getByRole("button", { name: /^Reads:/ });
const popover = (page: Page) => page.getByRole("dialog", { name: "Namespaces this answer reads" });

test("an ask reads the home's default set within what the person reads, and a change outlives a reload in this browser only", async ({
  page,
  browser,
}) => {
  const asked = await openPanel(page);
  await expect(chip(page)).toHaveText(`Reads: ${NAMESPACE} +1`);
  await chip(page).click();
  await expect(popover(page).getByRole("checkbox", { name: "docs-public" })).toBeChecked();
  await expect(popover(page).getByRole("checkbox", { name: "Release notes" })).not.toBeChecked();
  // The stored default's member the person does not read is never offered.
  await expect(popover(page)).not.toContainText("docs-restricted");
  expect(await violations(page)).toEqual([]);
  await page.keyboard.press("Escape");
  await expect(popover(page)).toBeHidden();
  await expect(chip(page)).toBeFocused();

  await page.getByRole("textbox", { name: "Question" }).fill("What changed?");
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  await expect(page.getByRole("list", { name: "Conversation" })).toContainText("Here is what changed.");
  expect(asked[0]?.loom).toEqual({ citation_retry: true, clarify: true, namespaces: ["docs-public"] });

  await chip(page).click();
  await popover(page).getByRole("checkbox", { name: "Release notes" }).click();
  await expect(chip(page)).toHaveText(`Reads: ${NAMESPACE} +2`);
  await page.reload();
  await expect(chip(page)).toHaveText(`Reads: ${NAMESPACE} +2`);

  // Another browser starts from the default set again.
  const context = await browser.newContext();
  const other = await context.newPage();
  await openPanel(other);
  await expect(chip(other)).toHaveText(`Reads: ${NAMESPACE} +1`);
  await context.close();
});

for (const subject of ["namespace", "collection"] as const) {
  test(`a ${subject}'s Answers tab saves its default answer set`, async ({ page }) => {
    await installApi(page, { knowledgeRows: 2, mine: MINE });
    const saved = await serve(page, []);
    if (subject === "namespace") {
      await page.goto("/spaces");
      await page.getByRole("button", { name: `Actions for ${NAMESPACE}` }).click();
      await page.getByRole("menuitem", { name: "Settings", exact: true }).click();
    } else {
      await page.goto(`/documents?collection=${COLLECTION}`);
      await page.getByRole("button", { name: `Actions for ${COLLECTION}` }).click();
      await page.getByRole("menuitem", { name: "Settings…" }).click();
    }
    const dialog = page.getByRole("dialog", { name: /^Settings · / });
    await dialog.getByRole("tab", { name: "Answers" }).click();
    const set = dialog.getByRole("group", { name: "Default answer set" });
    await set.getByRole("checkbox", { name: "docs-public" }).click();
    await set.getByRole("checkbox", { name: "Release notes" }).click();
    expect(await violations(page)).toEqual([]);
    await dialog.getByRole("button", { name: "Save changes" }).click();
    await expect(dialog.getByRole("button", { name: "Save changes" })).toBeHidden();
    expect(saved).toHaveLength(1);
    expect(saved[0]).toMatchObject({
      namespace: subject === "namespace" ? NAMESPACE : COLLECTION,
      assistant_default_namespaces: ["docs-public", "col-ab12"],
    });
    await expect(set.getByRole("checkbox", { name: "docs-public" })).toBeChecked();
  });
}

test("a manager who does not administer the namespace sees the set served to them, locked", async ({ page }) => {
  // The owner a first write named completes the namespace's registration with no grant:
  // `namespace.get` serves them only the members they read and no opt-out list.
  await installApi(page, { knowledgeRows: 2, viewer: true, mine: MINE.slice(1) });
  await page.route("**/v1/namespace.list_mine", (route) =>
    route.fulfill({
      json: {
        rows: MINE.slice(1),
        completes_registration: [
          { namespace: NAMESPACE, kind: "memory", visibility: "private", title: "", description: "" },
        ],
      },
    }),
  );
  await page.route("**/v1/namespace.get", (route) =>
    route.fulfill({
      json: namespaceInfo(NAMESPACE, {
        assistant_default_namespaces: ["docs-public"],
        attribution_opt_out: null,
        completes_registration: true,
      }),
    }),
  );
  await page.goto("/spaces");
  await page.locator(`[data-focus-key="space:${NAMESPACE}"]`).getByRole("button", { name: "Settings" }).click();
  const dialog = page.getByRole("dialog", { name: /^Settings · / });
  await dialog.getByRole("tab", { name: "Answers" }).click();
  const set = dialog.getByRole("group", { name: "Default answer set" });
  await expect(set).toContainText("Only an admin of the namespace changes this set.");
  await expect(set.getByRole("checkbox", { name: "docs-public" })).toBeChecked();
  await expect(set.getByRole("checkbox", { name: "docs-public" })).toBeDisabled();
  await expect(set.getByRole("checkbox", { name: "Release notes" })).toBeDisabled();
  expect(await violations(page)).toEqual([]);
});
