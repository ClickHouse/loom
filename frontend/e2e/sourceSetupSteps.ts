// Setting sources up from Library → Sources, one exported function a step: each takes the
// page and the handle `installSourceSetup` returns, drives the step through dialogs over
// the Sources tab, and checks what the step's surface shows and sends. A spec calls these
// functions and never writes one of the steps again.
import * as fs from "node:fs";
import { expect, type Locator, type Page } from "@playwright/test";
import { installApi, isRecord } from "./fixtures";

/** The answer a `journeys/` file holds for its op; `tests/unit/test_journey_fixtures.py`
 *  holds each to the op's output model. */
export function journeyAnswer(file: string): Record<string, unknown> {
  const fixture: unknown = JSON.parse(fs.readFileSync(new URL(`./journeys/${file}`, import.meta.url), "utf8"));
  if (!isRecord(fixture) || !isRecord(fixture.answer)) throw new Error(`${file} holds no answer`);
  return fixture.answer;
}

/** The links Check a link is given: one an exclusion rule keeps out, one no source reads. */
export const CHECKED_LINKS = ["https://github.com/acme/api/issues/7", "https://wiki.example.com/page/42"];

export interface SourceSetup {
  /** Every `/v1/<op>` path the page called, in order. */
  ops: string[];
  /** The body of each source call, by op. */
  sent: Record<string, Record<string, unknown>[]>;
  /** Document loads after the Library's own: a step that navigates away adds one. */
  loads: number;
  /** The sources the list answers; an add appends one. */
  listed: Record<string, unknown>[];
}

const SYNC = {
  requested_at: "",
  last_synced_at: "2026-12-01T09:00:00Z",
  status: "ok",
  documents_seen: 12,
  changed: 12,
  removed: 0,
  unconverted: 0,
  unconverted_reasons: {},
  skipped: 0,
  error: "",
};

/** A shared source the namespace reads, as the list answers it. */
export function listedSource(name: string, kind: string, items: Record<string, unknown>[]): Record<string, unknown> {
  return {
    name,
    kind,
    credential_mode: "shared",
    access: "namespace",
    config: {},
    items,
    include: [],
    created_by: "e2e@example.com",
    created_at: "2026-12-01T08:00:00Z",
    sync: SYNC,
    ...(kind === "slack" ? { channels: [], backfill_days: 0 } : {}),
  };
}

/** One listed source of each native kind, by name. */
export const NATIVE_SOURCES: Record<string, Record<string, unknown>> = {
  "acme-issues": listedSource("acme-issues", "github", [
    { type: "repository", id: "acme/api", owner: "acme", name: "api" },
  ]),
  "acme-wiki": listedSource("acme-wiki", "notion", [{ type: "workspace" }]),
  "acme-chat": {
    ...listedSource("acme-chat", "slack", [{ type: "channel", id: "C0123DSGN" }]),
    channels: [{ id: "C0123DSGN", name: "design", status: "ok" }],
  },
  "acme-tracker": {
    ...listedSource("acme-tracker", "linear", [{ type: "team", id: "eng-team", include: ["issues"] }]),
    teams: [{ id: "eng-team", key: "ENG", name: "Engineering", status: "ok", private: false }],
  },
};

/** Signs the page in as the namespace's admin, answers the source ops from one list, and
 *  opens Library → Sources. `sources`: the list's rows before any step. */
export async function installSourceSetup(page: Page, sources: Record<string, unknown>[] = []): Promise<SourceSetup> {
  const setup: SourceSetup = { ops: [], sent: {}, loads: 0, listed: [...sources] };
  await installApi(page, { knowledgeSources: [], knowledgeRows: 2 });
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/v1/")) setup.ops.push(path);
  });
  await page.route("**/v1/knowledge.source.*", async (route) => {
    const op = new URL(route.request().url()).pathname.replace(/^\/v1\//, "");
    const raw: unknown = route.request().postDataJSON();
    const body = isRecord(raw) ? raw : {};
    (setup.sent[op] ??= []).push(body);
    const name = String(body.name ?? "");
    const row = setup.listed.find((s) => s.name === name);
    switch (op) {
      case "knowledge.source.list":
        return route.fulfill({ json: { sources: setup.listed, enabled: true, accepts_sources: true } });
      case "knowledge.source.add": {
        const kind = String(body.kind ?? "");
        const answer =
          kind === "github"
            ? { ...journeyAnswer("github-check.json"), name }
            : {
                ...journeyAnswer("github-check.json"),
                name,
                kind,
                items: [],
                probe: { documents: 3, more: false, sample: [] },
              };
        if (body.dry_run === true) return route.fulfill({ json: answer });
        // The server answers a repository item with its `owner/name` id.
        const items = (Array.isArray(body.items) ? body.items.filter(isRecord) : []).map((item) =>
          item.type === "repository" ? { id: `${item.owner}/${item.name}`, ...item } : item,
        );
        setup.listed.push(listedSource(name, kind, items));
        return route.fulfill({ json: { ...answer, dry_run: false } });
      }
      case "knowledge.source.inspect":
        return row
          ? route.fulfill({ json: { ...row, documents: [], exclusions: [], rules: [] } })
          : route.fulfill({ status: 404, json: { detail: { code: "NOT_FOUND", message: "No such source." } } });
      case "knowledge.source.update": {
        const answer: Record<string, unknown> = { ...journeyAnswer("source-update.json"), name };
        if (row) row.items = answer.items;
        return route.fulfill({ json: answer });
      }
      case "knowledge.source.sync_now":
        return route.fulfill({ json: { ...journeyAnswer("sync-now.json"), name } });
      case "knowledge.source.locate":
        return route.fulfill({ json: journeyAnswer("check-a-link.json") });
      default:
        return route.fallback();
    }
  });
  await page.goto("/documents?sources=open");
  await expect(page.getByRole("button", { name: "Add a source", exact: true })).toBeVisible();
  page.on("load", () => setup.loads++);
  return setup;
}

/** The page is still the Library with its Sources tab open, and no step loaded another
 *  document: every step ran in dialogs over the tab. */
export async function expectOnSources(page: Page, setup: SourceSetup): Promise<void> {
  await expect.poll(() => new URL(page.url()).searchParams.get("sources")).toBe("open");
  expect(new URL(page.url()).pathname).toBe("/documents");
  expect(setup.loads).toBe(0);
  // Under a dialog the tab is hidden from the accessibility tree, and still on the page.
  await expect(page.getByRole("tab", { name: "Sources", selected: true, includeHidden: true })).toBeVisible();
}

/** The bodies sent to `op` since `from` of them. */
export const sentTo = (setup: SourceSetup, op: string, from = 0) => (setup.sent[op] ?? []).slice(from);

async function openAdd(page: Page): Promise<Locator> {
  await page.getByRole("button", { name: "Add a source", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: /^Add a document source/ });
  await expect(dialog).toBeVisible();
  return dialog;
}

/** Check, then Add source once the check passed; the new row is on the list. */
async function checkAndAdd(page: Page, dialog: Locator, name: string): Promise<void> {
  await dialog.getByRole("button", { name: "Check", exact: true }).click();
  const add = dialog.getByRole("button", { name: "Add source", exact: true });
  await expect(add).toBeEnabled();
  await add.click();
  await expect(dialog).toHaveCount(0);
  await expect(sourceRow(page, name)).toBeVisible();
}

const sourceRow = (page: Page, name: string) =>
  page.getByRole("list", { name: "Document sources" }).getByRole("button", { name, exact: true });

const PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKj34GkxFhD90vcNLYLInFEX6Ppy1tPf9Cnzj4p4WGeKLs1Pt8Qu\n-----END RSA PRIVATE KEY-----";

/** A github source: its App, one repository, and the dry run's checklist before Add. */
export async function addGithubSource(page: Page, setup: SourceSetup): Promise<void> {
  const from = sentTo(setup, "knowledge.source.add").length;
  const dialog = await openAdd(page);
  await dialog.getByRole("radio", { name: "GitHub issues", exact: true }).click();
  await dialog.getByLabel(/^Name /).fill("acme-issues");
  await dialog.getByLabel("App ID (or client ID)").fill("12345");
  await dialog.getByLabel("Installation ID", { exact: true }).fill("67890");
  await dialog.getByLabel(/^App private key/).fill(PEM);
  await dialog.getByLabel(/^Repositories/).fill("acme/api");
  await expect(dialog.getByRole("switch", { name: "Pull requests", exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "Check", exact: true }).click();
  const checks = dialog.getByRole("list", { name: "Checks" });
  await expect(checks.getByRole("listitem")).toHaveText([
    /^Credential: Passed\./,
    /^Repositories: Passed\./,
    /^Issues: Passed\./,
  ]);
  await checkAndAdd(page, dialog, "acme-issues");
  expect(sentTo(setup, "knowledge.source.add", from).map((b) => [b.kind, b.dry_run === true])).toEqual([
    ["github", true],
    ["github", true],
    ["github", false],
  ]);
}

/** A page store source of its whole workspace, with one data source left out. */
export async function addNotionWorkspace(page: Page, setup: SourceSetup): Promise<void> {
  const from = sentTo(setup, "knowledge.source.add").length;
  const dialog = await openAdd(page);
  await dialog.getByRole("radio", { name: "Notion", exact: true }).click();
  await dialog.getByRole("radio", { name: "Shared credential", exact: true }).click();
  await dialog.getByLabel(/^Name /).fill("acme-wiki");
  await dialog.getByRole("switch", { name: "Workspace: everything shared with the integration" }).click();
  await dialog.getByLabel(/^Integration token/).fill("ntn_example_token");
  await dialog.getByLabel("Excluded data sources (one per line)").fill("0123456789abcdef0123456789abcdef");
  await checkAndAdd(page, dialog, "acme-wiki");
  const added = sentTo(setup, "knowledge.source.add", from).at(-1);
  expect(added?.items).toEqual(
    expect.arrayContaining([expect.objectContaining({ type: "workspace" }), expect.anything()]),
  );
}

/** A tracker source of one team, reading the data sets the form offers. */
export async function addLinearTeams(page: Page, setup: SourceSetup): Promise<void> {
  const from = sentTo(setup, "knowledge.source.add").length;
  const dialog = await openAdd(page);
  await dialog.getByRole("radio", { name: "Linear", exact: true }).click();
  await dialog.getByRole("radio", { name: "Shared credential", exact: true }).click();
  await dialog.getByRole("radio", { name: "Teams", exact: true }).click();
  await dialog.getByLabel(/^Name /).fill("acme-tracker");
  await dialog.getByLabel(/^Read-only API key/).fill("lin_api_example");
  await dialog.getByLabel(/^Teams \(/).fill("ENG");
  const sets = dialog.getByRole("group", { name: "Data sets to read" });
  await expect(sets.getByRole("checkbox", { name: "Issues and their comments" })).toBeChecked();
  await expect(sets.getByRole("checkbox", { name: "Customer requests" })).toHaveCount(0);
  await checkAndAdd(page, dialog, "acme-tracker");
  const added = sentTo(setup, "knowledge.source.add", from).at(-1);
  expect(added?.items).toEqual([expect.objectContaining({ type: "team", key: "ENG" })]);
}

/** The source's details, opened from its row. */
export async function openDetails(page: Page, name: string): Promise<Locator> {
  const details = page.getByRole("dialog", { name, exact: true });
  if (!(await details.isVisible())) await sourceRow(page, name).click();
  await expect(details).toBeVisible();
  await expect(details.getByText("Last sync", { exact: true })).toBeVisible();
  return details;
}

/** Edit items over the github source's details: the repository's pull request switch the
 *  add form drew, and a repository added by name. */
export async function editItemsFromDetails(page: Page, setup: SourceSetup): Promise<void> {
  const details = await openDetails(page, "acme-issues");
  await details.getByRole("button", { name: "Edit items and options", exact: true }).click();
  const edit = page.getByRole("dialog", { name: "Edit items · acme-issues" });
  await expect(edit.getByRole("switch", { name: "Pull requests of acme/api" })).toBeVisible();
  await edit.getByLabel(/^Repositories to add/).fill("acme/web");
  await edit.getByRole("button", { name: "Review changes", exact: true }).click();
  await edit.getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(edit).toHaveCount(0);
  await expect(details).toBeVisible();
  expect(sentTo(setup, "knowledge.source.update")).toEqual([
    expect.objectContaining({ name: "acme-issues", add_items: [{ type: "repository", owner: "acme", name: "web" }] }),
  ]);
}

/** Sync now from the details' Last sync row. */
export async function syncNowFromDetails(page: Page, setup: SourceSetup): Promise<void> {
  const details = await openDetails(page, "acme-issues");
  await details.getByRole("button", { name: "Sync now", exact: true }).click();
  const sync = page.getByRole("dialog", { name: "Sync acme-issues now" });
  await sync.getByRole("button", { name: "Request sync", exact: true }).click();
  await expect(sync).toHaveCount(0);
  await expect(details).toBeVisible();
  expect(sentTo(setup, "knowledge.source.sync_now")).toEqual([
    expect.objectContaining({ name: "acme-issues", full: false }),
  ]);
}

/** Check a link in the details' Coverage section: one link an exclusion rule keeps out,
 *  and one no source's link pattern reads. */
export async function checkLinksFromCoverage(page: Page, setup: SourceSetup): Promise<void> {
  const details = await openDetails(page, "acme-issues");
  await details.getByRole("button", { name: "Check a link", exact: true }).click();
  const check = page.getByRole("dialog", { name: "Check a link" });
  await check.getByLabel("Links or addresses, one a line").fill(CHECKED_LINKS.join("\n"));
  await check.getByRole("button", { name: "Check", exact: true }).click();
  const answers = check.getByRole("list", { name: "Answers" });
  await expect(answers.getByRole("listitem")).not.toHaveCount(0);
  await expect(check.getByText("link not recognised: no link form or link pattern here reads it")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(check).toHaveCount(0);
  await expect(details).toBeVisible();
  expect(sentTo(setup, "knowledge.source.locate")).toHaveLength(1);
}

/** Privacy and retention… from the details' Access section, at its Exclusion rules. */
export async function openExclusionRules(page: Page): Promise<void> {
  const details = await openDetails(page, "acme-issues");
  await details.getByRole("button", { name: "Privacy and retention…", exact: true }).click();
  const privacy = page.getByRole("dialog", { name: /Privacy and retention/ });
  await expect(privacy.getByRole("heading", { name: "Exclusion rules" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(privacy).toHaveCount(0);
  await expect(details).toBeVisible();
}

/** Closes the details: the row that opened them is on the list. */
export async function closeDetails(page: Page, name: string): Promise<void> {
  const details = page.getByRole("dialog", { name, exact: true });
  await details.getByRole("button", { name: "Close", exact: true }).last().click();
  await expect(details).toHaveCount(0);
  await expect(sourceRow(page, name)).toBeVisible();
}
