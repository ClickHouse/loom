import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// A collection's Share dialog grants it to the public: the dry run counts what the grant
// opens, and Confirm sends the dry run's hash. The grant reads "Public: readable outside the
// org". Removing it asks the server what the revoke hides first; a server a release behind
// refuses that dry run, and the confirm says it cannot count the rows yet. While the org's
// public grants are off the dialog offers no such grant, and says so for `public` typed.

const at = "2026-09-17T14:50:28Z";
const HASH = "b".repeat(64);
const ACTION = "Grant readable outside the org…";
const TITLE = "Make this readable outside the org?";
const PUBLIC = "Public: readable outside the org";
const OFF = "Public grants are off for this org. An org admin turns them on in Guardrails.";
const COLLECTIONS = [
  { namespace: "col-eng", parent: "", personal: false, role: "admin", description: "", title: "Engineering" },
];
const PREVIEW = {
  items_readable: 12,
  items_without_removals: 12,
  rows_readable: 30,
  feeding_sources: [{ name: "eng-wiki", kind: "web", sync_status: "ok", last_synced_at: at }],
  feeding_sources_truncated: false,
  lapsed_withheld: [],
  lapsed_withheld_truncated: false,
  shadow_rows_withheld: 0,
};

const grant = (subject: string, role = "viewer") => ({
  subject,
  role,
  status: "active",
  granted_at: at,
  granted_by: "e2e@example.com",
});

type Body = Record<string, unknown>;

async function open(page: Page, switchOn = true): Promise<{ created: Body[]; revoked: Body[] }> {
  let isPublic = false;
  const created: Body[] = [];
  const revoked: Body[] = [];
  await installApi(page, { knowledgeRows: 4, collections: COLLECTIONS });
  if (!switchOn)
    await page.route("**/v1/org.public_grants", (route) =>
      route.fulfill({
        json: {
          org: "dev",
          enabled: false,
          reason: "",
          updated_by: "",
          updated_at: null,
          collections: 0,
          repositories: 0,
        },
      }),
    );
  await page.route("**/v1/grants.list", (route) =>
    route.fulfill({
      json: { rows: [grant("e2e@example.com", "admin"), grant("group:eng"), ...(isPublic ? [grant("public")] : [])] },
    }),
  );
  await page.route("**/v1/grants.create", async (route) => {
    const body = route.request().postDataJSON() as Body;
    created.push(body);
    if (body.dry_run === true)
      return route.fulfill({
        json: { subject: "public", role: "viewer", granted: false, preview: { ...PREVIEW, preview_sha256: HASH } },
      });
    isPublic = true;
    return route.fulfill({ json: { subject: "public", role: "viewer", granted: true, applied: PREVIEW } });
  });
  await page.route("**/v1/grants.revoke", async (route) => {
    const body = route.request().postDataJSON() as Body;
    revoked.push(body);
    // A server a release behind has no revoke dry run, and refuses the key.
    if (body.dry_run === true)
      return route.fulfill({
        status: 422,
        json: {
          detail: {
            code: "UNKNOWN_ARGUMENT",
            message: "This server does not know `dry_run` on grants.revoke; nothing was changed.",
            ignored_args: ["dry_run"],
          },
        },
      });
    isPublic = false;
    return route.fulfill({ json: { revoked: true } });
  });
  await page.goto("/documents?collection=col-eng");
  return { created, revoked };
}

test("a platform admin grants a collection to the public after its dry run, and removes it on a server that cannot count what that hides", async ({
  page,
}) => {
  const { created, revoked } = await open(page);
  await page.getByRole("main").getByRole("button", { name: "Share", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Members of Engineering" });
  await dialog.getByRole("button", { name: ACTION }).click();
  const step = dialog.getByRole("region", { name: TITLE });
  await expect(step.getByText("12 items with no removal entry become readable outside the org.")).toBeVisible();
  await expect(step.getByText("Sources that write into it: eng-wiki.")).toBeVisible();
  expect(created[0]).toMatchObject({ namespace: "col-eng", subject: "public", role: "viewer", dry_run: true });
  expect(created[0]).not.toHaveProperty("preview_sha256");
  expect(await violations(page)).toEqual([]);

  await step.getByRole("button", { name: "Confirm" }).click();
  await expect(dialog.getByText(PUBLIC, { exact: true })).toBeVisible();
  await expect(step).toHaveCount(0);
  expect(created[1]).toMatchObject({ namespace: "col-eng", subject: "public", role: "viewer", preview_sha256: HASH });
  expect(created[1]).not.toHaveProperty("dry_run");
  await expect(dialog.getByRole("button", { name: ACTION })).toHaveCount(0);

  await dialog.getByRole("button", { name: `Remove ${PUBLIC}` }).click();
  const confirm = page.getByRole("dialog", { name: "Stop making Engineering readable outside the org?" });
  await expect(confirm).toContainText("This server cannot count the rows this hides yet.");
  await confirm.getByRole("button", { name: "Stop sharing", exact: true }).click();
  await expect(dialog.getByText(PUBLIC, { exact: true })).toHaveCount(0);
  expect(revoked.map((b) => [b.subject, b.dry_run])).toEqual([
    ["public", true],
    ["public", undefined],
  ]);
});

test("while the org's public grants are off the Share dialog offers no public grant, and says so for public typed", async ({
  page,
}) => {
  const { created } = await open(page, false);
  const switchRead = page.waitForResponse("**/v1/org.public_grants");
  await page.getByRole("main").getByRole("button", { name: "Share", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Members of Engineering" });
  await switchRead;
  await dialog.getByRole("button", { name: "Add member" }).click();
  const field = dialog.getByRole("textbox", { name: /to share with/ });
  await field.fill("public");
  await field.press("Enter");
  await expect(dialog.getByText(OFF)).toBeVisible();
  await expect(dialog.getByRole("button", { name: ACTION })).toHaveCount(0);
  expect(await violations(page)).toEqual([]);
  expect(created).toEqual([]);
});
