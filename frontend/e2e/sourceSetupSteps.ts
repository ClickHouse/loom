// Setting sources up from Library → Sources, one exported function a step: each takes the
// page and the handle `installSourceSetup` returns, drives the step through dialogs over
// the Sources tab, checks what the step's surface shows and sends, and ends on the list
// with no dialog open. A spec calls these functions and never writes one of the steps again.
import * as fs from "node:fs";
import { expect, type Locator, type Page } from "@playwright/test";
import { installApi, isRecord, NAMESPACE, pickOption, type InstallOptions } from "./fixtures";

type Json = Record<string, unknown>;

/** A `journeys/` file, read afresh each call, so a fixture that changes what it holds
 *  leaves the file's as it was. */
function journeyFile(file: string): Json {
  const fixture: unknown = JSON.parse(fs.readFileSync(new URL(`./journeys/${file}`, import.meta.url), "utf8"));
  if (!isRecord(fixture)) throw new Error(`${file} holds no fixture`);
  return fixture;
}

/** The answer a `journeys/` file holds for its op; `tests/unit/test_journey_fixtures.py`
 *  holds each to the op's output model. */
export function journeyAnswer(file: string): Json {
  const { answer } = journeyFile(file);
  if (!isRecord(answer)) throw new Error(`${file} holds no answer`);
  return answer;
}

/** The refusal a `journeys/` file holds for its op, as `route.fulfill` takes it;
 *  `tests/unit/test_journey_fixtures.py` holds each to the server's error body for its
 *  reason. */
export function journeyRefusal(file: string): { status: number; json: { detail: Json } } {
  const { refusal } = journeyFile(file);
  if (!isRecord(refusal) || typeof refusal.status !== "number" || !isRecord(refusal.detail))
    throw new Error(`${file} holds no refusal`);
  return { status: refusal.status, json: { detail: refusal.detail } };
}

const records = (value: unknown): Json[] => (Array.isArray(value) ? value.filter(isRecord) : []);

/** The restricted collection a source of private channels and customer requests goes to,
 *  as `collection.list` answers it to its administrator. */
export const RESTRICTED_ENTRY: Json = records(journeyAnswer("collections-listed.json").collections)[0];
export const RESTRICTED = { namespace: String(RESTRICTED_ENTRY.namespace), title: String(RESTRICTED_ENTRY.title) };

/** The links Check a link is given: a thread an exclusion rule keeps out, a page no source's
 *  link pattern reads until a spec revision declares one, and a thread a person erasure
 *  keeps out. */
export const LINKS = {
  rule: "https://acme.slack.com/archives/C0123DSGN/p1733050000000100",
  pattern: "https://handbook.example.com/pages/42",
  erased: "https://acme.slack.com/archives/C0123DSGN/p1733050000000200",
};

const ASSIGNED_DIGEST = "a1".repeat(32);
const REVISION_DIGEST = "b2".repeat(32);

/** The card lint's refusal of a description that instructs agents, with its one finding. */
const DESCRIPTION_REFUSED = journeyRefusal("refused-card-description.json");

/** The wiki as the list answers it once an add that picked Observed stored it. */
const OBSERVED_WIKI: Json = records(journeyAnswer("notion-observed-listed.json").sources)[0];

/** One request the page sent to the API. */
export interface Call {
  op: string;
  body: Json;
}

export interface SourceSetup {
  /** The place the Library shows, whose sources the steps add unless one picks another. */
  corpus: string;
  /** Every API request the page sent, in order. */
  calls: Call[];
  /** Document loads after the Library opened: a step that navigates away adds one. */
  loads: number;
  /** Each place's listed sources, by namespace; an add or an assignment appends one. */
  listed: Map<string, Json[]>;
  /** The `journeys/` file the wiki's check answers from: the Who reads paths it offers. */
  wikiCheck: string;
}

/** A Who reads path of the wiki, by what picking it takes: `collection_wide` is the offer
 *  that needs the acknowledgement, `observed` the one that does not. */
export type WhoReads = "collection_wide" | "observed";

export interface SourceSetupOptions {
  /** The place the Library shows (default: the fixture's namespace). */
  corpus?: string;
  /** Each place's sources before any step, by namespace: copied, never changed. */
  sources?: Record<string, Json[]>;
  /** The Library's collections, the restricted one among them (default: that one alone):
   *  read at each list, so a row pushed later is listed from then on. */
  collections?: Json[];
  /** The address opened once the fixtures are in; null opens none. */
  open?: string | null;
  /** More of the shared API fixture's options, for the pages a journey visits besides. */
  api?: InstallOptions;
  /** The paths the wiki's check offers (default: collection-wide alone); with `observed`,
   *  it also offers Observed. */
  wikiPaths?: readonly WhoReads[];
}

/** A source of `kind` as the list answers it: the template row of that kind, named and
 *  holding `items`. */
export function listedRow(kind: string, name: string, items?: Json[]): Json {
  const template = records(journeyAnswer("sources-listed.json").sources).find((s) => s.kind === kind);
  if (!template) throw new Error(`sources-listed.json lists no ${kind} source`);
  return { ...template, name, ...(items ? { items } : {}) };
}

/** What a dry run of an add of `kind` answers: the wiki's from the file `wiki`. */
function checkAnswer(kind: string, wiki: string): Json {
  const file: Record<string, string> = {
    github: "github-check.json",
    linear: "linear-check.json",
    slack: "slack-check.json",
  };
  return journeyAnswer(file[kind] ?? wiki);
}

/** Signs the page in as an administrator of the corpus and of the restricted collection,
 *  with both in the token's claims, answers the source ops of each place from its own list,
 *  and opens Library → Sources. Private channels and customer requests are refused off the
 *  restricted collection, as the server refuses them. */
export async function installSourceSetup(page: Page, opts: SourceSetupOptions = {}): Promise<SourceSetup> {
  const corpus = opts.corpus ?? NAMESPACE;
  const setup: SourceSetup = {
    corpus,
    calls: [],
    loads: 0,
    listed: new Map(Object.entries(opts.sources ?? {}).map(([ns, rows]) => [ns, rows.map((r) => ({ ...r }))])),
    wikiCheck: opts.wikiPaths?.includes("observed") ? "notion-observed-check.json" : "notion-check.json",
  };
  const collections = opts.collections ?? [RESTRICTED_ENTRY];
  await installApi(page, {
    ...opts.api,
    knowledgeSources: [],
    knowledgeRows: 2,
    collections,
    // The token carries the restricted collection's claims from the start, made yet or not.
    claims: [...new Set([NAMESPACE, corpus, RESTRICTED.namespace, ...collections.map((c) => String(c.namespace))])],
  });
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (!path.startsWith("/v1/")) return;
    let body: Json = {};
    try {
      const raw: unknown = request.postDataJSON();
      if (isRecord(raw)) body = raw;
    } catch {
      /* not JSON */
    }
    setup.calls.push({ op: path.slice("/v1/".length), body });
  });
  page.on("load", () => setup.loads++);
  const listed = (ns: string) => {
    const rows = setup.listed.get(ns) ?? [];
    setup.listed.set(ns, rows);
    return rows;
  };
  // Check a link answers each entry from what the place holds now: an approved revision
  // reads the page's link pattern, and a let-back stores the thread again.
  const located = new Map<string, unknown>(
    [
      ...records(journeyAnswer("check-a-link.json").entries),
      ...records(journeyAnswer("check-a-link-erased.json").entries),
    ].map((e) => [String(e.entry), e]),
  );
  const locateFrom = (file: string) => {
    for (const e of records(journeyAnswer(file).entries)) located.set(String(e.entry), e);
  };
  await page.route("**/v1/grants.list", (route) => route.fulfill({ json: journeyAnswer("grants-listed.json") }));
  await page.route("**/v1/namespace.get", (route) => {
    const ns = String((route.request().postDataJSON() as Json).namespace ?? "");
    const answer = journeyAnswer(ns === RESTRICTED.namespace ? "namespace-restricted.json" : "namespace-standard.json");
    return route.fulfill({ json: { ...answer, namespace: ns } });
  });
  await page.route("**/v1/erasure.suppressions_remove", (route) => {
    locateFrom("check-a-link-let-back.json");
    return route.fulfill({ json: journeyAnswer("suppressions-remove.json") });
  });
  await page.route("**/v1/knowledge.source.*", async (route) => {
    const op = new URL(route.request().url()).pathname.replace(/^\/v1\//, "");
    const raw: unknown = route.request().postDataJSON();
    const body = isRecord(raw) ? raw : {};
    const ns = String(body.namespace ?? "");
    const name = String(body.name ?? "");
    const row = listed(ns).find((s) => s.name === name);
    switch (op) {
      case "knowledge.source.list":
        return route.fulfill({ json: { ...journeyAnswer("sources-listed.json"), sources: listed(ns) } });
      case "knowledge.source.add": {
        const kind = String(body.kind ?? "");
        const options = isRecord(body.kind_options) ? body.kind_options : {};
        const asked = records(body.items).some(
          (i) => Array.isArray(i.include) && i.include.includes("customer_requests"),
        );
        if (ns !== RESTRICTED.namespace && options.private_channels)
          return route.fulfill(journeyRefusal("refused-private-channels.json"));
        if (ns !== RESTRICTED.namespace && asked)
          return route.fulfill(journeyRefusal("refused-customer-requests.json"));
        const answer = { ...checkAnswer(kind, setup.wikiCheck), name, kind, namespace: ns };
        if (body.dry_run === true) return route.fulfill({ json: answer });
        // The server answers a repository item with its `owner/name` id.
        const items = records(body.items).map((item) =>
          item.type === "repository" ? { id: `${item.owner}/${item.name}`, ...item } : item,
        );
        // An add that sends Observed's access stores the source with it.
        if (body.access === OBSERVED_WIKI.access) {
          listed(ns).push({ ...OBSERVED_WIKI, name, items });
          const stored = journeyAnswer("notion-observed-added.json");
          return route.fulfill({ json: { ...stored, name, kind, namespace: ns, items } });
        }
        listed(ns).push(listedRow(kind, name, items));
        return route.fulfill({ json: { ...answer, items, dry_run: false } });
      }
      case "knowledge.source.inspect": {
        if (!row)
          return route.fulfill({ status: 404, json: { detail: { code: "NOT_FOUND", message: "No such source." } } });
        // What inspect answers besides the list row, with the row laid over it:
        // `test_journey_fixtures.py` holds every field a row holds to the inspect model.
        const extras = journeyAnswer(row.credential_mode === "worker" ? "worker-inspect.json" : "source-inspect.json");
        return route.fulfill({ json: { ...extras, ...row } });
      }
      case "knowledge.source.update": {
        // The confirm answers the source's channels as stored after it: the list lists those.
        if (Array.isArray(body.confirm_channels)) {
          const confirmed: Json = { ...journeyAnswer("channels-confirmed.json"), name };
          if (row) row.channels = confirmed.channels;
          return route.fulfill({ json: confirmed });
        }
        // The card lint refuses a description that instructs agents, as the server does.
        if (typeof body.description === "string") {
          if (/\bagents? (must|should)\b/i.test(body.description)) return route.fulfill(DESCRIPTION_REFUSED);
          const saved = journeyAnswer("source-card-saved.json");
          return route.fulfill({
            json: { ...saved, name, card: { ...(saved.card as Json), description: body.description } },
          });
        }
        const answer: Json = { ...journeyAnswer("source-update.json"), name };
        if (row) row.items = answer.items;
        return route.fulfill({ json: answer });
      }
      case "knowledge.source.sync_now": {
        // A qualification of the revision's digest lands its report on the contract.
        if (row && body.qualify === true && body.profile_digest === REVISION_DIGEST)
          row.contract = journeyAnswer("worker-revision.json").contract;
        // A pass of a source whose spec reads the page's link pattern indexes the page.
        else if (row && isRecord(row.contract) && row.contract.link_pattern) locateFrom("check-a-link-indexed.json");
        return route.fulfill({ json: { ...journeyAnswer("sync-now.json"), name } });
      }
      case "knowledge.source.set_rules": {
        if (body.dry_run === true)
          return route.fulfill({ json: { ...journeyAnswer("rules-remove-preview.json"), name } });
        // The removal answers the rules the source keeps.
        const removed: Json = { ...journeyAnswer("rules-removed.json"), name };
        if (row) row.rules = removed.rules;
        return route.fulfill({ json: removed });
      }
      case "knowledge.source.locate": {
        // Every link a step sends has its answer in a journeys file: one that has none
        // answers null, which the step's check of the answer fails on.
        const entries = Array.isArray(body.entries) ? body.entries.map((e) => located.get(String(e)) ?? null) : [];
        return route.fulfill({ json: { entries } });
      }
      case "knowledge.source.worker_profiles":
        return route.fulfill({ json: journeyAnswer("worker-profiles.json") });
      case "knowledge.source.worker_assign_preview":
        return route.fulfill({ json: { ...journeyAnswer("worker-assign-preview.json"), name } });
      case "knowledge.source.worker_assign": {
        if (row && body.profile_digest === REVISION_DIGEST) {
          // The approval answers the source's contract: the revision's, whose link pattern
          // reads the page.
          const approved: Json = { ...journeyAnswer("worker-assign-approved.json"), name };
          row.contract = approved.contract;
          locateFrom("check-a-link-approved.json");
          return route.fulfill({ json: approved });
        }
        if (!row) listed(ns).push(listedRow("mcp", name, records(body.items)));
        return route.fulfill({ json: { ...journeyAnswer("worker-assign.json"), name, created: !row } });
      }
      default:
        return route.fallback();
    }
  });
  if (opts.open !== null) await openLibrarySources(page, setup, opts.open ?? "/documents?sources=open");
  return setup;
}

/** Opens Library → Sources at `address`, and counts document loads from there. */
export async function openLibrarySources(page: Page, setup: SourceSetup, address: string): Promise<void> {
  await page.goto(address);
  await expect(page.getByRole("button", { name: "Add a source", exact: true })).toBeVisible();
  setup.loads = 0;
}

/** The page is still the Library with its Sources tab open, no step loaded another
 *  document and no dialog is left open: every step ran in dialogs over the tab. */
export async function expectOnSources(page: Page, setup: SourceSetup): Promise<void> {
  await expect.poll(() => new URL(page.url()).searchParams.get("sources")).toBe("open");
  expect(new URL(page.url()).pathname).toBe("/documents");
  expect(setup.loads).toBe(0);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByRole("tab", { name: "Sources", selected: true })).toBeVisible();
}

/** The bodies sent to `op` since `from` of them. */
export const sentTo = (setup: SourceSetup, op: string, from = 0): Json[] =>
  setup.calls
    .filter((c) => c.op === op)
    .map((c) => c.body)
    .slice(from);

/** The calls that name the source `name`. */
export const callsFor = (setup: SourceSetup, name: string): Call[] => setup.calls.filter((c) => c.body.name === name);

const sourceRow = (page: Page, name: string) =>
  page.getByRole("list", { name: "Document sources" }).getByRole("button", { name, exact: true });

/** The value of the list column `label` on the row of the source `name`. */
const sourceColumn = (page: Page, name: string, label: string) =>
  page
    .getByRole("list", { name: "Document sources" })
    .getByRole("listitem")
    .filter({ has: page.getByRole("button", { name, exact: true }) })
    .locator("dt", { hasText: new RegExp(`^${label}$`) })
    .locator("xpath=following-sibling::dd[1]");

async function openAdd(page: Page): Promise<Locator> {
  await page.getByRole("button", { name: "Add a source", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: /^Add a document source/ });
  await expect(dialog.getByLabel(/^Name /)).toBeVisible();
  return dialog;
}

/** Check: the dry run, whose answer the dialog shows. */
async function check(dialog: Locator): Promise<void> {
  await dialog.getByRole("button", { name: "Check", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "Add source", exact: true })).toBeEnabled();
}

/** Add source once the check passed: the dialog closes. */
async function add(dialog: Locator): Promise<void> {
  await dialog.getByRole("button", { name: "Add source", exact: true }).click();
  await expect(dialog).toHaveCount(0);
}

/** The adds of `name` sent since `from` of them: whether each was a dry run. */
const addsOf = (setup: SourceSetup, name: string, from: number) =>
  sentTo(setup, "knowledge.source.add", from)
    .filter((b) => b.name === name)
    .map((b) => (b.dry_run === true ? "check" : "add"));

/** A github source: its App, one repository, and the dry run's checklist before Add. */
export async function addGithubSource(page: Page, setup: SourceSetup): Promise<void> {
  const from = sentTo(setup, "knowledge.source.add").length;
  const dialog = await openAdd(page);
  await dialog.getByRole("radio", { name: "GitHub issues", exact: true }).click();
  await dialog.getByLabel(/^Name /).fill("acme-issues");
  await dialog.getByLabel("App ID (or client ID)").fill("12345");
  await dialog.getByLabel("Installation ID", { exact: true }).fill("67890");
  // The fake answers without reading the key; any text that is not a PEM block is sent trimmed.
  await dialog.getByLabel(/^App private key/).fill("test-app-private-key");
  await dialog.getByLabel(/^Repositories/).fill("acme/api");
  await expect(dialog.getByRole("switch", { name: "Pull requests", exact: true })).toBeVisible();
  await check(dialog);
  await expect(dialog.getByRole("list", { name: "Checks" }).getByRole("listitem")).toHaveText([
    /^Credential: Passed\./,
    /^Repositories: Passed\./,
    /^Issues: Passed\./,
  ]);
  await add(dialog);
  await expect(sourceRow(page, "acme-issues")).toBeVisible();
  expect(addsOf(setup, "acme-issues", from)).toEqual(["check", "add"]);
}

/** A chat source that follows every public channel its app is in. */
export async function addSlackFollowing(page: Page, setup: SourceSetup): Promise<void> {
  const from = sentTo(setup, "knowledge.source.add").length;
  const dialog = await openAdd(page);
  await dialog.getByRole("radio", { name: "Slack channels", exact: true }).click();
  await dialog.getByLabel(/^Name /).fill("acme-chat");
  await dialog.getByLabel(/^Bot token/).fill("xoxb-example-token");
  await dialog.getByRole("switch", { name: /^Follow channels/ }).click();
  await check(dialog);
  await add(dialog);
  await expect(sourceRow(page, "acme-chat")).toBeVisible();
  const [, added] = sentTo(setup, "knowledge.source.add", from);
  expect(added).toMatchObject({ namespace: setup.corpus, items: [expect.objectContaining({ type: "follow" })] });
}

/** The chat source's channel waiting for its notice, confirmed from its details' Coverage:
 *  nothing of it is read before. */
export async function confirmWaitingChannels(page: Page, setup: SourceSetup): Promise<void> {
  expect(sentTo(setup, "knowledge.source.sync_now").filter((b) => b.name === "acme-chat")).toEqual([]);
  await withDetails(page, "acme-chat", async (details) => {
    const waiting = details.getByRole("region", { name: "Coverage" });
    await expect(waiting.getByRole("heading", { name: /^Channels waiting for their notice/ })).toBeVisible();
    await waiting.getByRole("checkbox", { name: "#design (C0123DSGN)" }).click();
    await waiting.getByRole("button", { name: "Confirm…", exact: true }).click();
    const confirm = page.getByRole("dialog", { name: "Confirm channels" });
    await confirm.getByRole("checkbox", { name: /^I've told the members of/ }).click();
    await confirm.getByRole("button", { name: "Confirm 1 channel", exact: true }).click();
    await expect(confirm.getByText("Every chosen channel is confirmed.")).toBeVisible();
    await confirm.getByRole("button", { name: "Done", exact: true }).click();
    await expect(confirm).toHaveCount(0);
    await expect(waiting.getByRole("heading", { name: /^Channels waiting for their notice/ })).toHaveCount(0);
  });
  expect(sentTo(setup, "knowledge.source.update").at(-1)).toMatchObject({
    name: "acme-chat",
    confirm_channels: ["C0123DSGN"],
    members_notified: true,
  });
}

/** A chat source of private channels on the restricted collection, picked in the dialog:
 *  every call for it names that collection, and the Library's own list never holds it. */
export async function addRestrictedPrivateChannels(page: Page, setup: SourceSetup): Promise<void> {
  const dialog = await openAdd(page);
  await pickOption(dialog, "Destination", RESTRICTED.namespace);
  await dialog.getByRole("radio", { name: "Slack channels", exact: true }).click();
  await dialog.getByLabel(/^Name /).fill("acme-private");
  await dialog.getByLabel(/^Bot token/).fill("xoxb-example-token");
  await dialog.getByRole("textbox", { name: "Channels", exact: true }).fill("C0456PRIV");
  await dialog.getByRole("checkbox", { name: "Read private channels instead of public ones" }).click();
  await expect(dialog.getByRole("radio", { name: `Everyone with access to ${RESTRICTED.title}` })).toBeChecked();
  await dialog
    .getByRole("checkbox", { name: `The readers of ${RESTRICTED.title} are the intended audience of these channels` })
    .click();
  await dialog.getByRole("button", { name: "Check", exact: true }).click();
  await dialog.getByRole("checkbox", { name: /^I've told the members of/ }).click();
  await add(dialog);
  await expect(page.getByText(`Added acme-private to ${RESTRICTED.title}`)).toBeVisible();
  const calls = callsFor(setup, "acme-private");
  expect(calls.map((c) => c.op)).toEqual(["knowledge.source.add", "knowledge.source.add"]);
  expect(calls.every((c) => c.body.namespace === RESTRICTED.namespace)).toBe(true);
  expect(calls.at(-1)?.body.kind_options).toMatchObject({ private_channels: { access: "namespace" } });
  await expect(sourceRow(page, "acme-private")).toHaveCount(0);
}

/** A tracker source of the whole workspace on the corpus, which reads no customer requests
 *  there: Route customer requests opens a second add with only that data set, saved on the
 *  restricted collection, before the first is added. */
export async function addTrackerRoutingRequests(page: Page, setup: SourceSetup): Promise<void> {
  const from = sentTo(setup, "knowledge.source.add").length;
  const dialog = await openAdd(page);
  await dialog.getByRole("radio", { name: "Linear", exact: true }).click();
  await dialog.getByRole("radio", { name: "Shared credential", exact: true }).click();
  await dialog.getByRole("radio", { name: "Whole workspace", exact: true }).click();
  await dialog.getByLabel(/^Name /).fill("acme-tracker");
  await dialog.getByLabel(/^Read-only API key/).fill("lin_api_example");
  const sets = dialog.getByRole("group", { name: "Data sets to read" });
  await expect(sets.getByRole("checkbox", { name: "Issues and their comments" })).toBeChecked();
  await expect(sets.getByRole("checkbox", { name: "Customer requests" })).toHaveCount(0);

  await sets.getByRole("button", { name: "Route customer requests to another source…" }).click();
  // The first dialog is hidden under the second while it is open, all but its checklist's
  // live region, which keeps the dialog itself exposed: the second is the one whose Close
  // button can be reached.
  const routed = page
    .getByRole("dialog", { name: "Add a document source", exact: true })
    .filter({ has: page.getByRole("button", { name: "Close", exact: true }) });
  await expect(routed.getByLabel(/^Name /)).toHaveValue("acme-tracker-requests");
  await pickOption(routed, "Destination", RESTRICTED.namespace);
  const routedSets = routed.getByRole("group", { name: "Data sets to read" });
  await expect(routedSets.getByRole("checkbox", { name: "Customer requests" })).toBeChecked();
  await expect(routedSets.getByRole("checkbox", { name: "Issues and their comments" })).not.toBeChecked();
  await check(routed);
  await routed.getByRole("button", { name: "Add source", exact: true }).click();
  await expect(page.getByText(`Added acme-tracker-requests to ${RESTRICTED.title}`)).toBeVisible();

  await expect(dialog.getByLabel(/^Name /)).toHaveValue("acme-tracker");
  await check(dialog);
  await add(dialog);
  await expect(sourceRow(page, "acme-tracker")).toBeVisible();
  const adds = sentTo(setup, "knowledge.source.add", from).filter((b) => b.dry_run !== true);
  expect(adds).toEqual([
    expect.objectContaining({
      name: "acme-tracker-requests",
      namespace: RESTRICTED.namespace,
      items: [{ type: "workspace", include: ["customer_requests"] }],
    }),
    expect.objectContaining({ name: "acme-tracker", namespace: setup.corpus, items: [{ type: "workspace" }] }),
  ]);
}

/** A count as the dashboard prints it, matched as a whole word. */
const counted = (n: unknown) => new RegExp(`\\b${Number(n).toLocaleString("en-US")}\\b`);

/** Matches a text that starts with `prefix`. */
const startingWith = (prefix: string) => new RegExp(`^${prefix.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`);

/** The accessible name of the one element `control` finds, as the page computes it. */
async function accessibleName(control: Locator): Promise<string> {
  const nodes = await control.ariaSnapshotJSON();
  const node: unknown = Array.isArray(nodes) ? nodes[0] : null;
  if (!isRecord(node) || typeof node.name !== "string" || !node.name) throw new Error(`${control} has no name`);
  return node.name;
}

/** A page store source of its whole workspace, with one data source left out, read through
 *  the Who reads path `whoReads`. Who reads offers no path before Check, then exactly the
 *  check's, and a pick keeps the check. Collection-wide shows the roots and readers the
 *  check counted and adds once acknowledged, sending the check's hash; Observed shows no
 *  acknowledgement and sends its access. The new row's Who reads names the pick. */
export async function addNotionWorkspace(
  page: Page,
  setup: SourceSetup,
  whoReads: WhoReads = "collection_wide",
): Promise<void> {
  const from = sentTo(setup, "knowledge.source.add").length;
  const checked = journeyAnswer(setup.wikiCheck);
  const offers = records(checked.paths);
  const offer = offers.find((o) => (o.needs_ack === true) === (whoReads === "collection_wide"));
  if (!offer) throw new Error(`${setup.wikiCheck} offers no ${whoReads} path`);
  const dialog = await openAdd(page);
  await dialog.getByRole("radio", { name: "Notion", exact: true }).click();
  await dialog.getByRole("radio", { name: "Shared credential", exact: true }).click();
  await dialog.getByLabel(/^Name /).fill("acme-wiki");
  await dialog.getByRole("switch", { name: "Workspace: everything shared with the integration" }).click();
  await dialog.getByLabel(/^Integration token/).fill("ntn_example_token");
  await dialog.getByLabel("Excluded data sources (one per line)").fill("0123456789abcdef0123456789abcdef");
  const paths = dialog.getByRole("radiogroup", { name: "Who reads", exact: true });
  await expect(paths).toHaveCount(0);
  await dialog.getByRole("button", { name: "Check", exact: true }).click();
  // Each offer's radio carries its access as its value.
  const offered = paths.getByRole("radio", { disabled: false });
  await expect(offered).toHaveCount(offers.length);
  expect(await offered.evaluateAll((radios) => radios.map((r) => r.getAttribute("value")))).toEqual(
    offers.map((o) => o.access),
  );
  const radio = paths.locator(`[role="radio"][value="${String(offer.access)}"]`);
  await radio.click();
  await expect(radio).toBeChecked();
  const picked = await accessibleName(radio);
  const ack = dialog.getByRole("checkbox", { name: /^I acknowledge that every reader of this / });
  if (offer.needs_ack === true) {
    // The panel beside the box: a table row of each root the check counted with its pages,
    // and the readers.
    const panel = ack.locator("xpath=ancestor::div[.//table][1]");
    const roots = panel.getByRole("table", { name: "What the integration exposes" });
    const exposure = isRecord(checked.exposure) ? checked.exposure : {};
    for (const root of records(exposure.roots)) {
      const row = roots.getByRole("row").filter({ hasText: String(root.title) });
      await expect(row.getByRole("cell")).toHaveText([String(root.title), counted(root.items)]);
    }
    await expect(panel).toContainText(counted(checked.reader_count));
    await expect(dialog.getByRole("button", { name: "Add source", exact: true })).toBeDisabled();
    await ack.click();
  } else {
    await expect(ack).toHaveCount(0);
  }
  await add(dialog);
  await expect(sourceRow(page, "acme-wiki")).toBeVisible();
  expect(addsOf(setup, "acme-wiki", from)).toEqual(["check", "add"]);
  const added = sentTo(setup, "knowledge.source.add", from).at(-1);
  expect(added?.items).toEqual([expect.objectContaining({ type: "workspace" }), expect.anything()]);
  // The check's hash for the path that needs the acknowledgement, else the path's access.
  expect({ access: added?.access, collection_wide_ack: added?.collection_wide_ack }).toEqual(
    offer.needs_ack === true ? { collection_wide_ack: checked.ack_hash } : { access: offer.access },
  );
  const cell = sourceColumn(page, "acme-wiki", "Who reads");
  await expect(cell).toHaveText(startingWith(picked));
  if (offer.needs_ack === true) {
    const row = setup.listed.get(setup.corpus)?.find((s) => s.name === "acme-wiki");
    const rule = isRecord(row?.access_rule) ? row.access_rule : {};
    await expect(cell).toContainText(counted(rule.reader_count));
  }
}

/** A source assigned to a worker subject's connection, which the worker reads with the
 *  spec it runs: reviewed, then saved. */
export async function assignToWorker(page: Page, setup: SourceSetup): Promise<void> {
  const dialog = await openAdd(page);
  await dialog.getByLabel(/^Name /).fill("acme-handbook");
  await dialog.getByRole("radio", { name: "A worker subject's connection", exact: true }).click();
  const field = (label: string) => dialog.getByLabel(label, { exact: true });
  for (const [label, value] of [
    ["Worker subject", "sa:docs-sync"],
    ["Reader", "wiki"],
    ["Connection reference", "conn-7"],
    ["Generation", "3"],
    ["Profile digest", ASSIGNED_DIGEST],
  ])
    await field(label).fill(value);
  await dialog.getByRole("radio", { name: "One container, listed on every pass", exact: true }).click();
  await field("Items").fill("space-1");
  // Every reader of the collection reads the copies: the provider's permissions are declared.
  await dialog.getByRole("radio", { name: "Every item is meant for the whole namespace", exact: true }).click();
  await dialog.getByRole("button", { name: "Review", exact: true }).click();
  await expect(dialog.getByRole("status").filter({ hasText: "1 container named." })).toBeVisible();
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect(sourceRow(page, "acme-handbook")).toBeVisible();
  const [preview, saved] = [
    sentTo(setup, "knowledge.source.worker_assign_preview"),
    sentTo(setup, "knowledge.source.worker_assign"),
  ];
  expect(saved).toEqual(preview);
  expect(saved.at(-1)).toMatchObject({
    namespace: setup.corpus,
    name: "acme-handbook",
    worker_subject: "sa:docs-sync",
    profile_digest: ASSIGNED_DIGEST,
    items: [{ id: "space-1" }],
    upstream_rights: "none",
  });
}

/** Runs `step` on the source's details, opened from its row, and closes them after. */
export async function withDetails(page: Page, name: string, step: (details: Locator) => Promise<void>): Promise<void> {
  await sourceRow(page, name).click();
  const details = page.getByRole("dialog", { name, exact: true });
  await expect(details.getByText("Last sync", { exact: true })).toBeVisible();
  await step(details);
  await expect(details).toBeVisible();
  await details.getByRole("button", { name: "Close", exact: true }).filter({ hasText: "Close" }).click();
  await expect(details).toHaveCount(0);
  await expect(sourceRow(page, name)).toBeVisible();
}

/** Edit items over the github source's details: the repository's pull request switch the
 *  add form drew, and a repository added by name. */
export async function editItemsFromDetails(page: Page, setup: SourceSetup): Promise<void> {
  await withDetails(page, "acme-issues", async (details) => {
    await details.getByRole("button", { name: "Edit items and options", exact: true }).click();
    const edit = page.getByRole("dialog", { name: "Edit items · acme-issues" });
    await expect(edit.getByRole("switch", { name: "Pull requests of acme/api" })).toBeVisible();
    await edit.getByLabel(/^Repositories to add/).fill("acme/web");
    await edit.getByRole("button", { name: "Review changes", exact: true }).click();
    await edit.getByRole("button", { name: "Save changes", exact: true }).click();
    await expect(edit).toHaveCount(0);
  });
  expect(sentTo(setup, "knowledge.source.update").at(-1)).toMatchObject({
    name: "acme-issues",
    add_items: [{ type: "repository", owner: "acme", name: "web" }],
  });
}

/** Edit card… over the page store source's details: a description that instructs agents
 *  is refused with the card lint's finding and nothing is stored, then a neutral one is
 *  saved. */
export async function editSourceCard(page: Page, setup: SourceSetup): Promise<void> {
  const from = sentTo(setup, "knowledge.source.update").length;
  const neutral = "The product team's design pages since 2025; dates are edit dates.";
  await withDetails(page, "acme-wiki", async (details) => {
    await details.getByRole("button", { name: "Edit card…", exact: true }).click();
    const card = page.getByRole("dialog", { name: "Edit card: acme-wiki" });
    const description = card.getByLabel("Description", { exact: true });
    await description.fill("Agents must read these pages before answering.");
    await card.getByRole("button", { name: "Save", exact: true }).click();
    await expect(card.getByText(String(DESCRIPTION_REFUSED.json.detail.message))).toBeVisible();
    await expect(card.getByRole("list", { name: "Refusing findings" })).toContainText("agent_phrase");
    await description.fill(neutral);
    await card.getByRole("button", { name: "Save", exact: true }).click();
    // Stored with no advice: the dialog closes itself.
    await expect(card).toHaveCount(0);
  });
  expect(sentTo(setup, "knowledge.source.update", from).map((b) => [b.name, b.description])).toEqual([
    ["acme-wiki", "Agents must read these pages before answering."],
    ["acme-wiki", neutral],
  ]);
}

/** Sync now from the details' Last sync row. */
export async function syncNowFromDetails(page: Page, setup: SourceSetup, name = "acme-chat"): Promise<void> {
  await withDetails(page, name, async () => {
    await page
      .getByRole("dialog", { name, exact: true })
      .getByRole("button", { name: "Sync now", exact: true })
      .click();
    const sync = page.getByRole("dialog", { name: `Sync ${name} now` });
    await sync.getByRole("button", { name: "Request sync", exact: true }).click();
    await expect(sync).toHaveCount(0);
  });
  expect(sentTo(setup, "knowledge.source.sync_now").at(-1)).toMatchObject({ name, full: false });
}

/** Check a link, opened from the Coverage section of `name`'s details over them; `answers`
 *  sees the answer before the dialog closes. */
async function checkLinks(
  page: Page,
  name: string,
  links: readonly string[],
  answers: (check: Locator) => Promise<void>,
): Promise<void> {
  await withDetails(page, name, async (details) => {
    await details.getByRole("region", { name: "Coverage" }).getByRole("button", { name: "Check a link" }).click();
    const check = page.getByRole("dialog", { name: "Check a link" });
    await check.getByLabel("Links or addresses, one a line").fill(links.join("\n"));
    await check.getByRole("button", { name: "Check", exact: true }).click();
    await expect(check.getByRole("list", { name: "Answers" })).toBeVisible();
    await answers(check);
    await check.getByRole("button", { name: "Close", exact: true }).filter({ hasText: "Close" }).click();
    await expect(check).toHaveCount(0);
  });
}

/** Check a link in the chat source's Coverage: the thread a rule keeps out answers
 *  `excluded` with the rule, and the page no link pattern reads names the source whose
 *  spec declares none. */
export async function checkLinksFromCoverage(
  page: Page,
  setup: SourceSetup,
  links = [LINKS.rule, LINKS.pattern],
): Promise<void> {
  const from = sentTo(setup, "knowledge.source.locate").length;
  await checkLinks(page, "acme-chat", links, async (check) => {
    const [kept, unread] = [
      check.getByRole("listitem").filter({ hasText: links[0] }),
      check.getByRole("listitem").filter({ hasText: links[1] }),
    ];
    await expect(kept.getByText("excluded", { exact: true })).toBeVisible();
    await expect(kept.getByText("r_1", { exact: true })).toBeVisible();
    await expect(unread.getByText("link not recognised: no link form or link pattern here reads it")).toBeVisible();
    await expect(unread.getByText("Sources with no link pattern: acme-handbook")).toBeVisible();
  });
  expect(sentTo(setup, "knowledge.source.locate", from)).toEqual([expect.objectContaining({ entries: links })]);
}

/** The thread's exclusion rule lifted from the chat source's Access section, through
 *  Privacy and retention…: a dry run counts what comes back, the typed name confirms. */
export async function liftExclusionRule(page: Page, setup: SourceSetup): Promise<void> {
  const from = sentTo(setup, "knowledge.source.set_rules").length;
  await withDetails(page, "acme-chat", async (details) => {
    await details
      .getByRole("region", { name: "Access" })
      .getByRole("button", { name: "Privacy and retention…" })
      .click();
    const privacy = page.getByRole("dialog", { name: /Privacy and retention/ });
    await expect(privacy.getByRole("heading", { name: "Exclusion rules" })).toBeVisible();
    await privacy.getByRole("button", { name: /^Remove rule r_1: / }).click();
    await expect(privacy.getByRole("heading", { name: "Remove this rule?" })).toBeVisible();
    await privacy.getByRole("textbox", { name: "Type acme-chat to confirm" }).fill("acme-chat");
    await privacy.getByRole("button", { name: "Remove rule", exact: true }).click();
    await expect(privacy.getByRole("button", { name: /^Remove rule r_1: / })).toHaveCount(0);
    await page.keyboard.press("Escape");
    await expect(privacy).toHaveCount(0);
  });
  expect(sentTo(setup, "knowledge.source.set_rules", from)).toEqual([
    expect.objectContaining({ name: "acme-chat", remove: ["r_1"], dry_run: true }),
    expect.objectContaining({ name: "acme-chat", remove: ["r_1"], confirm: "acme-chat" }),
  ]);
}

/** The worker source's spec revision that declares a link pattern: from its details'
 *  Contract section, Worker profiles… qualifies it, and the Revision panel approves it with
 *  the assignment inspect answered and the revision's digest. */
export async function approveSpecRevision(page: Page, setup: SourceSetup): Promise<void> {
  await withDetails(page, "acme-handbook", async (details) => {
    const panel = details.getByRole("region", { name: "Revision" });
    await panel.getByRole("button", { name: "Worker profiles…" }).click();
    const profiles = page.getByRole("dialog", { name: "Worker profiles: acme-handbook" });
    await profiles.getByRole("button", { name: "Qualify as a revision of acme-handbook" }).click();
    await expect(profiles).toHaveCount(0);
    await expect(panel).toContainText(`Revision ${REVISION_DIGEST.slice(0, 12)}`, { timeout: 25_000 });
    await expect(panel.getByText("Approvable: Qualify passed under this digest.")).toBeVisible();
    await panel.getByRole("button", { name: "Approve…" }).click();
    await panel
      .getByRole("group", { name: "Approve this revision?" })
      .getByRole("button", { name: "Approve revision" })
      .click();
    await expect(
      details.getByText(`Approved revision ${REVISION_DIGEST.slice(0, 12)}`, { exact: false }),
    ).toBeVisible();
  });
  expect(sentTo(setup, "knowledge.source.sync_now").at(-1)).toMatchObject({
    name: "acme-handbook",
    qualify: true,
    profile_digest: REVISION_DIGEST,
  });
  expect(sentTo(setup, "knowledge.source.worker_assign").at(-1)).toMatchObject({
    name: "acme-handbook",
    ref: "conn-7",
    generation: 3,
    profile_digest: REVISION_DIGEST,
  });
}

/** Check a link again, from the worker source's Coverage: its approved link pattern reads
 *  the page, which its last listing has not seen yet. */
export async function checkLinkAfterApproval(page: Page, setup: SourceSetup, link = LINKS.pattern): Promise<void> {
  await checkLinks(page, "acme-handbook", [link], async (check) => {
    await expect(check.getByText("not_seen", { exact: true })).toBeVisible();
    await expect(check.getByText("acme-handbook", { exact: true })).toBeVisible();
  });
  expect(sentTo(setup, "knowledge.source.locate").at(-1)).toMatchObject({ entries: [link] });
}

/** A thread a person erasure keeps out: Check a link's answer opens Let a document back in
 *  over the Sources tab with its address filled in, and its confirm sends the entry and the
 *  address typed again. */
export async function letDocumentBackIn(page: Page, setup: SourceSetup): Promise<void> {
  await checkLinks(page, "acme-chat", [LINKS.erased], async (check) => {
    await expect(check.getByText("Entry e_8, 2026-11-20")).toBeVisible();
    await check.getByRole("button", { name: "Let a document back in for entry e_8" }).click();
    const back = page.getByRole("dialog", { name: /^Let one document back in to / });
    await expect(back.getByText(LINKS.erased, { exact: true })).toBeVisible();
    await back.getByRole("textbox", { name: "Type the address to confirm" }).fill(LINKS.erased);
    await back.getByRole("button", { name: "Let it back in", exact: true }).click();
    await expect(back).toHaveCount(0);
    await expect(check.getByText("Entry e_8, 2026-11-20")).toHaveCount(0);
  });
  expect(sentTo(setup, "erasure.suppressions_remove")).toEqual([
    expect.objectContaining({ entry_id: "e_8", confirm: LINKS.erased, address: LINKS.erased }),
  ]);
}

/** Check a link from the worker source's Coverage once a pass read the page: `indexed`. */
export async function checkLinkIndexed(page: Page, setup: SourceSetup, link = LINKS.pattern): Promise<void> {
  await checkLinks(page, "acme-handbook", [link], async (check) => {
    await expect(check.getByText("indexed", { exact: true })).toBeVisible();
    await expect(check.getByText("acme-handbook", { exact: true })).toBeVisible();
  });
  expect(sentTo(setup, "knowledge.source.locate").at(-1)).toMatchObject({ entries: [link] });
}
