import { expect, test } from "@playwright/test";
import { NAMESPACE } from "./fixtures";
import {
  approveSpecRevision,
  checkLinkAfterApproval,
  checkLinkIndexed,
  checkLinksFromCoverage,
  confirmWaitingChannels,
  expectOnSources,
  installSourceSetup,
  journeyAnswer,
  letDocumentBackIn,
  liftExclusionRule,
  LINKS,
  listedRow,
  openLibrarySources,
  syncNowFromDetails,
} from "./sourceSetupSteps";

// A person's thumbs-down on an answer, with a note naming the page the answer missed, waits
// in the Review queue. Its namespace admin reads the note under Reports → Answers, then
// traces the page from the sources' details on Library → Sources and fixes what kept it out,
// until Check a link answers that the page is indexed.
test("a reported missing page is traced and fixed from the review queue and Library → Sources", async ({ page }) => {
  test.setTimeout(180_000);
  const setup = await installSourceSetup(page, {
    sources: { [NAMESPACE]: [listedRow("slack", "acme-chat"), listedRow("mcp", "acme-handbook")] },
    open: null,
  });
  await page.route("**/v1/namespace.worklist", (route) =>
    route.fulfill({ json: journeyAnswer("worklist-answer-report.json") }),
  );
  await page.route("**/v1/assistant.feedback.list", (route) =>
    route.fulfill({ json: journeyAnswer("answer-reported.json") }),
  );

  // The badge counts the report, and Reports → Answers shows its label and note.
  await page.goto("/memories");
  await page.getByRole("link", { name: "Review queue 1 item you can decide", exact: true }).click();
  await page.getByRole("tab", { name: /^Reports/ }).click();
  await page.getByRole("group", { name: "Reports view" }).getByRole("button", { name: "Answers (1 waiting)" }).click();
  const note = page.getByText(/^Missing page: /);
  await expect(note).toBeVisible();
  await expect(page.getByRole("table").getByText("Wrong", { exact: true }).first()).toBeVisible();
  const link = (await note.textContent())?.match(/https:\/\/\S+/)?.[0] ?? "";
  expect(link).toBe(LINKS.pattern);

  // The link from the note, traced and fixed from the sources' details.
  await openLibrarySources(page, setup, "/documents?sources=open");
  const steps = [
    () => checkLinksFromCoverage(page, setup, [LINKS.rule, link]),
    () => liftExclusionRule(page, setup),
    () => confirmWaitingChannels(page, setup),
    () => syncNowFromDetails(page, setup),
    () => approveSpecRevision(page, setup),
    () => checkLinkAfterApproval(page, setup, link),
    () => letDocumentBackIn(page, setup),
    // A pass of the source reads the page its approved link pattern names.
    () => syncNowFromDetails(page, setup, "acme-handbook"),
    () => checkLinkIndexed(page, setup, link),
  ];
  for (const step of steps) {
    await step();
    await expectOnSources(page, setup);
  }

  // From the report to `indexed` through Review queue → Reports and Library → Sources: the
  // ops sent are the steps' own, and none of them is a query.
  const ops = setup.calls.map((c) => c.op);
  expect(ops.filter((op) => /(^|\.)(query|search|ask)$/.test(op))).toEqual([]);
  expect(
    ops.filter((op) =>
      /^(knowledge\.source\.(locate|update|set_rules|sync_now|worker_assign)|erasure\.suppressions_remove)$/.test(op),
    ),
  ).toEqual([
    "knowledge.source.locate",
    "knowledge.source.set_rules",
    "knowledge.source.set_rules",
    "knowledge.source.update",
    "knowledge.source.sync_now",
    "knowledge.source.sync_now",
    "knowledge.source.worker_assign",
    "knowledge.source.locate",
    "knowledge.source.locate",
    "erasure.suppressions_remove",
    // Check a link reads the document let back in again.
    "knowledge.source.locate",
    "knowledge.source.sync_now",
    "knowledge.source.locate",
  ]);
});
