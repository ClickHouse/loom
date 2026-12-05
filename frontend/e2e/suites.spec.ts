import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, NAMESPACE, SUITES } from "./fixtures";

// The Regression suites page: the namespace's suites in a Click UI Table (a list of cards
// under 769 px), one suite's selection and cases at its address, and Retire. At desktop
// and phone width it has rows, stays clean under axe and never scrolls the page sideways.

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
    const toggle = cases.getByRole("button", { name: "refund-window", exact: true });
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    await expect(cases.getByText("Thirty days from delivery.", { exact: true })).toBeVisible();
    await expect(cases.getByRole("list", { name: "Origin runs", exact: true }).getByRole("listitem")).toHaveCount(1);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    // Back restores the list with the focus on the row that was opened, and Retire asks
    // before it publishes.
    await page.getByRole("button", { name: "Back to Regression suites", exact: true }).click();
    await expect(table.locator("tbody tr")).toHaveCount(SUITES.length);
    await expect(table.getByRole("button", { name: "finance", exact: true })).toBeFocused();
    await page.getByRole("button", { name: "Actions for finance", exact: true }).click();
    await page.getByRole("menuitem", { name: "Retire…", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Retire finance?", exact: true });
    await expect(
      dialog.getByText("This suite will cover no key. Its cases stay stored until the namespace is erased."),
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
}

// A proposal for a key the first suite covers, and the results a runner recorded for its
// text: one case regressed, one could not run, one is unchanged.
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
