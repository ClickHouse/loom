import { expect, test, type Locator, type Page } from "@playwright/test";
import { installApi } from "./fixtures";

// Library → Sources, a rolling Drive source read with the namespace's shared credential:
// its details keep the age of its oldest copy below its window, its row says the purge a
// revoked credential started and when it ended, and an org admin's terms attestation lifts
// its 30-day limit. The fake server answers the list and inspect from one state, which a
// step changes before the page reads it again, as the upstream and the governance worker
// would.

const NAME = "acme-decks";
const DAY_S = 86_400;
const DUE = "2026-12-01T10:30:00Z";
const PURGED = "2026-12-01T10:05:00Z";
const ATTESTED = "2026-12-02T09:00:00Z";
const WINDOW = 28;

type Json = Record<string, unknown>;

const SYNC: Json = {
  requested_at: "",
  last_synced_at: "2026-12-01T09:30:00Z",
  status: "ok",
  documents_seen: 12,
  changed: 12,
  removed: 0,
  unconverted: 0,
  unconverted_reasons: {},
  skipped: 0,
  error: "",
};

/** The source as the list and inspect answer it, its sync as the step left it. */
function entry(state: { sync: Json; attestedAt: string }): Json {
  return {
    name: NAME,
    kind: "gdrive",
    credential_mode: "shared",
    access: "namespace",
    config: {},
    created_by: "e2e@example.com",
    created_at: "2026-11-01T00:00:00Z",
    items: [{ type: "folder", id: "1AbCdEfGhIjKlMnOp" }],
    kind_options: { rolling_days: WINDOW, rolling_rederive: true },
    terms_attested_at: state.attestedAt,
    removal_purges: state.attestedAt === "",
    paused: false,
    sync: { ...SYNC, ...state.sync },
  };
}

/** The value a definition list beside `label` holds, inside `scope`. */
const valueOf = (scope: Locator, label: string) => scope.locator(`dt:text-is("${label}") + dd`);

/** The source's details, opened from its row, checked, then closed. */
async function inDetails(page: Page, check: (details: Locator) => Promise<void>): Promise<void> {
  await page.getByRole("button", { name: NAME, exact: true }).click();
  const details = page.getByRole("dialog", { name: NAME });
  await expect(valueOf(details, "Last sync")).toBeVisible();
  await check(details);
  await page.keyboard.press("Escape");
  await expect(details).toHaveCount(0);
}

/** The source's row in the list. */
const rowOf = (page: Page) =>
  page
    .locator("li")
    .filter({ has: page.getByRole("button", { name: NAME, exact: true }) })
    .last();

test("a rolling Drive source keeps no copy past its window, purges its copies when its credential is revoked, and an attestation lifts the limit", async ({
  page,
}) => {
  const state = { sync: { max_derived_age_s: 25 * DAY_S } as Json, attestedAt: "" };
  const updates: Json[] = [];
  await installApi(page, { knowledgeSources: [] });
  await page.route("**/v1/knowledge.source.list", (route) =>
    route.fulfill({ json: { enabled: true, sources: [entry(state)] } }),
  );
  await page.route("**/v1/knowledge.source.inspect", (route) =>
    route.fulfill({ json: { ...entry(state), documents: [], exclusions: [] } }),
  );
  await page.route("**/v1/knowledge.source.update", (route) => {
    const body = route.request().postDataJSON() as Json;
    updates.push(body);
    state.attestedAt = ATTESTED;
    return route.fulfill({ json: { name: NAME, changed: true } });
  });
  await page.goto("/library?sources=open");
  await expect(page.getByRole("button", { name: NAME, exact: true })).toBeVisible();

  // The oldest copy is younger than the window, and the details say the terms' limit.
  await inDetails(page, async (details) => {
    await expect(valueOf(details, "Derived copies")).toHaveText(`Copies re-derived before they are ${WINDOW} days old`);
    await expect(valueOf(details, "Copy age")).toHaveText("Oldest copy derived 25 days ago");
    await expect(valueOf(details, "Terms")).toHaveText("Derived copies kept at most 30 days");
  });

  // A copy that could not be derived again was removed, and the oldest stays younger.
  state.sync = { max_derived_age_s: 26 * DAY_S, purged_unrederived: 1 };
  await page.reload();
  await inDetails(page, async (details) => {
    await expect(valueOf(details, "Copy age")).toHaveText(
      "Oldest copy derived 26 days ago; 1 removed before they were re-derived",
    );
  });

  // The upstream revokes the credential: the row says the purge is due, then that it ran.
  state.sync = {
    revocation: { state: "pending", learned_at: "2026-12-01T09:40:00Z", due_by: DUE },
  };
  await page.reload();
  await expect(rowOf(page)).toContainText("Purging after revocation, due");
  state.sync = {
    revocation: {
      state: "done",
      learned_at: "2026-12-01T09:40:00Z",
      due_by: DUE,
      done_at: PURGED,
      purged: 12,
    },
  };
  await page.reload();
  await expect(rowOf(page)).toContainText("Purged");
  await expect(rowOf(page)).not.toContainText("Purging after revocation");

  // An org admin records the content owner's permission: sent only once it is confirmed.
  state.sync = { max_derived_age_s: 3 * DAY_S };
  await page.reload();
  await page.getByRole("button", { name: `Actions for ${NAME}` }).click();
  await page.getByRole("menuitem", { name: "Record terms attestation" }).click();
  const dialog = page.getByRole("dialog", { name: `Terms attestation · ${NAME}` });
  await expect(dialog.getByLabel("Reference")).toBeFocused();
  await dialog.getByLabel("Reference").fill("contract 12");
  const record = dialog.getByRole("button", { name: "Record" });
  await expect(record).toHaveAttribute("aria-disabled", "true");
  await record.click();
  expect(updates).toEqual([]);
  await dialog.getByRole("checkbox", { name: "I hold the content owner's written permission" }).check();
  await record.click();
  await expect(dialog).toHaveCount(0);
  expect(updates).toEqual([
    {
      org: expect.any(String),
      namespace: expect.any(String),
      name: NAME,
      kind_options: { terms_attestation: { reference: "contract 12" } },
    },
  ]);
  await inDetails(page, async (details) => {
    await expect(valueOf(details, "Terms")).toHaveText("No limit (attested Dec 2, 2026)");
  });
});
