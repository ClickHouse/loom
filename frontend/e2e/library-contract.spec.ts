import { expect, test, type Locator, type Page } from "@playwright/test";
import { violations } from "./axe";
import { catalogPages, installApi, type InstallOptions } from "./fixtures";

// Library → Sources, a worker source's Contract section: Qualify lands its report on the
// section, the Sources row and the Catalogue card alike; a spec revision is qualified from
// Worker profiles and approved with the source's assignment and the revision's whole
// digest; and a server a release behind is told apart. The fake server holds one contract,
// which a recorded request changes for the next read.
const NAME = "tracker";
const ASSIGNED = "a1".repeat(32);
const REVISION = "b2".repeat(32);
const PATTERN = "https://tracker.example.com/i/{id}";
const FAILED = "link_pattern:no_match (fixture issue-7.json)";
const AT = "2026-12-01T09:30:00Z";
const LATER = "2026-12-02T09:30:00Z";
// The first poll reads the source QUALIFY_POLL_MS after the request.
const POLL = { timeout: 25_000 };

const rung = { name: "cache", days: null, ttl_s: 900 };
const proven = (at: string) => ({ declared: true, proven: true, proven_at: at, reason: "" });

function contract(over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    version: 2,
    engine: "worker",
    spec_digest: ASSIGNED,
    words: {
      listing: proven(AT),
      list_changes: { declared: true, proven: false, proven_at: null, reason: "cursor_gap" },
    },
    lag_bounds: { content_s: 900, permissions_s: 3600, discoverability_s: 3600, deletion_s: 86400 },
    terms: { storage: "allowed", bounded_days: null, note: "" },
    credential_mode: "service",
    data_sets: [
      {
        name: "documents",
        mode: {
          computed: rung,
          capability_ceiling: rung,
          terms_ceiling: rung,
          admin_choice: null,
          missing: [],
        },
      },
    ],
    deletion_lag_action: "withhold",
    qualification: { stage: "live", api_version: "2024-06", ran_at: AT, requalify: false },
    qualify_requested_at: null,
    link_pattern: { pattern: PATTERN, proven: false, proven_at: null, reason: FAILED },
    revision: null,
    ...over,
  };
}

/** The report Qualify asks for: every word and the link pattern proven. */
const QUALIFIED = contract({
  words: { listing: proven(LATER), list_changes: proven(LATER) },
  link_pattern: { pattern: PATTERN, proven: true, proven_at: LATER, reason: "" },
  qualification: { stage: "live", api_version: "2024-06", ran_at: LATER, requalify: false },
});

/** The revision's report: its words and link pattern proven, and approvable. */
const REVISED = contract({
  revision: {
    spec_digest: REVISION,
    requested_at: LATER,
    words: { listing: proven(LATER), list_changes: proven(LATER) },
    link_pattern: { pattern: PATTERN, proven: true, proven_at: LATER, reason: "" },
    qualification: { stage: "live", api_version: "2024-06", ran_at: LATER, requalify: false },
    approvable: true,
    refusal: "",
  },
});

const SOURCE = {
  name: NAME,
  kind: "mcp",
  credential_mode: "worker",
  access: "namespace",
  config: {},
  created_by: "e2e@example.com",
  created_at: "2026-11-01T00:00:00Z",
  worker_subject: "sa:fleet:scout",
  managed_by: "e2e@example.com",
  items: [{ id: "page-1" }],
  paused: false,
  sync: {
    requested_at: "",
    last_synced_at: AT,
    status: "ok",
    documents_seen: 3,
    changed: 3,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
};

/** What inspect answers the account that assigned the source: the assignment it sends
 *  back with a revision's digest. */
const HELD = {
  reader: "pages",
  max_documents: 500,
  assignment: {
    ref: "pages-1",
    generation: 3,
    profile_digest: ASSIGNED,
    selection: "selected",
    changed_since: true,
  },
};

function workerProfile(digest: string): Record<string, unknown> {
  return {
    worker_id: "0b7c3f9e-2d4a-4c1b-9a8e-5f6d7c8b9a01",
    profile_digest: digest,
    provisioned_modes: ["live", "snapshot"],
    approved_modes: ["live"],
    provisioned_team_access: false,
    approved_team_access: false,
    enrollment_configured: true,
    approval_active: true,
    approval_generation: "1",
    spec: {
      api_version: "2024-06",
      transport: "http",
      ceiling: "cache",
      data_sets: [{ name: "documents", declared_words: ["listing", "list_changes"], ceiling: "cache" }],
    },
  };
}

/** A qualification that leaves the contract as it was. */
const unchanged = () => contract();

/** The bodies the page sent to one op. */
function sentTo(page: Page, op: string): Record<string, unknown>[] {
  const sent: Record<string, unknown>[] = [];
  page.on("request", (r) => {
    if (r.url().endsWith(`/v1/${op}`)) sent.push(r.postDataJSON() as Record<string, unknown>);
  });
  return sent;
}

/** Answer the source's list, inspect and catalogue card from one contract, `served`
 *  first, which a recorded qualification replaces with `next` (its digest's report).
 *  Registered after the shared fixture, so these routes take precedence. */
async function serveContract(
  page: Page,
  options: InstallOptions,
  next: (digest: string) => Record<string, unknown>,
  first = contract(),
) {
  await installApi(page, { knowledgeSources: [], ...options });
  let served = first;
  await page.route("**/v1/knowledge.source.list", (route) =>
    route.fulfill({ json: { enabled: true, sources: [{ ...SOURCE, contract: served }] } }),
  );
  await page.route("**/v1/knowledge.source.inspect", (route) =>
    route.fulfill({ json: { ...SOURCE, ...HELD, contract: served, documents: [] } }),
  );
  const card = (catalogPages().admin.sources as Record<string, unknown>[])[0];
  await page.route("**/v1/knowledge.catalog", (route) => {
    const fields = (route.request().postDataJSON() as { fields?: string[] }).fields ?? [];
    const named = fields.includes("contract") ? served : null;
    const answer = { ...card, name: NAME, items: [], capabilities: served.words, contract: named };
    return route.fulfill({
      json: { sources: [answer], repository_sets: [], pushed_sets: [], summary: [], next: null },
    });
  });
  if (!options.ignoring?.["knowledge.source.sync_now"])
    await page.route("**/v1/knowledge.source.sync_now", (route) => {
      served = next(String((route.request().postDataJSON() as { profile_digest?: string }).profile_digest ?? ""));
      return route.fulfill({ json: { name: NAME, enabled: true } });
    });
  await page.route("**/v1/knowledge.source.worker_profiles", (route) =>
    route.fulfill({
      json: { status: "ok", profiles: [workerProfile(ASSIGNED), workerProfile(REVISION)] },
    }),
  );
  await page.route("**/v1/knowledge.source.worker_assign", (route) =>
    route.fulfill({ json: { name: NAME, source_id: "s-1", created: false, changed: true } }),
  );
  await page.goto("/library?sources=open");
  await expect(page.getByRole("button", { name: NAME, exact: true })).toBeVisible();
}

/** The value a definition list beside `label` holds, inside `scope`. */
const valueOf = (scope: Locator, label: string) => scope.locator(`dt:text-is("${label}") + dd`);

/** The source's row, its Catalogue card and its Contract section: each one's link pattern
 *  line. The details are opened last and left open. */
async function linkLines(page: Page): Promise<{ row: string; card: string; section: string }> {
  const row = page
    .locator("li")
    .filter({ has: page.getByRole("button", { name: NAME, exact: true }) })
    .last();
  const rowLine = await valueOf(row, "Link pattern").innerText();
  await page.getByRole("tab", { name: "Catalogue" }).click();
  const cardLine = await valueOf(page.getByRole("region", { name: NAME }), "Link pattern").innerText();
  await page.getByRole("tab", { name: "Sources", exact: true }).click();
  await page.getByRole("button", { name: NAME, exact: true }).click();
  const section = page.getByRole("dialog", { name: NAME }).getByRole("region", { name: "Contract" });
  const sectionLine = (await valueOf(section, "Link pattern").innerText()).replace(`${PATTERN} `, "");
  return { row: rowLine, card: cardLine.replace(`${PATTERN} `, ""), section: sectionLine };
}

async function closeDetails(page: Page) {
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: NAME })).toHaveCount(0);
}

// An admin's Qualify: the request carries `qualify` alone, the section reads the source
// until the report lands, and the list and the catalogue read it too, so all three print
// the same link pattern check before and after.
test("Qualify lands one report on the section, the row and the card", async ({ page }) => {
  const asked = sentTo(page, "knowledge.source.sync_now");
  await serveContract(page, {}, () => QUALIFIED);
  const before = await linkLines(page);
  expect(before).toEqual({
    row: `Failed: ${FAILED}`,
    card: `Failed: ${FAILED}`,
    section: `Failed: ${FAILED}`,
  });

  const section = page.getByRole("dialog", { name: NAME }).getByRole("region", { name: "Contract" });
  await section.getByRole("button", { name: "Qualify", exact: true }).click();
  await expect(section.getByRole("status").filter({ hasText: "Checking this source against its spec…" })).toBeVisible();
  await expect(section.getByText("Qualification finished: 2 proven, 0 not proven.")).toBeVisible(POLL);
  expect(asked).toEqual([expect.objectContaining({ name: NAME, qualify: true })]);
  expect(asked[0]).not.toHaveProperty("profile_digest");

  await closeDetails(page);
  const after = await linkLines(page);
  expect(after.row).toMatch(/^Proven /);
  expect(after).toEqual({ row: after.row, card: after.row, section: after.row });
});

// The Revision panel: Worker profiles… → Qualify as a revision sends the other profile's
// digest, the section waits for that digest's report, and Approve sends the assignment
// inspect answered with only the digest changed.
test("a revision qualified from Worker profiles is approved with the held assignment", async ({ page }) => {
  const asked = sentTo(page, "knowledge.source.sync_now");
  const assigned = sentTo(page, "knowledge.source.worker_assign");
  await serveContract(page, {}, (digest) => (digest === REVISION ? REVISED : contract()));
  await page.getByRole("button", { name: NAME, exact: true }).click();
  const details = page.getByRole("dialog", { name: NAME });
  const panel = details.getByRole("region", { name: "Revision" });
  await expect(panel).toContainText("No revision is waiting.");

  await panel.getByRole("button", { name: "Worker profiles…" }).click();
  const profiles = page.getByRole("dialog", { name: `Worker profiles: ${NAME}` });
  await expect(profiles.getByText(`Assigned to ${NAME}`)).toBeVisible();
  await expect(profiles.getByText("Computed ceiling: cache").first()).toBeVisible();
  expect(await violations(page)).toEqual([]);
  await profiles.getByRole("button", { name: `Qualify as a revision of ${NAME}` }).click();
  await expect(profiles).toHaveCount(0);
  expect(asked).toEqual([expect.objectContaining({ name: NAME, qualify: true, profile_digest: REVISION })]);

  await expect(details.getByText("Qualification finished: 2 proven, 0 not proven.")).toBeVisible(POLL);
  await expect(panel).toContainText(`Revision ${REVISION.slice(0, 12)}`);
  await expect(panel.getByText("Approvable: Qualify passed under this digest.")).toBeVisible();
  await panel.getByRole("button", { name: "Approve…" }).click();
  const step = panel.getByRole("group", { name: "Approve this revision?" });
  await expect(step).toContainText(REVISION);
  expect(await violations(page)).toEqual([]);
  await step.getByRole("button", { name: "Approve revision" }).click();
  await expect(details.getByText(`Approved revision ${REVISION.slice(0, 12)}`, { exact: false })).toBeVisible();
  expect(assigned).toEqual([
    {
      consumer: "loom-ui",
      org: "dev",
      namespace: "bench",
      name: NAME,
      worker_subject: SOURCE.worker_subject,
      reader: HELD.reader,
      ref: HELD.assignment.ref,
      generation: HELD.assignment.generation,
      profile_digest: REVISION,
      selection: "selected",
      changed_since: true,
      items: SOURCE.items,
      max_documents: HELD.max_documents,
      paused: false,
    },
  ]);
});

// A server a release behind: one that ignores `qualify` or `profile_digest` is told apart
// and waited on for nothing, and one without the profile list says so.
test("a server a release behind is told apart from one that qualified", async ({ page }) => {
  await serveContract(page, { ignoring: { "knowledge.source.sync_now": ["qualify", "profile_digest"] } }, unchanged);
  await page.getByRole("button", { name: NAME, exact: true }).click();
  const section = page.getByRole("dialog", { name: NAME }).getByRole("region", { name: "Contract" });
  await section.getByRole("button", { name: "Qualify", exact: true }).click();
  await expect(section.getByText(/^Not applied by this server: qualify\./)).toBeVisible();
  await expect(section.getByText("Checking this source against its spec…")).toHaveCount(0);

  await section.getByRole("button", { name: "Worker profiles…" }).click();
  const profiles = page.getByRole("dialog", { name: `Worker profiles: ${NAME}` });
  await profiles.getByRole("button", { name: `Qualify as a revision of ${NAME}` }).click();
  await expect(profiles.getByText(/^Not applied by this server: qualify and profile digest\./)).toBeVisible();
});

test("a server without the profile list says so in the Revision panel's dialog", async ({ page }) => {
  await serveContract(page, { absentOps: ["knowledge.source.worker_profiles"] }, unchanged);
  await page.unroute("**/v1/knowledge.source.worker_profiles");
  await page.getByRole("button", { name: NAME, exact: true }).click();
  const panel = page.getByRole("dialog", { name: NAME }).getByRole("region", { name: "Revision" });
  await panel.getByRole("button", { name: "Worker profiles…" }).click();
  await expect(
    page.getByRole("dialog", { name: `Worker profiles: ${NAME}` }).getByText("Worker profiles are not available"),
  ).toBeVisible();
});

// The Revision panel with an approvable revision and its confirm step, at phone width.
test("the Revision panel's confirm step at phone width", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await serveContract(page, {}, unchanged, REVISED);
  await page.getByRole("button", { name: NAME, exact: true }).click();
  const panel = page.getByRole("dialog", { name: NAME }).getByRole("region", { name: "Revision" });
  await panel.getByRole("button", { name: "Approve…" }).click();
  await expect(panel.getByRole("group", { name: "Approve this revision?" })).toContainText(REVISION);
  expect(await violations(page)).toEqual([]);
});
