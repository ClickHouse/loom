import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// The Review queue's Stewardship tab: who answers for each shared memory, in a Click UI
// Table (a list of cards under 769 px), with the namespace's counts, the fallback steward
// and the item dialog a row's key opens. At desktop and phone width it has rows, stays clean
// under axe and never scrolls the page sideways.

const LIST = {
  items: [
    {
      target_kind: "memory",
      target_key: "glossary/service-level-agreement-for-enterprise-support-with-a-long-key-that-must-wrap",
      agent: "-",
      steward: "",
      responsible: "lead@example.com",
      review_every_days: 90,
      state: "never_reviewed",
      problem: "unassigned",
    },
    {
      target_kind: "memory",
      target_key: "on-call-rota",
      agent: "support",
      steward: "group:ops",
      responsible: "lead@example.com",
      review_every_days: 30,
      state: "never_reviewed",
      problem: null,
    },
    {
      target_kind: "memory",
      target_key: "old-runbook",
      agent: "-",
      steward: "ana@example.com",
      responsible: "ana@example.com",
      review_every_days: 365,
      state: "missing",
      problem: "steward_no_grant",
    },
    {
      target_kind: "memory",
      target_key: "refund-window",
      agent: "-",
      steward: "ana@example.com",
      responsible: "ana@example.com",
      review_every_days: 180,
      state: "never_reviewed",
      problem: null,
    },
  ],
  truncated: false,
  counts: {
    total: 4,
    by_state: { never_reviewed: 3, missing: 1 },
    by_problem: { unassigned: 1, steward_no_grant: 1 },
  },
  fallback_steward: "lead@example.com",
  fallback_problem: null,
};

const READ = {
  found: true,
  item: {
    ...LIST.items[3],
    assigned_by: "lead@example.com",
    assigned_at: new Date(Date.now() - 3 * 24 * 60 * 60_000).toISOString(),
  },
  reviews: [],
};

/** Neither the document nor the scrolling main is wider than the window. */
async function sideways(page: Page): Promise<number> {
  return page.evaluate(() => {
    const main = document.getElementById("main");
    const doc = document.documentElement.scrollWidth - window.innerWidth;
    return Math.max(doc, main ? main.scrollWidth - main.clientWidth : 0);
  });
}

for (const width of [1400, 375]) {
  test(`the Stewardship tab lists who answers for what at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so these answer first.
    let reads = 0;
    await page.route("**/v1/stewardship.list", (route) => {
      reads += 1;
      return route.fulfill({ json: LIST });
    });
    await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: READ }));
    await page.goto("/admin/review_queue");
    await expect(page.locator("main h1").first()).toBeVisible();
    const tab = page.getByRole("tab", { name: "Stewardship", exact: true });
    await expect(tab).toBeVisible();
    // The register is read when the tab opens, not with the page.
    expect(reads).toBe(0);
    await tab.click();
    const table = page.getByRole("table", { name: "Stewardship", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(4);
    expect(reads).toBe(1);
    await expect(page.getByText(/^In this namespace: 4 items under stewardship/)).toBeVisible();
    await expect(page.getByText("Fallback steward: lead@example.com", { exact: true })).toBeVisible();
    await expect(table.getByText("No steward", { exact: true })).toBeVisible();
    await expect(table.getByText("Steward has no writer grant", { exact: true })).toBeVisible();
    await expect(table.getByText("Item unavailable", { exact: true })).toBeVisible();
    await expect(table.getByText("group ops", { exact: true })).toBeVisible();
    await expect(table.getByText("falls to lead@example.com", { exact: true })).toHaveCount(2);
    await expect(page.getByRole("button", { name: "Mine", exact: true })).toHaveAttribute("aria-pressed", "false");
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    // A row's key opens the item: its steward, its interval and who assigned it.
    await table.getByRole("button", { name: "refund-window", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Stewardship · refund-window", exact: true });
    await expect(dialog.getByText("every 180 days")).toBeVisible();
    await expect(dialog.getByText("by lead@example.com")).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });
}
