// A namespace's Vector search settings, opened from the address Health links: a table a
// class with a row a scope, the change dialog's dry run of the shared memories' clusters,
// Cancel and Confirm, the bodies sent, and their build followed to its end as the status is
// read again. A viewer reads the rows with no Change, and Health's namespace section links
// a scope past its threshold to the same settings, whose dialog opens on the recommended
// method. A collection's admin changes its method from its Library menu on its `col-`
// address and follows its build, a refused status of a collection reads in the server's
// words, and a server that ignores the class leaves Confirm disabled. The status and set
// answers are routed after `installApi`, whose catch-all they override, and record what
// was sent.
import fs from "node:fs";
import { expect, test, type Page } from "@playwright/test";
import { installApi, mineAs, NAMESPACE, posted } from "./fixtures";

const SETTINGS = `/spaces?namespace=${NAMESPACE}&settings=open&settings_tab=vector_search`;
const CHANGE = "Change method: Documents, Whole namespace";
const SHARED = "Change method: Memory, Shared memories";
// The collection `installApi` lists with an admin role.
const COLLECTION = "col-handbook";

// The answers a build of clusters reads through, and the lines the dashboard draws of each:
// the copy, the phase and the method searches use (shared with the unit tests).
const PROGRESS = JSON.parse(
  fs.readFileSync(new URL("../src/lib/vectorStatusProgress.fixture.json", import.meta.url), "utf8"),
) as { statuses: Record<string, unknown>[]; lines: string[][] };

type Scope = Record<string, unknown>;

/** A status of one class whose one scope is `scope`, over the whole namespace's scan. */
function status(vectorClass: string, scope: Scope = {}): Record<string, unknown> {
  return {
    classes: [
      {
        vector_class: vectorClass,
        default: "codes_first",
        exact_tables: [],
        embedding_model: "text-embedding-3-small",
        embedding_dim: 1536,
        vector_copy: null,
        scopes: [
          {
            scope: "",
            label: "",
            configured: "codes_first",
            serving: "codes_first",
            phase: "ready",
            source: "default",
            reason: "",
            detail: "",
            refused: {},
            threshold: null,
            ...scope,
          },
        ],
      },
    ],
    can_change_defaults: false,
    org_budget: null,
  };
}

const SCAN = status("documents");

/** The scan status with memory's shared scope beside the documents, over `shared`. */
function withShared(shared: Scope = {}): Record<string, unknown> {
  const [memory] = status("memory", { scope: "shared", ...shared }).classes as unknown[];
  return { ...SCAN, classes: [...(SCAN.classes as unknown[]), memory] };
}

// The shared memories' clusters build, as the status answers it once the change is set:
// queued, then clustering with the share of the copy's rows moved, then serving with the
// clusters of the serving generation; and the line the row shows of each.
const SHARED_BUILD: [Record<string, unknown>, string][] = [
  [
    withShared({ configured: "ivf", source: "override", phase: "queued", reason: "not_built" }),
    "Waiting for a build slot",
  ],
  [
    withShared({ configured: "ivf", source: "override", phase: "clustering", reason: "building", progress: 42 }),
    "Clustering 42%",
  ],
  [withShared({ configured: "ivf", serving: "ivf", source: "override", clusters: 812 }), "Serving IVF, 812 clusters"],
];

// What a change to clusters takes.
const DRY_RUN = {
  method: "ivf",
  partitions: 1,
  parts: 0,
  table_parts: 0,
  part_budget: 0,
  memory_bytes: 0,
  storage_bytes: 8_053_063_680,
  build_seconds: 1_740,
  rebuild_seconds: 1_740,
  cold_load_seconds: 0,
  p95_ms: 41,
  cpu_ms_per_search: 63,
  clusters: 812,
  warnings: [],
};

/**
 * Answers `namespace.get` for any namespace, the status with `first` until a change is
 * confirmed and then with each of `after` in turn, its last for good, and a dry run with
 * the status unchanged and `answer` beside it; the set bodies, in order.
 */
async function serve(
  page: Page,
  first: Record<string, unknown>,
  {
    after = PROGRESS.statuses,
    answer = {},
  }: { after?: Record<string, unknown>[]; answer?: Record<string, unknown> } = {},
): Promise<Record<string, unknown>[]> {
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
  let changed = false;
  let reads = 0;
  const sent: Record<string, unknown>[] = [];
  await page.route("**/v1/knowledge.vector_search_status", (route) => {
    if (!changed) return route.fulfill({ json: first });
    const next = after[Math.min(reads, after.length - 1)];
    reads += 1;
    return route.fulfill({ json: next });
  });
  await page.route("**/v1/knowledge.vector_search_set", (route) => {
    // Every call names the dashboard as its consumer; the rest is what the control chose.
    const { consumer: _consumer, ...body } = posted(route);
    sent.push(body);
    if (!body.dry_run) changed = true;
    return route.fulfill({
      json: { ...first, dry_run: { ...DRY_RUN, method: body.method }, changed: !body.dry_run, ...answer },
    });
  });
  return sent;
}

test("an admin prices the shared memories' clusters, cancels, then confirms and follows the build", async ({
  page,
}) => {
  await page.clock.install();
  await installApi(page);
  const sent = await serve(page, withShared(), { after: SHARED_BUILD.map(([answer]) => answer) });
  await page.goto(SETTINGS);
  const settings = page.getByRole("dialog", { name: `Settings · ${NAMESPACE}` });
  await expect(settings.getByRole("tab", { name: "Vector search", selected: true })).toBeVisible();
  const memory = settings.getByRole("region", { name: "Memory" });
  const table = memory.getByRole("table", { name: "Memory" });
  await expect(table).toContainText("Compressed scan");
  await expect(table).toContainText("Class default");

  await table.getByRole("button", { name: SHARED }).click();
  let change = page.getByRole("dialog", { name: SHARED });
  // The pick starts on what the scope holds, which sends nothing.
  await expect(change.getByRole("region", { name: "Dry run" })).toContainText("This is what the scope holds.");
  await expect(change.getByRole("button", { name: "Confirm" })).toHaveAttribute("aria-disabled", "true");
  await change.getByRole("radio", { name: "Clusters (IVF)" }).click();
  const figures = change.getByRole("region", { name: "Dry run" });
  await expect(figures).toContainText("7.5 GiB");
  await expect(figures.locator("dt:text-is('Clusters') + dd")).toHaveText("812");
  await change.getByRole("button", { name: "Cancel" }).click();
  await expect(change).toBeHidden();
  const target = { org: "dev", namespace: NAMESPACE, vector_class: "memory", scope: "shared", method: "ivf" };
  expect(sent).toEqual([{ ...target, dry_run: true }]);
  await expect(table).toContainText("Compressed scan");

  await table.getByRole("button", { name: SHARED }).click();
  change = page.getByRole("dialog", { name: SHARED });
  await change.getByRole("radio", { name: "Clusters (IVF)" }).click();
  await expect(change.getByRole("button", { name: "Confirm" })).not.toHaveAttribute("aria-disabled");
  await change.getByRole("button", { name: "Confirm" }).click();
  await expect(change).toBeHidden();
  expect(sent).toEqual([
    { ...target, dry_run: true },
    { ...target, dry_run: true },
    { ...target, dry_run: false },
  ]);

  // Read again every 10 s while the clusters build, then no more.
  for (const [i, [, line]] of SHARED_BUILD.entries()) {
    if (i > 0) await page.clock.runFor(10_000);
    await expect(table).toContainText(line);
  }
});

test("a viewer reads the rows and is offered no change", async ({ page }) => {
  await installApi(page, { viewer: true, mine: mineAs("viewer") });
  const sent = await serve(page, SCAN);
  await page.goto(SETTINGS);
  const section = page.getByRole("region", { name: "Vector search" });
  await expect(section.getByRole("table", { name: "Documents" })).toContainText("Compressed scan");
  await expect(section.getByRole("button")).toHaveCount(0);
  expect(sent).toEqual([]);
});

test("Health's namespace section links a scope past its threshold to its settings", async ({ page }) => {
  await installApi(page);
  const sent = await serve(
    page,
    status("documents", {
      threshold: {
        threshold_state: "report",
        evaluated_method: "codes_first",
        share: 0.85,
        binding: "vector_rows",
        recommended: ["ivf", "hnsw"],
        scope_vectors: 1_200_000,
        projected_p95_ms: 213,
        cpu_ms_per_search: 425,
        filtered_share: 0.04,
        scan_cpu_share: 0.31,
        rate_source: "ledger",
        flags: ["method_threshold_passed"],
        evaluated_at: "2026-01-01T00:00:00Z",
      },
    }),
  );
  await page.goto(`/admin/health?tab=namespace&namespace=${NAMESPACE}`);
  await expect(
    page.getByText(/^Documents · Whole namespace: 85% of the compressed scan row threshold\./),
  ).toContainText("Recommended: Clusters (IVF), Graph index (HNSW).");
  await page.getByRole("link", { name: "Review in Vector search" }).click();
  await expect(page).toHaveURL(
    new RegExp(`/spaces\\?namespace=${NAMESPACE}&settings=open&settings_tab=vector_search$`),
  );
  const settings = page.getByRole("dialog", { name: `Settings · ${NAMESPACE}` });
  await expect(settings.getByRole("tab", { name: "Vector search", selected: true })).toBeVisible();

  // The change opens on the first recommended method, priced at once.
  await settings.getByRole("button", { name: CHANGE }).click();
  const change = page.getByRole("dialog", { name: CHANGE });
  await expect(change.getByRole("radio", { name: "Clusters (IVF)" })).toBeChecked();
  await expect(change.getByRole("button", { name: "Confirm" })).not.toHaveAttribute("aria-disabled");
  expect(sent).toEqual([{ org: "dev", namespace: NAMESPACE, method: "ivf", dry_run: true }]);
});

test("a collection's admin changes its method from its Library menu, on its address, and follows the build", async ({
  page,
}) => {
  await page.clock.install();
  await installApi(page);
  const sent = await serve(page, SCAN);
  await page.goto(`/documents?collection=${COLLECTION}`);
  await page.getByRole("button", { name: `Actions for ${COLLECTION}` }).click();
  await page.getByRole("menuitem", { name: "Settings…" }).click();
  const settings = page.getByRole("dialog", { name: `Settings · ${COLLECTION}` });
  await settings.getByRole("tab", { name: "Vector search" }).click();
  const documents = settings.getByRole("region", { name: "Documents" });
  await expect(documents.getByRole("table", { name: "Documents" })).toContainText("Compressed scan");

  await documents.getByRole("button", { name: CHANGE }).click();
  const change = page.getByRole("dialog", { name: CHANGE });
  await change.getByRole("radio", { name: "Clusters (IVF)" }).click();
  await expect(change.getByRole("button", { name: "Confirm" })).not.toHaveAttribute("aria-disabled");
  await change.getByRole("button", { name: "Confirm" }).click();
  await expect(change).toBeHidden();
  expect(sent.map((b) => [b.namespace, b.method, b.dry_run])).toEqual([
    [COLLECTION, "ivf", true],
    [COLLECTION, "ivf", false],
  ]);

  // Read again every 10 s while the copy fills and the clusters build, then no more.
  for (const [i, lines] of PROGRESS.lines.entries()) {
    if (i > 0) await page.clock.runFor(10_000);
    for (const line of lines) await expect(documents).toContainText(line);
  }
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

test("a server that ignores the class sent leaves Confirm disabled", async ({ page }) => {
  await installApi(page);
  const sent = await serve(page, status("memory", { scope: "shared" }), {
    answer: { ignored_args: ["vector_class", "scope"] },
  });
  await page.goto(SETTINGS);
  const settings = page.getByRole("dialog", { name: `Settings · ${NAMESPACE}` });
  const name = "Change method: Memory, Shared memories";
  await settings.getByRole("button", { name }).click();
  const change = page.getByRole("dialog", { name });
  await change.getByRole("radio", { name: "Graph index (HNSW)" }).click();
  await expect(change.getByRole("alert")).toHaveText(
    "This server does not take a class or scope yet; nothing was changed.",
  );
  await expect(change.getByRole("button", { name: "Confirm" })).toHaveAttribute("aria-disabled", "true");
  expect(sent).toEqual([
    { org: "dev", namespace: NAMESPACE, vector_class: "memory", scope: "shared", method: "hnsw", dry_run: true },
  ]);
});
