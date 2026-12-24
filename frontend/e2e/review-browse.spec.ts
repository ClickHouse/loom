import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { installApi, NAMESPACE } from "./fixtures";

for (const width of [1400, 375]) {
  test(`browse tabs explain empty lists and lead to live findings at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    const current = {
      memory_id: "newer",
      memory_key: "hint:current",
      agent: "support",
      user_id: "-",
      session_id: "-",
    };
    const entries = {
      "memory.auto_retirements": {
        rows: [
          {
            ...current,
            memory_id: "older",
            memory_key: "hint:earlier",
            superseded_by: current.memory_id,
            superseded_by_key: current.memory_key,
            reason: "conflict_resolver",
            ts: new Date(Date.now() - 60_000).toISOString(),
          },
        ],
        next_cursor: null,
      },
      "memory.statuses": { rows: [{ memory_id: "older", status: "superseded", superseded_by: "newer" }] },
      "conflicts.allowlist_list": { rows: [] },
      "stewardship.list": { items: [], counts: { total: 0 }, fallback_steward: "lead" },
      "knowledge.schema_checks.list": { items: [], counts: { total: 0, by_state: {} } },
      "curator.status": {
        state: "off",
        stale: { items: [{ ...current, title: "Linked code changed", code: "stale_link" }] },
      },
      "memory.definitions.disputes": { disputes: [], compared: 0, skipped: 0, unread_names: [] },
      "memory.definitions.list": { definitions: [], count: 0, ceiling: 500 },
      "knowledge.reports.list": { reports: [], truncated: false },
      "knowledge.corrections.list": { items: [], next_cursor: "" },
    };
    for (const [op, json] of Object.entries(entries)) {
      await page.route(`**/v1/${op}`, (route) => route.fulfill({ json }));
    }
    const button = (name: string) => page.getByRole("button", { name, exact: true });
    const visit = async (tab: string) => {
      await page.goto(`/admin/review_queue?namespace=${NAMESPACE}&tab=${tab}`);
      await expect(page.getByRole("tab", { selected: true })).toBeVisible();
    };
    const check = async () => {
      expect(await page.locator("main").evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
      expect(await violations(page)).toEqual([]);
    };
    await visit("auto");
    await expect(button("Open retired memory hint:earlier")).toBeVisible();
    await expect(button("Open replacement memory hint:current")).toBeVisible();
    await check();
    await visit("exceptions");
    await button("Open Definitions").press("Enter");
    await expect(page.getByRole("heading", { level: 1 })).toBeFocused();
    await expect(page.getByText("No definitions were compared.")).toBeVisible();
    await expect(button("Open Memories")).toBeVisible();
    await expect(page).toHaveURL(/tab=definitions/);
    await check();
    await visit("stewardship");
    await expect(page.getByText("No items assigned for review")).toBeVisible();
    await expect(button("Open Documents")).toBeVisible();
    await check();
    await visit("schema_checks");
    await expect(button("Open Documents")).toBeVisible();
    await check();
    await visit("curator");
    await expect(page.getByText("Schedule off")).toBeVisible();
    await button("Out of date (1)").click();
    await expect(page.getByRole("region", { name: "Out of date" })).toBeFocused();
    await check();
    await visit("corrections");
    await button("Open Reports").click();
    await expect(page).toHaveURL(/tab=reports/);
    await button("Show all reports").press("Enter");
    await expect(page.getByRole("heading", { level: 1 })).toBeFocused();
    await expect(page.getByRole("heading", { name: "No reports" })).toBeVisible();
    await check();
    await button("Open Memories").click();
    await expect(page).toHaveURL(`/memories?namespace=${NAMESPACE}`);
  });
}
