import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, SUITES } from "./fixtures";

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
