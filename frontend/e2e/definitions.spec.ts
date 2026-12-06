import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// The Review queue's Definitions tab: the names whose current definitions differ, each
// dispute's definitions side by side (one column under 768 px), then the namespace's shared
// definitions in a Click UI Table (a list of cards under 769 px), each with its status and the
// names another definition serves. At desktop and phone width it has rows, stays clean under
// axe and never scrolls the page sideways.

const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();

const LONG_BODY = `${"A person who signed in during the last 90 days, counted once per account. ".repeat(12)}Test accounts are left out.`;

// One name three definitions hold, as the server answers it: the claims in key order.
const DISPUTES = {
  disputes: [
    {
      names: ["active user", "au"],
      claims: [
        {
          memory_key: "definition/active-user",
          memory_id: "00000000-0000-0000-0000-0000000000a1",
          version: 3,
          content_sha256: "a".repeat(64),
          term: "Active user",
          aliases: ["AU"],
          body: "Signed in during the last 30 days.",
          applies_to: { team: "Growth" },
        },
        {
          memory_key: "definition/active-user-finance",
          memory_id: "00000000-0000-0000-0000-0000000000a2",
          version: 1,
          content_sha256: "b".repeat(64),
          term: "active user",
          aliases: ["au"],
          body: LONG_BODY,
          applies_to: {},
        },
        {
          memory_key: "definition/active-user-legacy-dashboard-with-a-long-key-that-must-wrap",
          memory_id: "00000000-0000-0000-0000-0000000000a3",
          version: 1,
          content_sha256: "c".repeat(64),
          term: "Active User",
          aliases: ["AU"],
          body: null,
          applies_to: {},
        },
      ],
      state: "suspected",
    },
  ],
  compared: 7,
  skipped: 1,
  capped: false,
  unread_names: [],
};

// As the server answers: the most recently shared first, and a name two governed definitions
// hold is served by the one shared last.
const DEFINITIONS = {
  count: 4,
  ceiling: 3,
  definitions: [
    {
      memory_key: "definition/engagement",
      promoted_at: ago(5),
      capped: false,
      term: "Engagement",
      aliases: ["engaged user"],
      verdict: "governed",
      lapse_reason: null,
      lost: [],
    },
    {
      memory_key: "definition/active-user",
      promoted_at: ago(90),
      capped: false,
      term: "Active user",
      aliases: ["active account", "engaged user"],
      verdict: "governed",
      lapse_reason: null,
      lost: [{ name: "engaged user", winner: "definition/engagement" }],
    },
    {
      memory_key: "definition/churn",
      promoted_at: ago(24 * 60),
      capped: false,
      term: "Churn",
      aliases: [],
      verdict: "lapsed",
      lapse_reason: "changed",
      lost: [],
    },
    {
      memory_key: "definition/retention-window",
      promoted_at: ago(3 * 24 * 60),
      capped: true,
      term: null,
      aliases: [],
      verdict: null,
      lapse_reason: null,
      lost: [],
    },
  ],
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
  test(`the Definitions tab lists shared definitions at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so this answers first.
    let reads = 0;
    await page.route("**/v1/memory.definitions.list", (route) => {
      reads += 1;
      return route.fulfill({ json: DEFINITIONS });
    });
    let disputeReads = 0;
    await page.route("**/v1/memory.definitions.disputes", (route) => {
      disputeReads += 1;
      return route.fulfill({ json: DISPUTES });
    });
    await page.goto("/admin/review_queue");
    await expect(page.locator("main h1").first()).toBeVisible();
    const tab = page.getByRole("tab", { name: "Definitions", exact: true });
    await expect(tab).toBeVisible();
    // Both reads are made when the tab opens, not with the page.
    expect(reads).toBe(0);
    expect(disputeReads).toBe(0);
    await tab.click();
    // The names that differ come first: one dispute, its three definitions in key order.
    const differing = page.getByRole("region", { name: "Names with definitions that differ", exact: true });
    await expect(differing.getByText("1 found", { exact: true })).toBeVisible();
    const dispute = differing.getByRole("region", { name: "active user, au", exact: true });
    await expect(dispute.getByRole("listitem")).toHaveCount(3);
    await expect(dispute.getByRole("button", { name: /^Open definition\// })).toHaveCount(3);
    await expect(dispute.getByText("It has no text field, so it is compared by its whole value.")).toBeVisible();
    // One side says which team it is for: the name still needs review.
    await expect(dispute.getByText("Needs review", { exact: true })).toBeVisible();
    await expect(dispute.getByText("Applies to: team Growth", { exact: true })).toBeVisible();
    await expect(dispute.getByText("Applies to: not declared", { exact: true })).toHaveCount(2);
    // The long text is cut until asked for.
    await expect(dispute.getByText("Test accounts are left out.", { exact: false })).toHaveCount(0);
    const all = dispute.getByRole("button", { name: "Show all", exact: true });
    await expect(all).toHaveAttribute("aria-expanded", "false");
    await all.click();
    await expect(dispute.getByText("Test accounts are left out.", { exact: false })).toBeVisible();
    await expect(differing.getByText(/^1 definition was not compared:/)).toBeVisible();
    expect(disputeReads).toBe(1);
    const table = page.getByRole("table", { name: "Shared definitions", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(4);
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    expect(reads).toBe(1);
    await expect(page.getByRole("heading", { name: "Shared definitions", level: 2 }).locator("xpath=..")).toContainText(
      "3 of 4 checked",
    );
    await expect(table.getByText("Governed", { exact: true })).toHaveCount(2);
    await expect(table.getByText("Lapsed", { exact: true })).toBeVisible();
    await expect(table.getByText("Not checked", { exact: true })).toBeVisible();
    await expect(table.getByText(/Its definition was edited after it was shared\./)).toBeVisible();
    await expect(table.getByRole("button", { name: "Open Engagement", exact: true })).toBeVisible();
    await expect(table.getByRole("button", { name: "definition/retention-window", exact: true })).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });
}
