import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, NAMESPACE } from "./fixtures";

// The deployment's platform admin who administers no org: a sign-in LOOM_PLATFORM_ADMINS
// names, with the person's member role beside the operations role. platform_admin counts at
// no tenant check, so no page offers it an org admin's lists or reads the org whole for it.

/** Every `/v1/` path the page asks for, in order. */
function pathsOf(page: Page): string[] {
  const paths: string[] = [];
  page.on("request", (r) => {
    const path = new URL(r.url()).pathname;
    if (path.startsWith("/v1/")) paths.push(path);
  });
  return paths;
}

test("Users shows a platform admin alone the deployment's tabs and reads none of an org admin's lists", async ({
  page,
}) => {
  const paths = pathsOf(page);
  await installApi(page, { platformAdminAlone: true });
  // A tab mounts its panels only while selected, so the case asks for Operator access:
  // Users drops that tab for this sign-in and opens Credentials.
  await page.goto("/admin/users?tab=operators");
  await expect(page.getByRole("tablist", { name: "Users" }).getByRole("tab")).toHaveText(["Credentials", "Bots"]);
  // Credentials opens on the deployment's own list.
  await expect(page.getByText("No stored credentials")).toBeVisible();
  expect(paths).toContain("/v1/admin/credentials.list");
  for (const refused of ["/v1/credentials.list", "/v1/admin.users", "/v1/org.platform_grants", "/v1/org.owner.get"])
    expect(paths).not.toContain(refused);
  expect(await violations(page)).toEqual([]);
});

test("a platform admin alone's Audit log reads the selected namespace, not the whole org", async ({ page }) => {
  const calls = await installApi(page, { platformAdminAlone: true });
  await page.goto("/admin/activity");
  await expect.poll(() => calls.audit.length).toBeGreaterThan(0);
  expect(calls.audit[0].namespace).toBe(NAMESPACE);
});
