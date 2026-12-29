import { expect, test, type Locator, type Page } from "@playwright/test";
import { installApi, isRecord } from "./fixtures";
import { journeyAnswer, journeyRefusal } from "./sourceSetupSteps";

// A rolling Drive source read with the namespace's shared credential, from its add to an
// org admin's terms attestation: Library → Sources adds it with its mining switch off, its
// contract shows the terms' 30-day ceiling and its 28-day window, and its details say what
// turning mining on purges; its details keep the age of its oldest copy below the window;
// its row says the purge a revoked credential started and when it ended, and Holds and
// erasures lists the purge's receipt; Regression suites refuses to pin one of its
// documents; and the attestation lifts the ceiling. Every answer and refusal another plane
// serves is a `journeys/` file, which `tests/unit/test_journey_fixtures.py` holds to its
// op's output model or to the server's error body for its reason; the fake server answers
// from the step's, as the upstream, the governance worker and the suite store would leave
// them.

const NAME = "acme-decks";
const FOLDER = "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOp";
const KEY = '{"type": "service_account", "private_key": "example-key"}';
const SUITE = "decks";
const WINDOW = 28;
const REFERENCE = "contract 12";
const ATTESTED = "2026-12-02T09:00:00Z";
// The mining switch's label, and what it says under it for a rolling source.
const MINING = "Mine decisions from these documents";
const ROLLING_MINING =
  "On: decisions and what is derived from them are purged with the window, even when confirmed. Needs a window of at least 4 days.";
// The refusal `knowledge.suites.publish` answers a pin of a rolling source's document.
const PIN_ROLLING = journeyRefusal("rolling-drive-pin-refused.json");

type Json = Record<string, unknown>;

/** The source's entry in the `journeys/` list answer `file`. */
function listedIn(file: string): Json {
  const [row] = journeyAnswer(file).sources as Json[];
  return row;
}

/** The source's card, before or after the attestation. */
const cardAnswer = (attested: boolean) =>
  journeyAnswer(attested ? "rolling-drive-card-attested.json" : "rolling-drive-card.json");

/** The value a definition list beside `label` holds, inside `scope`. */
const valueOf = (scope: Locator, label: string) => scope.locator(`dt:text-is("${label}") + dd`);

/** The details' Overview section. */
const overview = (details: Locator) => details.getByRole("region", { name: "Overview" });

/** The source's details, opened from its row, checked, then closed. */
async function inDetails(page: Page, check: (details: Locator) => Promise<void>): Promise<void> {
  await page.getByRole("button", { name: NAME, exact: true }).click();
  const details = page.getByRole("dialog", { name: NAME });
  await expect(valueOf(details, "Kind")).toBeVisible();
  await check(details);
  await page.keyboard.press("Escape");
  await expect(details).toHaveCount(0);
}

/** The cells of the contract's row of the source's one data set: its mode, its two
 *  ceilings and the admin's choice. */
async function modeRow(details: Locator): Promise<string[]> {
  const row = details
    .getByRole("region", { name: "Contract" })
    .getByRole("table", { name: "Mode per data set" })
    .getByRole("row", { name: /^documents/ });
  return row.getByRole("cell").allInnerTexts();
}

/** The source's row in the list. */
const rowOf = (page: Page) =>
  page
    .locator("li")
    .filter({ has: page.getByRole("button", { name: NAME, exact: true }) })
    .last();

/** Library → Sources, the source's row shown. */
async function openSources(page: Page): Promise<void> {
  await page.goto("/library?sources=open");
  await expect(page.getByRole("button", { name: NAME, exact: true })).toBeVisible();
}

test("a rolling Drive source keeps no copy past its window, purges every copy with a receipt when its credential is revoked, refuses a pin, and an attestation lifts the ceiling", async ({
  page,
}) => {
  // The list answer the source's latest step leaves ("" before its add), and whether the
  // attestation is recorded.
  const state = { listed: "", attested: false };
  const entry = (): Json => {
    const row = listedIn(state.listed);
    if (!state.attested) return row;
    return {
      ...row,
      // An attested source that sets no window answers none.
      kind_options: journeyAnswer("rolling-drive-attested.json").kind_options,
      terms_attested_at: ATTESTED,
      removal_purges: false,
      contract: (cardAnswer(true).sources as Json[])[0].contract,
    };
  };
  const sent: Record<string, Json[]> = { add: [], update: [], publish: [] };
  const body = (request: { postDataJSON: () => unknown }): Json => {
    const raw: unknown = request.postDataJSON();
    return isRecord(raw) ? raw : {};
  };
  await installApi(page, { knowledgeSources: [] });
  await page.route("**/v1/knowledge.source.parse_links", (route) =>
    route.fulfill({ json: journeyAnswer("rolling-drive-links.json") }),
  );
  await page.route("**/v1/knowledge.source.add", (route) => {
    const asked = body(route.request());
    sent.add.push(asked);
    const answer = journeyAnswer("rolling-drive-check.json");
    if (asked.dry_run === true) return route.fulfill({ json: answer });
    state.listed = "rolling-drive-listed.json";
    return route.fulfill({ json: { ...answer, dry_run: false } });
  });
  await page.route("**/v1/knowledge.source.list", (route) =>
    route.fulfill({
      json: {
        ...journeyAnswer("rolling-drive-listed.json"),
        sources: state.listed ? [entry()] : [],
      },
    }),
  );
  await page.route("**/v1/knowledge.source.inspect", (route) =>
    route.fulfill({ json: { ...entry(), documents: [], exclusions: [] } }),
  );
  await page.route("**/v1/knowledge.catalog", (route) => {
    const answer = cardAnswer(state.attested);
    return route.fulfill({ json: state.listed ? answer : { ...answer, sources: [] } });
  });
  await page.route("**/v1/knowledge.source.update", (route) => {
    sent.update.push(body(route.request()));
    state.attested = true;
    return route.fulfill({ json: journeyAnswer("rolling-drive-attested.json") });
  });
  await page.route("**/v1/audit.list", (route) =>
    body(route.request()).event_type === "knowledge.source.copies_purged"
      ? route.fulfill({ json: journeyAnswer("rolling-drive-purges.json") })
      : route.fallback(),
  );
  await page.route("**/v1/knowledge.suites.get", (route) =>
    body(route.request()).suite === SUITE
      ? route.fulfill({ json: journeyAnswer("rolling-drive-suite.json") })
      : route.fallback(),
  );
  await page.route("**/v1/knowledge.suites.publish", (route) => {
    sent.publish.push(body(route.request()));
    return route.fulfill(PIN_ROLLING);
  });

  // Library → Sources → Add a source adds the shared Drive source. Its mining switch starts
  // off and says what turning it on purges, and the add sends no switch. Its contract shows
  // the terms' 30-day ceiling and the 28-day window its sync keeps.
  await page.goto("/library?sources=open");
  await page.getByRole("button", { name: "Add a source", exact: true }).click();
  const add = page.getByRole("dialog", { name: /^Add a document source/ });
  await add.getByRole("radio", { name: "Google Drive", exact: true }).click();
  await add.getByRole("radio", { name: "Shared credential", exact: true }).click();
  await add.getByLabel(/^Name /).fill(NAME);
  await add.getByLabel(/^Service account key/).fill(KEY);
  await add.getByLabel("Content links (one per line)").fill(FOLDER);
  await expect(add.getByRole("switch", { name: MINING })).not.toBeChecked();
  await expect(add.getByText(ROLLING_MINING)).toBeVisible();
  await add.getByRole("button", { name: "Check", exact: true }).click();
  await expect(add.getByRole("button", { name: "Add source", exact: true })).toBeEnabled();
  await add.getByRole("button", { name: "Add source", exact: true }).click();
  await expect(add).toHaveCount(0);
  expect(sent.add.map((b) => [b.kind, b.name, b.dry_run, b.mine_decisions])).toEqual([
    ["gdrive", NAME, true, undefined],
    ["gdrive", NAME, false, undefined],
  ]);
  await page.getByRole("tab", { name: "Catalogue" }).click();
  const card = page.getByRole("region", { name: NAME });
  await expect(card).toContainText("The design team's slide decks.");
  // The headline names the rung its card computes.
  await expect(card.getByRole("note").first()).toHaveText("none");
  await page.getByRole("tab", { name: "Sources", exact: true }).click();
  await inDetails(page, async (details) => {
    // Mode, capability ceiling, terms ceiling, admin choice: the window is the choice.
    expect(await modeRow(details)).toEqual(["none", "none", "rolling (30 days)", `rolling (${WINDOW} days)`]);
    await expect(details.getByText("Its rolling window sets its mode.")).toBeVisible();
    await expect(valueOf(overview(details), "Derived copies")).toHaveText(
      `Copies re-derived before they are ${WINDOW} days old`,
    );
    await expect(valueOf(overview(details), "Terms")).toHaveText("Derived copies kept at most 30 days");
    await expect(valueOf(details.getByRole("region", { name: "Contract" }), "Terms")).toHaveText("bounded (30 days)");
    const mining = details.getByRole("region", { name: "Decision mining" });
    await expect(mining.getByRole("switch", { name: MINING })).not.toBeChecked();
    await expect(mining.getByText(ROLLING_MINING)).toBeVisible();
    await expect(
      mining.getByText(
        "Off by default: this source keeps copies for a limited window, and decisions mined from it are removed with them.",
      ),
    ).toBeVisible();
  });

  // The oldest copy is younger than the window.
  state.listed = "rolling-drive-aged.json";
  await openSources(page);
  await inDetails(page, async (details) => {
    await expect(valueOf(overview(details), "Copy age")).toHaveText("Oldest copy derived 25 days ago");
  });

  // A copy that could not be derived again was removed, and the oldest stays younger.
  state.listed = "rolling-drive-unrederived.json";
  await openSources(page);
  await inDetails(page, async (details) => {
    await expect(valueOf(overview(details), "Copy age")).toHaveText(
      "Oldest copy derived 26 days ago; 1 removed before they were re-derived",
    );
  });
  const ages = ["rolling-drive-aged.json", "rolling-drive-unrederived.json"].map(
    (file) => Number((listedIn(file).sync as Json).max_derived_age_s) / 86_400,
  );
  expect(Math.max(...ages)).toBeLessThan(WINDOW);

  // The upstream revokes the credential: the row says the purge is due, then that it ran,
  // and Holds and erasures lists its one receipt, naming the source and the revocation.
  state.listed = "rolling-drive-revoking.json";
  await openSources(page);
  await expect(rowOf(page)).toContainText("Purging after revocation, due");
  state.listed = "rolling-drive-revoked.json";
  await openSources(page);
  await expect(rowOf(page)).toContainText("Purged");
  await expect(rowOf(page)).not.toContainText("Purging after revocation");
  const revocation = (listedIn(state.listed).sync as Json).revocation as Json;
  expect(revocation.purged).toBe((listedIn(state.listed).sync as Json).documents_seen);
  await page.goto("/admin/legal-holds?tab=erasures");
  const purges = page.getByRole("region", { name: "Source purges" });
  await expect(purges.getByRole("listitem")).toHaveCount(1);
  await expect(purges.getByRole("listitem")).toContainText(
    `${NAME} (Google Drive): 12 copies deleted for good after its credential was revoked`,
  );

  // Regression suites: pinning the current text of one of its documents is refused, naming
  // the terms, and the suite keeps its revision with the change left to publish.
  await page.goto(`/admin/suites?suite=${SUITE}`);
  await expect(page.getByRole("heading", { level: 1, name: SUITE, exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Actions for deck-review", exact: true }).click();
  await page.getByRole("menuitem", { name: "Pin current evidence", exact: true }).click();
  const publish = page.getByRole("dialog", { name: `Publish ${SUITE}?` });
  await publish.getByRole("button", { name: "Publish", exact: true }).click();
  await expect(page.getByRole("alert").filter({ hasText: String(PIN_ROLLING.json.detail.message) })).toBeVisible();
  expect(sent.publish).toEqual([expect.objectContaining({ suite: SUITE, expected_revision: 2 })]);
  await expect(page.getByRole("button", { name: "Publish (1)", exact: true })).toBeVisible();

  // An org admin records the content owner's permission, sent only once it is confirmed:
  // the terms ceiling is lifted, the admin's choice is no longer the window, and the source
  // keeps no window.
  await openSources(page);
  await page.getByRole("button", { name: `Actions for ${NAME}` }).click();
  await page.getByRole("menuitem", { name: "Record terms attestation" }).click();
  const dialog = page.getByRole("dialog", { name: `Terms attestation · ${NAME}` });
  await expect(dialog.getByLabel("Reference")).toBeFocused();
  await dialog.getByLabel("Reference").fill(REFERENCE);
  const record = dialog.getByRole("button", { name: "Record" });
  await expect(record).toHaveAttribute("aria-disabled", "true");
  await dialog.getByRole("checkbox", { name: "I hold the content owner's written permission" }).check();
  await record.click();
  await expect(dialog).toHaveCount(0);
  expect(sent.update).toEqual([
    expect.objectContaining({
      name: NAME,
      kind_options: { terms_attestation: { reference: REFERENCE } },
    }),
  ]);
  await inDetails(page, async (details) => {
    expect(await modeRow(details)).toEqual(["none", "none", "index", "Use computed"]);
    await expect(valueOf(overview(details), "Terms")).toHaveText("No limit (attested Dec 2, 2026)");
    await expect(valueOf(overview(details), "Derived copies")).toHaveCount(0);
  });
});
