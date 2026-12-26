import { expect, test } from "@playwright/test";
import {
  addGithubSource,
  addLinearTeams,
  addNotionWorkspace,
  checkLinksFromCoverage,
  closeDetails,
  editItemsFromDetails,
  expectOnSources,
  installSourceSetup,
  openExclusionRules,
  syncNowFromDetails,
} from "./sourceSetupSteps";

// A namespace admin adds a source of each kind and sets each one up from its details,
// with every step in a dialog over Library → Sources: the address keeps the Sources tab
// open and no step loads another page.
test("a namespace admin sets up sources from Library → Sources without leaving it", async ({ page }) => {
  const setup = await installSourceSetup(page);
  const steps = [
    addGithubSource,
    addNotionWorkspace,
    addLinearTeams,
    editItemsFromDetails,
    syncNowFromDetails,
    checkLinksFromCoverage,
    openExclusionRules,
  ];
  for (const step of steps) {
    await step(page, setup);
    await expectOnSources(page, setup);
  }
  await closeDetails(page, "acme-issues");
  await expectOnSources(page, setup);
  // Each step's own writes, once each: the adds with their checks (the github one checked
  // twice), one update and one sync.
  const writes = setup.ops.filter((op) => /\/knowledge\.source\.(add|update|sync_now)$/.test(op));
  expect(writes).toEqual([
    ...Array(7).fill("/v1/knowledge.source.add"),
    "/v1/knowledge.source.update",
    "/v1/knowledge.source.sync_now",
  ]);
});
