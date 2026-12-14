import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// An opened problem report on the Review queue's Reports tab: the section that lists the
// corrections opened on it, and the link from one to the Corrections tab, where it opens.

const REPORT = "0123456789abcdef0123456789abcdef";
const CORRECTION = "cor-0123456789abcdef0123-01";

const ROW = {
  report_id: REPORT,
  version: 2,
  kind: "incorrect",
  state: "open",
  target_kind: "memory",
  target_key: "policy/refund-window",
  target_version_text: "1765000000000000123",
  reporter: "ana@example.com",
  assignee: "",
  created_at: "2026-11-02T10:00:00Z",
  updated_at: "2026-11-03T10:00:00Z",
};
const DETAIL = {
  ...ROW,
  target_changed: false,
  problem: "The window is 14 days.",
  run_id: "run-7",
  evidence: ["run:run-9"],
  target_readable: true,
  filed_by_me: false,
  target_agent: "support",
  target_user_id: "-",
  target_session_id: "-",
};
const LISTED = {
  correction_id: CORRECTION,
  state: "open",
  result: "",
  plan_state: "",
  plan_items: 0,
  applied_items: 0,
  opened_by: "host@example.com",
  attempt: 1,
  cost_usd: 0,
  interrupted: false,
  opened_at: "2026-11-03T10:30:00Z",
  updated_at: "2026-11-03T11:00:00Z",
};
const OPENED = {
  ...LISTED,
  limits: { max_stages: 20, max_refs: 50, max_usd: 2.5, max_idle_s: 3600 },
  inputs: [{ ref: `report:${REPORT}`, kind: "report", revision_text: "2", changed_since: false }],
  stages: [],
  actions: ["cancel"],
  action_reasons: { apply: "state" },
};

test("an opened report lists its correction, and the link opens it from the keyboard", async ({ page }) => {
  await installApi(page);
  // Registered after installApi, so these answer first.
  await page.route("**/v1/knowledge.reports.list", (route) => route.fulfill({ json: { reports: [ROW] } }));
  await page.route("**/v1/knowledge.reports.get", (route) => route.fulfill({ json: { found: true, report: DETAIL } }));
  const asked: unknown[] = [];
  await page.route("**/v1/knowledge.corrections.list", (route) => {
    asked.push(route.request().postDataJSON());
    return route.fulfill({ json: { items: [LISTED], next_cursor: "" } });
  });
  await page.route("**/v1/knowledge.corrections.get", (route) =>
    route.fulfill({ json: { found: true, correction: OPENED } }),
  );

  await page.goto(`/admin/review_queue?tab=reports&report=${REPORT}`);
  const dialog = page.getByRole("dialog", { name: "Problem report", exact: true });
  await expect(dialog.getByRole("heading", { name: "Corrections", exact: true })).toBeVisible();
  const link = dialog.getByRole("link", { name: `Open correction ${CORRECTION}`, exact: true });
  await expect(link).toBeVisible();
  // The one read of the section names the report and its 20 rows.
  expect(asked).toHaveLength(1);
  expect(asked[0]).toMatchObject({ report_id: REPORT, limit: 20 });
  // The run and the run reference open the Runs page.
  await expect(dialog.getByRole("link", { name: "run-7", exact: true })).toHaveAttribute("href", /\/runs\?.*run=run-7/);
  await expect(dialog.getByRole("link", { name: "run:run-9", exact: true })).toHaveAttribute(
    "href",
    /\/runs\?.*run=run-9/,
  );
  expect(await violations(page)).toEqual([]);

  await link.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(new RegExp(`tab=corrections&correction=${CORRECTION}`));
  await expect(page.getByRole("heading", { name: "Correction", exact: true })).toBeVisible();
  await expect(page.getByRole("dialog", { name: "Problem report", exact: true })).toHaveCount(0);
  // The correction's input is the link back to the report.
  await expect(page.getByRole("link", { name: `report:${REPORT}`, exact: true })).toHaveAttribute(
    "href",
    new RegExp(`tab=reports&report=${REPORT}`),
  );
});
