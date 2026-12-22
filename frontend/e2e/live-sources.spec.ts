import { expect, test, type Page } from "@playwright/test";
import { installApi, LIVE_DIGEST, liveSourceRow } from "./fixtures";

// Library → Sources → Live for a namespace admin: an add the checklist refuses names the
// failing item and registers nothing, and the fixed one registers; a spec is set and
// approved by the digest the dialog shows, then the source is removed once its name is
// typed; a server without live sources says so.

const LIVE = "/library?sources=open&sources_tab=live";

async function openTab(page: Page) {
  await page.goto(LIVE);
  await expect(page.getByRole("tab", { name: "Live" })).toHaveAttribute("aria-selected", "true");
}

test("an add the checklist refuses names the failing item, and the fixed one registers", async ({ page }) => {
  const api = await installApi(page, { liveSources: [] });
  const write = {
    item: 7,
    code: "grants",
    ok: false,
    sentence: "The user holds a grant beyond SELECT and SHOW.",
    statement: "REVOKE INSERT ON analytics.* FROM loom_reader",
    subject: "INSERT ON analytics.*",
  };
  let refusals = 1;
  await page.route("**/v1/live.source.add", async (route) => {
    if (refusals-- <= 0) return route.fallback();
    const detail = { code: "VALIDATION_ERROR", message: write.sentence, reason: "checklist", checks: [write] };
    return route.fulfill({ status: 422, contentType: "application/json", body: JSON.stringify({ detail }) });
  });
  await openTab(page);
  await expect(page.getByText("No live sources in this namespace.")).toBeVisible();
  await page.getByRole("button", { name: "Add live source" }).click();
  const dialog = page.getByRole("dialog", { name: "Add live source" });
  await dialog.getByLabel("Name", { exact: true }).fill("events");
  await dialog.getByLabel("Host", { exact: true }).fill("db.example.com");
  await dialog.getByLabel("Login", { exact: true }).fill("loom_reader");
  await dialog.getByLabel("Credential", { exact: true }).fill("a-password-for-e2e");
  await dialog.getByLabel("Table 1", { exact: true }).fill("analytics.events");
  await dialog.getByRole("button", { name: "Add", exact: true }).click();
  await expect(dialog.getByText("Nothing was registered.")).toBeVisible();
  await expect(dialog.getByText(write.sentence)).toBeVisible();
  await expect(dialog.getByText(write.statement)).toBeVisible();
  // The credential is not kept once the request is sent: it is typed again.
  await expect(dialog.getByLabel("Credential", { exact: true })).toHaveValue("");
  await dialog.getByLabel("Credential", { exact: true }).fill("a-password-for-e2e");
  await dialog.getByRole("button", { name: "Add", exact: true }).click();
  await expect(dialog).toBeHidden();
  const table = page.getByRole("table", { name: "Live sources" });
  await expect(table.getByRole("button", { name: "events" })).toBeVisible();
  const adds = api.live.filter((c) => c.op === "live.source.add");
  expect(adds).toHaveLength(1);
  expect(adds[0]).toMatchObject({ name: "events", host: "db.example.com", objects: ["analytics.events"] });
});

test("a spec is approved by the digest shown, and the source removed once its name is typed", async ({ page }) => {
  const api = await installApi(page, { liveSources: [liveSourceRow()] });
  await openTab(page);
  const table = page.getByRole("table", { name: "Live sources" });
  await table.getByRole("button", { name: "events" }).click();
  await page.getByRole("button", { name: "Set spec" }).click();
  const spec = page.getByRole("dialog", { name: "Set the spec of events" });
  await spec.getByLabel("Spec (JSON)").fill(JSON.stringify({ operations: [] }));
  await spec.getByRole("button", { name: "Set spec" }).click();
  const review = page.getByRole("dialog", { name: "Approve the spec of events" });
  await expect(review.getByText(LIVE_DIGEST)).toBeVisible();
  await expect(review.getByText("New operation")).toBeVisible();
  await review.getByRole("button", { name: `Approve spec ${LIVE_DIGEST.slice(0, 12)}` }).click();
  await expect(review).toBeHidden();
  await expect(page.getByRole("table", { name: "Operations of events" })).toBeVisible();
  expect(api.live.filter((c) => c.op === "live.source.approve")).toEqual([
    expect.objectContaining({ name: "events", digest: LIVE_DIGEST }),
  ]);

  await page.getByRole("button", { name: "Remove" }).click();
  const remove = page.getByRole("dialog", { name: "Remove live source" });
  await expect(remove.getByText("Removes events, its stored credential and its operations.")).toBeVisible();
  const confirm = remove.getByRole("button", { name: "Remove" });
  await expect(confirm).toBeDisabled();
  await remove.getByLabel("Type events to confirm").fill("events");
  await confirm.click();
  await expect(remove.getByText("Removed events.")).toBeVisible();
  // The footer's Close: the dialog's corner button carries the same name and no text.
  await remove.getByRole("button", { name: "Close", exact: true }).filter({ hasText: "Close" }).click();
  await expect(page.getByText("No live sources in this namespace.")).toBeVisible();
  expect(api.live.filter((c) => c.op === "live.source.remove").map((c) => Boolean(c.apply))).toEqual([false, true]);
});

test("a server without live sources says so and reads nothing more", async ({ page }) => {
  const api = await installApi(page, { liveSources: "absent" });
  await openTab(page);
  await expect(page.getByText("This server does not serve live sources yet.")).toBeVisible();
  await expect(page.getByRole("table", { name: "Live sources" })).toHaveCount(0);
  expect(api.live.map((c) => c.op)).toEqual(["live.source.list"]);
});
