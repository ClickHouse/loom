import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, NAMESPACE, posted } from "./fixtures";

for (const status of ["failed", "completed"] as const) {
  test(`a ${status} erasure with a withheld receipt never claims nothing remains`, async ({ page }, testInfo) => {
    await installApi(page, { viewer: true });
    const now = new Date().toISOString();
    const row = {
      erasure_id: "e1",
      scope_type: "namespace",
      scope_value: NAMESPACE,
      requester: "ops",
      status,
      requested_at: now,
      completed_at: now,
      failure_reason: status === "failed" ? "ERASURE_FAILED" : "",
      steps_completed_count: 3,
      reversals_count: 0,
      residue_count: 0,
      verified_at: null,
    };
    await page.route("**/v1/erasure.list", (r) => r.fulfill({ json: { rows: [row] } }));
    await page.route("**/v1/erasure.status", (r) =>
      r.fulfill({ json: { ...row, found: true, current_step: 3, residue: {}, census: null } }),
    );
    await page.goto("/admin/legal-holds?tab=erasures");
    await page.getByRole("button", { name: /Details of the erasure of/ }).click();
    const dialog = page.getByRole("dialog", { name: "Erasure details" });
    await expect(dialog.getByText("Counts unavailable", { exact: true })).toBeVisible();
    await expect(dialog.getByText("Nothing", { exact: true })).toHaveCount(0);
    await expect(dialog.getByText("Verified", { exact: true })).toHaveCount(0);
    expect(await violations(page)).toEqual([]);
    await page.screenshot({ path: testInfo.outputPath("receipt.png") });
    await dialog.getByRole("button", { name: "Close", exact: true }).filter({ hasText: "Close" }).click();
    await expect(dialog).toHaveCount(0);
  });
}

/** A `namespace.list_mine` row: admin on a memory namespace. */
const mineRow = (namespace: string) => ({
  namespace,
  role: "admin",
  status: "active",
  visibility: "private",
  kind: "memory",
  description: "",
  joined_at: "2026-01-01T00:00:00Z",
  is_new: false,
});

/** The Erase data dialog of an org admin whose namespaces are `names`, on Chosen namespaces
 *  with each ticked, and the bodies `erasure.request` received. The list answers the new
 *  erasure once one was asked for. */
async function chosenNamespaces(page: Page, names: string[]) {
  await installApi(page, { mine: names.map(mineRow) });
  const sent: Record<string, unknown>[] = [];
  const now = new Date().toISOString();
  await page.route("**/v1/erasure.list", (route) =>
    route.fulfill({
      json: {
        rows: sent.map((body, i) => ({
          erasure_id: `e${i}`,
          scope_type: body.scope_type,
          scope_value: body.scope_value,
          requester: body.requester,
          status: "completed",
          requested_at: now,
          completed_at: now,
          failure_reason: "",
          steps_completed_count: 3,
          reversals_count: 0,
        })),
      },
    }),
  );
  await page.route("**/v1/erasure.request", (route) => {
    sent.push(posted(route));
    return route.fulfill({
      json: { erasure_id: "e0", status: "completed", steps: [], residue_count: 0, failure_reason: "" },
    });
  });
  await page.goto("/admin/legal-holds?tab=erasures");
  await page.getByRole("button", { name: "Erase data" }).click();
  const dialog = page.getByRole("dialog", { name: "Erase data" });
  await dialog.getByRole("radio", { name: "Chosen namespaces" }).click();
  for (const name of names) await dialog.getByRole("checkbox", { name, exact: true }).check();
  return { dialog, sent };
}

test("an org admin erases chosen namespaces as one erasure after the confirmation", async ({ page }) => {
  const { dialog, sent } = await chosenNamespaces(page, [NAMESPACE, "team"]);
  expect(await violations(page)).toEqual([]);
  await dialog.getByRole("button", { name: "Erase", exact: true }).click();
  const confirm = page.getByRole("dialog", { name: "Erase everything for 2 namespaces?" });
  await expect(confirm).toContainText(`${NAMESPACE}, team: every row is deleted`);
  await expect(confirm.getByRole("button", { name: "Cancel" })).toBeFocused();
  expect(await violations(page)).toEqual([]);
  expect(sent).toEqual([]);
  await confirm.getByRole("button", { name: "Erase", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  // One request, the ticked names in the group's order; every dashboard call names its consumer.
  expect(sent).toEqual([
    {
      consumer: "loom-ui",
      org: "dev",
      scope_type: "namespace_list",
      scope_value: JSON.stringify([NAMESPACE, "team"]),
      requester: "e2e@example.com",
    },
  ]);
  const row = page.getByRole("table", { name: "Erasures" }).getByRole("row").nth(1);
  await expect(row).toContainText(`2 namespaces: ${NAMESPACE}, team`);
  await expect(row).toContainText("External systems erased too");
});

// A layout guard: a message that names many namespaces leaves the answer within reach.
test("the confirmation of thirty chosen namespaces keeps its buttons in view", async ({ page }) => {
  const names = [NAMESPACE, ...Array.from({ length: 29 }, (_, i) => `team-${String(i + 1).padStart(2, "0")}`)];
  const { dialog } = await chosenNamespaces(page, names);
  await dialog.getByRole("button", { name: "Erase", exact: true }).click();
  const confirm = page.getByRole("dialog", { name: "Erase everything for 30 namespaces?" });
  for (const name of names) await expect(confirm).toContainText(name);
  await expect(confirm.getByRole("button", { name: "Cancel" })).toBeInViewport({ ratio: 1 });
  await expect(confirm.getByRole("button", { name: "Erase", exact: true })).toBeInViewport({ ratio: 1 });
});
