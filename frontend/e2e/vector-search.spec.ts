// A namespace's Vector search settings, opened from the address Health links: the documents
// row with its method and state, the change dialog's dry run, Cancel and Confirm, and the
// bodies sent. A viewer reads the rows with no Change, and Health's namespace section links
// a scope past its threshold to the same settings. A collection's admin changes its method
// from its Library menu on its `col-` address, and a refused status of a collection reads
// in the server's words. The status and set answers are routed after `installApi`, whose
// catch-all they override, and record what was sent.
import { expect, test, type Page } from "@playwright/test";
import { installApi, mineAs, NAMESPACE, posted } from "./fixtures";

const SETTINGS = `/spaces?namespace=${NAMESPACE}&settings=open&settings_tab=vector_search`;
const CHANGE = "Change method: Documents, Whole namespace";
// The collection `installApi` lists with an admin role.
const COLLECTION = "col-handbook";

const SCAN = {
  method: "brute_force",
  state: "off",
  serving: false,
  detail: "",
  chunks_live: 1_200_000,
  chunks_indexed: 0,
  checked_recall: null,
  index_bytes: 0,
  memory_bytes: 0,
  estimate: { storage_bytes: 8_053_063_680, memory_bytes: 790_835_200, build_seconds: 1_740 },
  reference: null,
  eligible: true,
  refusal: "",
  class_defaults: [{ vector_class: "documents", method: "codes_first", exact_tables: [] }],
};
const BUILDING = { ...SCAN, method: "hnsw", state: "building", chunks_indexed: 0 };

/** Answers `namespace.get` for any namespace, the status with `status`, a dry run with it
 *  unchanged, and a change with a build started; the set bodies, in order. */
async function serve(page: Page, status: Record<string, unknown>): Promise<Record<string, unknown>[]> {
  await page.route("**/v1/namespace.get", (route) =>
    route.fulfill({
      json: {
        found: true,
        namespace: posted(route).namespace,
        owner_email: "e2e@example.com",
        description: "",
        tags: [],
        active: true,
        visibility: "private",
        classification: "standard",
        kind: "memory",
        consolidation_enabled: false,
        conflict_threshold: null,
        created_at: "",
        updated_at: "",
      },
    }),
  );
  let current = status;
  const sent: Record<string, unknown>[] = [];
  await page.route("**/v1/knowledge.vector_search_status", (route) => route.fulfill({ json: current }));
  await page.route("**/v1/knowledge.vector_search_set", (route) => {
    const body = posted(route);
    sent.push(body);
    if (!body.dry_run) current = BUILDING;
    return route.fulfill({ json: { ...current, changed: !body.dry_run } });
  });
  return sent;
}

test("an admin prices a change, cancels it, then confirms it", async ({ page }) => {
  await installApi(page);
  const sent = await serve(page, SCAN);
  await page.goto(SETTINGS);
  const settings = page.getByRole("dialog", { name: `Settings · ${NAMESPACE}` });
  await expect(settings.getByRole("tab", { name: "Vector search", selected: true })).toBeVisible();
  const table = settings.getByRole("table", { name: "Documents" });
  await expect(table).toContainText("Serving the scan");

  await table.getByRole("button", { name: CHANGE }).click();
  let change = page.getByRole("dialog", { name: CHANGE });
  await change.getByRole("radio", { name: "Graph index (HNSW)" }).click();
  await expect(change.getByRole("region", { name: "Dry run" })).toContainText("7.5 GiB more on disk");
  await change.getByRole("button", { name: "Cancel" }).click();
  await expect(change).toBeHidden();
  expect(sent).toEqual([expect.objectContaining({ namespace: NAMESPACE, method: "hnsw", dry_run: true })]);

  await table.getByRole("button", { name: CHANGE }).click();
  change = page.getByRole("dialog", { name: CHANGE });
  await change.getByRole("radio", { name: "Graph index (HNSW)" }).click();
  await expect(change.getByRole("button", { name: "Confirm" })).not.toHaveAttribute("aria-disabled");
  await change.getByRole("button", { name: "Confirm" }).click();
  await expect(change).toBeHidden();
  await expect(table).toContainText("Building: 0 of 1,200,000 chunks");
  expect(sent.map((b) => b.dry_run)).toEqual([true, true, false]);
  expect(sent[2]).toMatchObject({ namespace: NAMESPACE, method: "hnsw" });
});

test("a viewer reads the rows and is offered no change", async ({ page }) => {
  await installApi(page, { viewer: true, mine: mineAs("viewer") });
  const sent = await serve(page, SCAN);
  await page.goto(SETTINGS);
  const section = page.getByRole("region", { name: "Vector search" });
  await expect(section.getByRole("table", { name: "Documents" })).toContainText("Serving the scan");
  await expect(section.getByRole("button")).toHaveCount(0);
  expect(sent).toEqual([]);
});

test("Health's namespace section links a scope past its threshold to its settings", async ({ page }) => {
  await installApi(page);
  await serve(page, {
    ...SCAN,
    threshold_state: "report",
    evaluated_method: "codes_first",
    share: 0.85,
    binding: "vector_rows",
    recommended: ["hnsw"],
    projected_p95_ms: 213,
    cpu_ms_per_search: 425,
    filtered_share: 0.04,
    flags: ["method_threshold_passed"],
  });
  await page.goto(`/admin/health?tab=namespace&namespace=${NAMESPACE}`);
  await expect(
    page.getByText(/^Documents · Whole namespace: 85% of the compressed scan row threshold\./),
  ).toBeVisible();
  await page.getByRole("link", { name: "Review in Vector search" }).click();
  await expect(page).toHaveURL(
    new RegExp(`/spaces\\?namespace=${NAMESPACE}&settings=open&settings_tab=vector_search$`),
  );
  await expect(page.getByRole("tab", { name: "Vector search", selected: true })).toBeVisible();
});

test("a collection's admin changes its method from its Library menu, on its address", async ({ page }) => {
  await installApi(page);
  const sent = await serve(page, SCAN);
  await page.goto(`/documents?collection=${COLLECTION}`);
  await page.getByRole("button", { name: `Actions for ${COLLECTION}` }).click();
  await page.getByRole("menuitem", { name: "Settings…" }).click();
  const settings = page.getByRole("dialog", { name: `Settings · ${COLLECTION}` });
  await settings.getByRole("tab", { name: "Vector search" }).click();
  const table = settings.getByRole("table", { name: "Documents" });
  await expect(table).toContainText("Serving the scan");

  await table.getByRole("button", { name: CHANGE }).click();
  const change = page.getByRole("dialog", { name: CHANGE });
  await change.getByRole("radio", { name: "Graph index (HNSW)" }).click();
  await expect(change.getByRole("button", { name: "Confirm" })).not.toHaveAttribute("aria-disabled");
  await change.getByRole("button", { name: "Confirm" }).click();
  await expect(change).toBeHidden();
  await expect(table).toContainText("Building: 0 of 1,200,000 chunks");
  expect(sent.map((b) => [b.namespace, b.method, b.dry_run])).toEqual([
    [COLLECTION, "hnsw", true],
    [COLLECTION, "hnsw", false],
  ]);
});

test("a collection's refused status reads in the server's words", async ({ page }) => {
  await installApi(page);
  await serve(page, SCAN);
  // A recorded refusal of a collection the caller holds no role on, which reads the same
  // whether or not the collection exists.
  const refusal = `role VIEWER required; principal has [] (no per-namespace grant elevates). To hold it: a grant from an admin of 'dev/${COLLECTION}', or a token minted with VIEWER on it.`;
  await page.route("**/v1/knowledge.vector_search_status", (route) =>
    route.fulfill({ status: 403, json: { detail: { code: "AUTH_INSUFFICIENT", message: refusal } } }),
  );
  await page.goto(`/library?collection=${COLLECTION}&settings_tab=vector_search`);
  const settings = page.getByRole("dialog", { name: `Settings · ${COLLECTION}` });
  await expect(settings.getByRole("tab", { name: "Vector search", selected: true })).toBeVisible();
  const panel = settings.getByRole("tabpanel", { name: "Vector search" });
  await expect(panel).toHaveText(refusal);
  await expect(panel.getByRole("table")).toHaveCount(0);
  await expect(panel.getByRole("button")).toHaveCount(0);
});
