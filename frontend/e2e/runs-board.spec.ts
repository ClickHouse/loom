import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { activeRunSeeds, compareSeed, installCoordination } from "./coordination";
import { installApi, NAMESPACE } from "./fixtures";

// The Runs page opens on the board of active runs: the viewer's own first by repository,
// other people's folded under them, the runs closed in the last hour at the end. A row's
// goal opens the run over the board, two to four runs open side by side in Compare, and the
// rail's Runs entry counts the viewer's runs that need them.

async function board(page: Page) {
  const now = Date.now();
  await installApi(page);
  const calls = await installCoordination(page, {
    activeRuns: activeRunSeeds(now),
    runDetails: {
      "cc-board-1": compareSeed(now, "cc-board-1", [
        { path: "billing/invoice.py", source: "edited" },
        { path: "billing/tax.py", source: "declared" },
      ]),
      "cc-board-2": compareSeed(now, "cc-board-2", [
        { path: "billing/invoice.py", source: "declared" },
        { path: "web/footer.tsx", source: "edited" },
      ]),
    },
  });
  await page.goto("/runs");
  await expect(page.getByRole("button", { name: "Rename Invoice.total to amount" })).toBeVisible();
  return calls;
}

for (const width of [1280, 375]) {
  test.describe(`${width} px`, () => {
    test.use({ viewport: { width, height: 900 } });

    test("puts the viewer's runs first by repository and folds other people's", async ({ page }) => {
      const calls = await board(page);
      await expect(page.getByRole("tab", { name: "Active" })).toHaveAttribute("aria-selected", "true");
      const list = page.locator("#runs-board");
      await expect(list.getByRole("heading", { level: 2, name: "acme/api" })).toBeVisible();
      await expect(list.getByRole("heading", { level: 2, name: "acme/web" })).toBeVisible();
      const others = list.getByRole("button", { name: "Other people on acme/api (2)" });
      await expect(others).toHaveAttribute("aria-expanded", "false");
      await expect(list.getByRole("button", { name: "Completed (1)" })).toHaveAttribute("aria-expanded", "false");
      await expect(list.getByText("Overlap: billing/invoice.py with sam@example.com (codex, fix/tax)")).toBeVisible();
      await expect(list.getByRole("button", { name: "Answer 2 open questions" })).toBeVisible();
      expect(calls["run.active"]?.find((b) => b.my_repos)).toMatchObject({
        namespaces: [NAMESPACE],
        my_repos: true,
        with_intents: true,
        closed_within_seconds: 3600,
        limit: 200,
      });

      await others.click();
      await expect(list.getByRole("button", { name: "Split the tax helper" })).toBeVisible();
      await list.getByRole("button", { name: /ana@example\.com's codex run on feat\/parser/ }).click();
      await expect(page.getByText(/Details hidden: ask ana@example\.com for read on platform/)).toBeVisible();
      await page.keyboard.press("Escape");
      // The second line wraps under the first: nothing scrolls sideways.
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      expect(await violations(page)).toEqual([]);
    });
  });
}

test("the rail's Runs entry counts the viewer's runs that need them", async ({ page }) => {
  const calls = await board(page);
  const entry = page.getByRole("link", { name: /^Runs/ });
  await expect(entry.getByRole("img", { name: "2 runs need you" })).toBeVisible();
  expect(calls["run.active"]?.find((b) => b.mine)).toMatchObject({
    mine: true,
    states: ["waiting_on_person", "stuck"],
  });
});

test("a row's goal opens the run over the board, and Escape gives the focus back", async ({ page }) => {
  await board(page);
  const goal = page.getByRole("button", { name: "Rename Invoice.total to amount" });
  await goal.click();
  const dialog = page.getByRole("dialog", { name: "Rename Invoice.total to amount" });
  await expect(dialog).toBeVisible();
  expect(new URL(page.url()).searchParams.get("run")).toBe("cc-board-1");
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(goal).toBeFocused();
  expect(new URL(page.url()).searchParams.get("run")).toBeNull();
});

test("Space picks rows for Compare, which lays their files side by side", async ({ page }) => {
  await board(page);
  await page.getByRole("button", { name: "Rename Invoice.total to amount" }).focus();
  await page.keyboard.press(" ");
  await expect(page.getByRole("checkbox", { name: "Compare run cc-board-1" })).toBeChecked();
  // The stuck run sits between the two in acme/api; the footer run heads acme/web.
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("ArrowDown");
  await expect(page.getByRole("button", { name: "Fix the footer links" })).toBeFocused();
  await page.keyboard.press(" ");
  await expect(page.getByRole("checkbox", { name: "Compare run cc-board-2" })).toBeChecked();
  await page.getByRole("button", { name: "Compare", exact: true }).click();

  const dialog = page.getByRole("dialog", { name: "Compare runs" });
  const files = dialog.getByRole("table", { name: "Files" });
  await expect(files).toBeVisible();
  const rows = files.getByRole("row");
  await expect(rows).toHaveCount(4);
  await expect(rows.nth(1)).toContainText("billing/invoice.py");
  await expect(rows.nth(2)).toContainText("only in A");
  await expect(rows.nth(3)).toContainText("only in B");
  expect(await violations(page)).toEqual([]);
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
});

test("History lists the namespace's runs and writes its tab into the address", async ({ page }) => {
  await board(page);
  await page.getByRole("tab", { name: "History" }).click();
  expect(new URL(page.url()).searchParams.get("tab")).toBe("history");
  await page.getByRole("tab", { name: "Active" }).click();
  expect(new URL(page.url()).searchParams.get("tab")).toBeNull();
  await expect(page.getByRole("button", { name: "Rename Invoice.total to amount" })).toBeVisible();
});
