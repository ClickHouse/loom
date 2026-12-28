import { expect, test, type Page } from "@playwright/test";
import { NAMESPACE, pickOption, type InstallOptions } from "./fixtures";
import {
  addGithubSource,
  addNotionWorkspace,
  addRestrictedPrivateChannels,
  addSlackFollowing,
  addTrackerRoutingRequests,
  assignToWorker,
  callsFor,
  confirmWaitingChannels,
  editSourceCard,
  expectOnSources,
  installSourceSetup,
  journeyAnswer,
  openLibrarySources,
  RESTRICTED,
  RESTRICTED_ENTRY,
  type SourceSetup,
  sentTo,
  withDetails,
} from "./sourceSetupSteps";

// A namespace admin makes a collection for the product's documents and a restricted one for
// support, shares each with its audience, connects every source into them from Library →
// Sources, places a repository's documents in the first, writes the guide and a source's
// card, and finds each source in the catalogue.

const CORPUS = journeyAnswer("collection-create-corpus.json");
const SUPPORT = journeyAnswer("collection-create-restricted.json");
const CORPUS_ADDRESS = `/documents?collection=${CORPUS.namespace}&sources=open`;
const REPOSITORY = "acme/api";
const SET = "repo:github.com/acme/api";
const SET_DESCRIPTION = "The api repository's design notes and decision records.";
const CORPUS_SOURCES = ["acme-issues", "acme-chat", "acme-tracker", "acme-wiki", "acme-handbook"];
const RESTRICTED_SOURCES = ["acme-private", "acme-tracker-requests"];

type Json = Record<string, unknown>;

/** The Library's collections, listed from the moment New collection makes each, and the
 *  grants Share makes. */
async function routeCollectionWrites(page: Page, listed: Json[]): Promise<void> {
  await page.route("**/v1/collection.create", (route) => {
    const body = route.request().postDataJSON() as Json;
    const made = [CORPUS, SUPPORT].find((c) => c.title === body.title) ?? CORPUS;
    listed.push({ ...RESTRICTED_ENTRY, namespace: made.namespace, title: made.title });
    return route.fulfill({ json: made });
  });
  await page.route("**/v1/grants.create", (route) => {
    const body = route.request().postDataJSON() as Json;
    return route.fulfill({ json: { ...journeyAnswer("grants-create.json"), namespace: body.namespace } });
  });
}

/** New collection at the top of the Library's tree: the page opens it. */
async function makeCollection(page: Page, title: string, namespace: string): Promise<void> {
  await page.goto("/documents");
  const tree = page.getByRole("navigation", { name: "Document places" });
  await tree.getByRole("button", { name: "New collection" }).click();
  await page.getByRole("textbox", { name: "New collection at the top level" }).fill(title);
  await page.getByRole("button", { name: "Create" }).click();
  await expect(page).toHaveURL(new RegExp(`collection=${namespace}`));
}

/** The collection shown, shared with the support group as viewers from Share. */
async function shareWithGroup(page: Page, title: string): Promise<void> {
  await page.getByRole("main").getByRole("button", { name: "Share", exact: true }).click();
  const members = page.getByRole("dialog", { name: `Members of ${title}` });
  await members.getByRole("button", { name: "Add member" }).click();
  await members
    .getByRole("textbox", { name: "Login handle, email, group, agent or everyone to share with" })
    .fill("group:support");
  await pickOption(members, "Role for the new member", "viewer");
  await members.getByRole("button", { name: "Add", exact: true }).click();
  await expect(members.getByRole("button", { name: "Add member" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(members).toHaveCount(0);
}

/** Repositories → the repository's card → its Markdown files as documents: placed in the
 *  corpus collection, with their paths, description and tags. */
async function placeRepositoryDocuments(page: Page): Promise<Json> {
  let saved: Json = {};
  await page.route("**/v1/code.repo.set_documents", (route) => {
    saved = route.request().postDataJSON() as Json;
    return route.fulfill({ json: journeyAnswer("repo-set-documents.json") });
  });
  await page.getByRole("link", { name: "Repositories", exact: true }).click();
  const card = page.getByRole("region", { name: REPOSITORY, exact: true });
  await card.getByRole("button", { name: REPOSITORY, exact: true }).click();
  const documents = card.getByRole("region", { name: "Markdown files as documents" });
  await pickOption(documents, "Collection", String(CORPUS.namespace));
  await documents.getByLabel("Paths", { exact: true }).fill("docs/**/*.md\nadr/*.md");
  await documents.getByRole("button", { name: "Description and tags…" }).click();
  await documents.getByLabel("Description", { exact: true }).fill(SET_DESCRIPTION);
  await documents.getByLabel("Tags", { exact: true }).fill("team:api");
  await documents.getByRole("button", { name: "Save", exact: true }).click();
  await expect(
    page.getByText(`The next ingest pass of ${REPOSITORY} brings its Markdown files over as documents`),
  ).toBeVisible();
  return saved;
}

/** The guide of the namespace that holds the collections, from its Memories header: with
 *  none yet, the dialog opens on the outline to fill in, which is saved. A collection takes
 *  no guide of its own. */
async function writeGuide(page: Page): Promise<Json> {
  let saved: Json = {};
  await page.route("**/v1/namespace.guide_get", (route) =>
    route.fulfill({ json: journeyAnswer("guide-unwritten.json") }),
  );
  await page.route("**/v1/namespace.guide_set", (route) => {
    saved = route.request().postDataJSON() as Json;
    return route.fulfill({ json: journeyAnswer("guide-written.json") });
  });
  await page.goto("/memories");
  await page.getByRole("button", { name: "Guide", exact: true }).click();
  const guide = page.getByRole("dialog", { name: `Guide for ${NAMESPACE}` });
  await guide.getByLabel("Summary (one line, shown in the namespace list)").fill("The product's documents by source");
  await guide
    .getByLabel("Guide (Markdown)")
    .fill("# Product docs\n\nOne source per system; support's sources live in Support desk.");
  await guide.getByRole("button", { name: "Save", exact: true }).click();
  await expect(guide.getByLabel("Guide (Markdown)")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(guide).toHaveCount(0);
  return saved;
}

/** Library → Sources → Catalogue: one card per source, with its mode, capability words and
 *  clocks, and one per document set with the description its Documents saved; none of
 *  `absent`. */
async function expectCatalogue(
  page: Page,
  { sources, sets = [], absent }: { sources: readonly string[]; sets?: readonly string[]; absent: readonly string[] },
): Promise<void> {
  await page.getByRole("tab", { name: "Catalogue" }).click();
  for (const name of sources) {
    const card = page.getByRole("region", { name, exact: true });
    await expect(card).toContainText("rolling (28 days)");
    await expect(card).toContainText("Listing: proven");
    await expect(card).toContainText("Content: Current");
  }
  for (const name of sets) await expect(page.getByRole("region", { name, exact: true })).toContainText(SET_DESCRIPTION);
  for (const name of absent) await expect(page.getByRole("region", { name, exact: true })).toHaveCount(0);
  await page.getByRole("tab", { name: "Sources", exact: true }).click();
}

/** The source's details' Coverage dates its first complete listing. */
async function expectFirstComplete(page: Page, name: string): Promise<void> {
  await withDetails(page, name, async (details) => {
    await expect(details.getByRole("region", { name: "Coverage" }).getByText("First complete listing")).toBeVisible();
  });
}

test("a namespace admin connects every source into audience namespaces and finds each in the catalogue", async ({
  page,
}) => {
  test.setTimeout(300_000);
  const collections: Json[] = [];
  expect(SUPPORT.namespace).toBe(RESTRICTED.namespace);
  const setup = await installSourceSetup(page, {
    corpus: String(CORPUS.namespace),
    collections,
    open: null,
    api: { codeRepos: journeyAnswer("code-repos.json").repos as InstallOptions["codeRepos"] },
  });
  await routeCollectionWrites(page, collections);
  // Each place's cards; the repository's set card holds what its Documents save stored.
  let storedSetCard: Json = {};
  await page.route("**/v1/knowledge.catalog", (route) => {
    const body = route.request().postDataJSON() as Json;
    const answer = journeyAnswer(
      body.namespace === RESTRICTED.namespace ? "catalog-restricted.json" : "catalog-corpus.json",
    );
    const sets = Array.isArray(answer.repository_sets) ? (answer.repository_sets as Json[]) : [];
    return route.fulfill({
      json: { ...answer, repository_sets: sets.map((c) => (c.name === SET ? { ...c, ...storedSetCard } : c)) },
    });
  });

  // The corpus collection and the restricted one, each shared with its audience.
  await makeCollection(page, String(CORPUS.title), String(CORPUS.namespace));
  await shareWithGroup(page, String(CORPUS.title));
  await makeCollection(page, String(SUPPORT.title), String(SUPPORT.namespace));
  await shareWithGroup(page, String(SUPPORT.title));
  expect(sentTo(setup, "grants.create").map((b) => [b.namespace, b.subject, b.role])).toEqual([
    [CORPUS.namespace, "group:support", "viewer"],
    [SUPPORT.namespace, "group:support", "viewer"],
  ]);

  // Every source, from Library → Sources on the corpus collection.
  await openLibrarySources(page, setup, CORPUS_ADDRESS);
  for (const step of [
    addGithubSource,
    addSlackFollowing,
    confirmWaitingChannels,
    addRestrictedPrivateChannels,
    addTrackerRoutingRequests,
    (p: Page, s: SourceSetup) => addNotionWorkspace(p, s, "collection_wide"),
    assignToWorker,
  ]) {
    await step(page, setup);
    await expectOnSources(page, setup);
  }

  // The repository's documents, placed in the corpus collection.
  const placed = await placeRepositoryDocuments(page);
  storedSetCard = journeyAnswer("repo-set-documents.json").card as Json;
  expect(placed).toMatchObject({
    namespace: "code-acme-api",
    enabled: true,
    collection: CORPUS.namespace,
    paths: ["docs/**/*.md", "adr/*.md"],
    description: SET_DESCRIPTION,
    tags: ["team:api"],
  });

  // The guide, and a source's card.
  const guide = await writeGuide(page);
  expect(guide).toMatchObject({ namespace: NAMESPACE, summary: "The product's documents by source" });
  await openLibrarySources(page, setup, CORPUS_ADDRESS);
  await editSourceCard(page, setup);
  await expectOnSources(page, setup);

  // The catalogue holds every source the corpus reads and the repository's set, and none of
  // the restricted collection's, which its own Library lists.
  await expectCatalogue(page, { sources: CORPUS_SOURCES, sets: [SET], absent: RESTRICTED_SOURCES });
  for (const name of CORPUS_SOURCES) await expectFirstComplete(page, name);
  await openLibrarySources(page, setup, `/documents?collection=${RESTRICTED.namespace}&sources=open`);
  const sources = page.getByRole("list", { name: "Document sources" });
  for (const name of RESTRICTED_SOURCES) await expect(sources.getByRole("button", { name, exact: true })).toBeVisible();
  for (const name of CORPUS_SOURCES) await expect(sources.getByRole("button", { name, exact: true })).toHaveCount(0);
  await expectCatalogue(page, { sources: RESTRICTED_SOURCES, absent: [...CORPUS_SOURCES, SET] });

  // Each add saved only after its dry run answered; the restricted collection's sources are
  // only ever sent with its namespace.
  for (const name of [...CORPUS_SOURCES.filter((n) => n !== "acme-handbook"), ...RESTRICTED_SOURCES]) {
    const adds = callsFor(setup, name).filter((c) => c.op === "knowledge.source.add");
    expect(adds.map((c) => c.body.dry_run === true)).toEqual([true, false]);
  }
  expect(callsFor(setup, "acme-handbook").map((c) => c.op)).toContain("knowledge.source.worker_assign_preview");
  for (const name of RESTRICTED_SOURCES)
    expect(callsFor(setup, name).every((c) => c.body.namespace === RESTRICTED.namespace)).toBe(true);
  expect(setup.listed.get(String(CORPUS.namespace))?.map((s) => s.name)).toEqual(CORPUS_SOURCES);
});
