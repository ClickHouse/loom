import { expect, type Page, test } from "@playwright/test";
import {
  addGithubSource,
  addNotionWorkspace,
  addRestrictedPrivateChannels,
  addSlackFollowing,
  addTrackerRoutingRequests,
  approveSpecRevision,
  assignToWorker,
  checkLinkAfterApproval,
  checkLinksFromCoverage,
  confirmWaitingChannels,
  editItemsFromDetails,
  expectOnSources,
  installSourceSetup,
  letDocumentBackIn,
  liftExclusionRule,
  type SourceSetup,
  syncNowFromDetails,
} from "./sourceSetupSteps";

// A namespace admin adds a source of each kind and sets each one up from its details, with
// every step in a dialog over Library → Sources: after each, the address keeps the Sources
// tab open on the Library, no step loaded another page and no dialog is left open.
test("a namespace admin sets up sources from Library → Sources without leaving it", async ({ page }) => {
  test.setTimeout(180_000);
  const setup = await installSourceSetup(page);
  const steps = [
    addGithubSource,
    addSlackFollowing,
    confirmWaitingChannels,
    addRestrictedPrivateChannels,
    addTrackerRoutingRequests,
    (p: Page, s: SourceSetup) => addNotionWorkspace(p, s, "collection_wide"),
    assignToWorker,
    editItemsFromDetails,
    checkLinksFromCoverage,
    liftExclusionRule,
    syncNowFromDetails,
    approveSpecRevision,
    checkLinkAfterApproval,
    letDocumentBackIn,
  ];
  for (const step of steps) {
    await step(page, setup);
    await expectOnSources(page, setup);
  }
  // Each step's own writes, once each, in step order.
  const writes = setup.calls
    .map((c) => c.op)
    .filter((op) =>
      /^(knowledge\.source\.(add|update|sync_now|set_rules|worker_assign)|erasure\.suppressions_remove)$/.test(op),
    );
  expect(writes).toEqual([
    ...Array(4).fill("knowledge.source.add"),
    "knowledge.source.update",
    ...Array(8).fill("knowledge.source.add"),
    "knowledge.source.worker_assign",
    "knowledge.source.update",
    "knowledge.source.set_rules",
    "knowledge.source.set_rules",
    "knowledge.source.sync_now",
    "knowledge.source.sync_now",
    "knowledge.source.worker_assign",
    "erasure.suppressions_remove",
  ]);
  // The corpus never lists the sources the restricted collection holds.
  expect(setup.listed.get(setup.corpus)?.map((s) => s.name)).toEqual([
    "acme-issues",
    "acme-chat",
    "acme-tracker",
    "acme-wiki",
    "acme-handbook",
  ]);
});

// The wiki's check also offers Observed, through the people who present their own accounts:
// picking it takes no acknowledgement, and the add sends its access, still from a dialog
// over Library → Sources.
test("a namespace admin registers the wiki with observed access from Library → Sources", async ({ page }) => {
  const setup = await installSourceSetup(page, { wikiPaths: ["collection_wide", "observed"] });
  await addNotionWorkspace(page, setup, "observed");
  await expectOnSources(page, setup);
});
