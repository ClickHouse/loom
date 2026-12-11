import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, NAMESPACE, SUITES } from "./fixtures";

// The Regression suites page: the namespace's suites in a Click UI Table (a list of cards
// under 769 px), New suite, one suite's selection and cases at its address with Publish,
// and Retire. At desktop and phone width it has rows, stays clean under axe and never
// scrolls the page sideways.

/** Neither the document nor the scrolling main is wider than the window. */
async function sideways(page: Page): Promise<number> {
  return page.evaluate(() => {
    const main = document.getElementById("main");
    const doc = document.documentElement.scrollWidth - window.innerWidth;
    return Math.max(doc, main ? main.scrollWidth - main.clientWidth : 0);
  });
}

for (const width of [1400, 375]) {
  test(`Regression suites lists, opens and retires a suite at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so this answers first.
    const published: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.publish", (route) => {
      published.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fulfill({ json: { written: true, conflict: false, revision: SUITES[0].revision + 1 } });
    });

    await page.goto("/admin/suites");
    await expect(page.getByRole("heading", { level: 1, name: "Regression suites", exact: true })).toBeVisible();
    const table = page.getByRole("table", { name: "Regression suites", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(SUITES.length);
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    // The retired suite says what it covers: nothing.
    await expect(table.getByText("Covers nothing", { exact: true })).toHaveCount(1);
    await expect(table.getByText("billing/plans/", { exact: true })).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    // A row opens the suite at its own address.
    await table.getByRole("button", { name: "finance", exact: true }).click();
    await expect(page).toHaveURL(/[?&]suite=finance(&|$)/);
    await expect(page.getByRole("heading", { level: 1, name: "finance", exact: true })).toBeVisible();
    await expect(page.getByRole("list", { name: "Memory keys", exact: true }).getByRole("listitem")).toHaveCount(2);
    const cases = page.getByRole("table", { name: "Cases", exact: true });
    await expect(cases.locator("tbody tr")).toHaveCount(3);
    await expect(cases.getByText("Thirty days from delivery.", { exact: true })).toHaveCount(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
    // A case opens with its expected answer and the origin runs it was served.
    await cases.getByRole("button", { name: "refund-window", exact: true }).click();
    const opened = page.getByRole("dialog", { name: "Edit case refund-window", exact: true });
    await expect(opened.getByLabel("Expected behaviour or rubric", { exact: true })).toHaveValue(
      "Thirty days from delivery.",
    );
    await expect(opened.getByRole("list", { name: "Origin runs", exact: true }).getByRole("listitem")).toHaveCount(1);
    expect(await violations(page)).toEqual([]);
    await opened.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(opened).toHaveCount(0);

    // Back restores the list with the focus on the row that was opened, and Retire asks
    // before it publishes.
    await page.getByRole("button", { name: "Back to Regression suites", exact: true }).click();
    await expect(table.locator("tbody tr")).toHaveCount(SUITES.length);
    await expect(table.getByRole("button", { name: "finance", exact: true })).toBeFocused();
    await page.getByRole("button", { name: "Actions for finance", exact: true }).click();
    await page.getByRole("menuitem", { name: "Retire…", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Retire finance?", exact: true });
    await expect(
      dialog.getByText(
        "This suite will cover no key and no document. Its cases stay stored until the namespace is erased.",
      ),
    ).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(published).toEqual([]);
    await dialog.getByRole("button", { name: "Retire", exact: true }).click();
    await expect.poll(() => published.length).toBe(1);
    expect(published[0]).toMatchObject({
      suite: "finance",
      expected_revision: SUITES[0].revision,
      memory_keys: [],
      memory_key_prefixes: [],
    });
    expect((published[0].cases as unknown[]).length).toBe(3);
  });

  test(`Regression suites creates a suite, edits a case and publishes at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so this answers first: the first publish creates the
    // suite, the second writes the revision after the one the page read.
    const published: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.publish", (route) => {
      published.push(route.request().postDataJSON() as Record<string, unknown>);
      const revision = published.length === 1 ? 1 : SUITES[0].revision + 1;
      return route.fulfill({ json: { written: true, conflict: false, revision } });
    });

    await page.goto("/admin/suites");
    await page.getByRole("button", { name: "New suite", exact: true }).click();
    const created = page.getByRole("dialog", { name: "New suite", exact: true });
    await expect(created.getByText("The name cannot be changed.", { exact: false })).toBeVisible();
    await created.getByLabel("Name", { exact: true }).fill("finance");
    const addKey = created.getByRole("textbox", { name: "Add a memory key", exact: true });
    await addKey.fill("billing/tax");
    await addKey.press("Enter");
    await expect(created.getByRole("list", { name: "Memory keys", exact: true }).getByRole("listitem")).toHaveCount(1);
    await created.getByLabel("Case id", { exact: true }).fill("tax-rate");
    await created.getByLabel("Prompt", { exact: true }).fill("What is the tax rate?");
    await created.getByLabel("Expected behaviour or rubric", { exact: true }).fill("Twenty percent.");
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
    await created.getByRole("button", { name: "Create suite", exact: true }).click();
    await expect.poll(() => published.length).toBe(1);
    expect(published[0]).toMatchObject({
      suite: "finance",
      expected_revision: 0,
      memory_keys: ["billing/tax"],
      memory_key_prefixes: [],
    });

    // The suite opens at its address, with nothing to publish.
    await expect(page).toHaveURL(/[?&]suite=finance(&|$)/);
    await expect(page.getByRole("heading", { level: 1, name: "finance", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Publish", exact: true })).toHaveAttribute("aria-disabled", "true");

    // An edit is an unpublished change until Publish, which lists it first.
    const cases = page.getByRole("table", { name: "Cases", exact: true });
    await cases.getByRole("button", { name: "refund-window", exact: true }).click();
    const form = page.getByRole("dialog", { name: "Edit case refund-window", exact: true });
    await expect(form.getByLabel("Case id", { exact: true })).toHaveAttribute("readonly", "");
    await form.getByLabel("Expected behaviour or rubric", { exact: true }).fill("Sixty days from delivery.");
    expect(await violations(page)).toEqual([]);
    await form.getByRole("button", { name: "Save case", exact: true }).click();
    await expect(cases.getByText("Edited", { exact: true })).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    await page.getByRole("button", { name: "Publish (1)", exact: true }).click();
    const confirm = page.getByRole("dialog", { name: "Publish finance?", exact: true });
    await expect(confirm.getByRole("list", { name: "Cases edited", exact: true }).getByRole("listitem")).toHaveCount(1);
    expect(await violations(page)).toEqual([]);
    expect(published).toHaveLength(1);
    await confirm.getByRole("button", { name: "Publish", exact: true }).click();
    await expect.poll(() => published.length).toBe(2);
    expect(published[1]).toMatchObject({ suite: "finance", expected_revision: SUITES[0].revision });
    const sent = published[1].cases as { case_id: string; expectation: string }[];
    expect(sent).toHaveLength(3);
    expect(sent.find((c) => c.case_id === "refund-window")?.expectation).toBe("Sixty days from delivery.");
    await expect(page.getByText(`Published revision ${SUITES[0].revision + 1}`, { exact: true })).toBeVisible();
  });
}

// A proposal for a key the first suite covers, with the state the list serves on its row,
// and the results a runner recorded for its text: one case regressed, one could not run,
// one is unchanged.
const CHECKED = {
  memory_key: SUITES[0].memory_keys[0],
  memory_id: "proposal-refund-window",
  content_sha256: "c".repeat(64),
  agent: "billing-agent",
  actor: "process:sa:release-bot",
  value_preview: "A customer has sixty days to ask for a refund.",
  sensitivity: "",
  created_at: "2026-09-20T10:00:00Z",
  graded_passes: 2,
  graded_fails: 0,
  ready: "accept",
  checks: {
    suite: SUITES[0].suite,
    revision: SUITES[0].revision,
    state: "failed",
    passed: 1,
    failed: 1,
    unavailable: 1,
  },
};
const CHECKS = {
  covered: true,
  suite: SUITES[0].suite,
  revision: SUITES[0].revision,
  state: "failed",
  passed: 1,
  failed: 1,
  unavailable: 1,
  runner: "process:sa:eval-job",
  config: { model: "model-a", grader: "rubric", trials: "3 of 3" },
  recorded_at: "2026-09-21T08:00:00Z",
  earlier: 2,
  earlier_failed: 1,
  cases: [
    { case_id: "old-refund-window", kind: "must_not_state", baseline: "pass", candidate: "pass", change: "same" },
    {
      case_id: "plan-price-before-release",
      kind: "decline",
      baseline: "pass",
      candidate: "unavailable",
      change: "unavailable",
    },
    { case_id: "refund-window", kind: "expect", baseline: "pass", candidate: "fail", change: "regressed" },
  ],
  kinds: { expect: 1, decline: 1, must_not_state: 1 },
};

// The Suite checks panel of a proposal's review, in the Review queue: the state, the cases
// in a Click UI Table with the regressed one first, and a case opened to what it expects.
for (const width of [1400, 375]) {
  test(`A proposal's review shows its suite checks at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so these answer first.
    await page.route("**/v1/memory.proposals", (route) => route.fulfill({ json: { proposals: [CHECKED], total: 1 } }));
    await page.route("**/v1/memory.get_by_id", (route) =>
      route.fulfill({
        json: {
          found: true,
          memory_id: CHECKED.memory_id,
          namespace: NAMESPACE,
          memory_key: CHECKED.memory_key,
          content_sha256: CHECKED.content_sha256,
          value: "A customer has sixty days from delivery to ask for a refund.",
          version: 1,
          pinned: false,
          created_at: null,
        },
      }),
    );
    const asked: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.results", (route) => {
      asked.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fulfill({ json: CHECKS });
    });
    // The case text is installApi's answer: only the request is kept here.
    const read: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.get", (route) => {
      read.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fallback();
    });

    await page.goto("/admin/review_queue?tab=proposals");
    await page.getByRole("button", { name: CHECKED.memory_key, exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Review proposal", exact: true });
    const checks = dialog.getByRole("region", { name: "Suite checks", exact: true });
    await expect(checks.getByText("1 failed", { exact: true })).toBeVisible();
    await expect(checks.getByText("2 earlier result sets, 1 failed", { exact: true })).toBeVisible();
    // The results are read for the hash the review read, and the cases once, at their revision.
    expect(asked).toEqual([
      expect.objectContaining({ memory_key: CHECKED.memory_key, content_sha256: CHECKED.content_sha256 }),
    ]);
    expect(read).toEqual([expect.objectContaining({ suite: CHECKS.suite, revision: CHECKS.revision })]);

    const cases = checks.getByRole("table", { name: "Case results", exact: true });
    await expect(cases.locator("tbody tr")).toHaveCount(3);
    await expect(cases.locator("tbody tr").first()).toContainText("refund-window");
    await expect(cases.locator("tbody tr").first().getByText("Regressed", { exact: true })).toBeVisible();
    await expect(cases.getByText("Thirty days from delivery.", { exact: true })).toHaveCount(0);
    const toggle = cases.getByRole("button", { name: "refund-window", exact: true });
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    await expect(cases.getByText("Thirty days from delivery.", { exact: true })).toBeVisible();
    await expect(
      checks.getByText("A pass says the candidate did not break these cases, and nothing about other questions."),
    ).toBeVisible();
    // The dialog holds its table: neither it nor the page scrolls sideways.
    expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });
}
