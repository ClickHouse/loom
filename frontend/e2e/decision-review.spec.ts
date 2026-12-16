import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { decisionReviewed, installApi, meetingDecision, posted } from "./fixtures";

// A person reviews a decision mined from a meeting in the memory drawer, against a mocked
// API. A participant confirms it: Confirm takes Verify's place, sends the hash of the text the
// drawer shows, and the toast's Undo withdraws the confirmation. A writer edits and confirms
// it, or marks it wrong and undoes the mark.

const KEY = "decision:redis";
const OPEN = `/memories?memory=${encodeURIComponent(KEY)}`;

test("a participant confirms a meeting decision as written, and Undo withdraws it", async ({ page }) => {
  await installApi(page);
  const reviews: Record<string, unknown>[] = [];
  let decision = meetingDecision(KEY);
  await page.route("**/v1/memory.get", (r) => r.fulfill({ json: decision }));
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    const answer = decisionReviewed(decision, call);
    decision = meetingDecision(KEY, {
      confirmation: answer.confirmation,
      review_actions: call.action === "confirm" ? ["withdraw"] : ["confirm"],
      caller_review: call.action === "confirm" ? "confirm" : "",
    });
    return r.fulfill({ json: answer });
  });
  await page.goto(OPEN);
  const drawer = page.getByRole("dialog", { name: KEY });
  const confirm = drawer.getByRole("button", { name: "Confirm" });
  await expect(confirm).toBeVisible();
  await drawer.getByRole("button", { name: "More actions" }).click();
  await expect(page.getByRole("menuitem", { name: "Verify" })).toHaveCount(0);
  await page.keyboard.press("Escape");
  expect(await violations(page)).toEqual([]);

  await confirm.click();
  const toast = page.locator("[data-toast-viewport] [data-toast-kind]").filter({
    hasText: "Confirmed. Shown as confirmed by you (participant).",
  });
  await expect(toast).toBeVisible();
  expect(reviews[0]).toMatchObject({
    memory_id: decision.memory_id,
    action: "confirm",
    if_match_sha256: meetingDecision(KEY).content_sha256,
  });
  await expect(drawer.getByRole("button", { name: "Withdraw my confirmation" })).toBeVisible();

  await toast.getByRole("button", { name: "Undo" }).click();
  await expect(
    page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Confirmation withdrawn." }),
  ).toBeVisible();
  expect(reviews[1]).toMatchObject({ memory_id: decision.memory_id, action: "withdraw" });
  expect(reviews[1]).not.toHaveProperty("if_match_sha256");
  await expect(drawer.getByRole("button", { name: "Confirm" })).toBeVisible();
});

test("a writer edits and confirms a meeting decision, sending only the field changed", async ({ page }) => {
  await installApi(page);
  const reviews: Record<string, unknown>[] = [];
  let decision = meetingDecision(KEY, { review_actions: ["confirm", "correct", "reject"] });
  await page.route("**/v1/memory.get", (r) => r.fulfill({ json: decision }));
  await page.route("**/v1/decision.chain", (r) =>
    r.fulfill({
      json: {
        seed_decision: {
          memory_key: KEY,
          scenario: "Session cache",
          outcome: "Drop the Redis session cache",
          reasoning: "One cache is enough",
          alternatives: ["Keep both"],
          decision_maker: "",
          made_at: "2026-12-01T10:00:00Z",
        },
        nodes: [],
      },
    }),
  );
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    const answer = {
      ...decisionReviewed(decision, { action: "confirm" }),
      content_sha256: "d".repeat(64),
    };
    decision = meetingDecision(KEY, { review_actions: ["withdraw"], caller_review: "correct" });
    return r.fulfill({ json: answer });
  });
  await page.goto(OPEN);
  const drawer = page.getByRole("dialog", { name: KEY });
  await expect(drawer.getByRole("button", { name: "Edit", exact: true })).toHaveCount(0);
  await drawer.getByRole("button", { name: "Edit and confirm…" }).click();
  const editor = page.getByRole("dialog", { name: "Edit and confirm" });
  const outcome = editor.getByLabel("Outcome");
  await expect(outcome).toHaveValue("Drop the Redis session cache");
  await outcome.fill("Keep the in-process cache at 80 MB");
  await editor.getByRole("button", { name: "Save and confirm" }).click();
  const edited = page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Edited and confirmed." });
  await expect(edited).toBeVisible();
  // No Undo: a withdraw takes back the confirmation, never the edit.
  await expect(edited.getByRole("button", { name: "Undo" })).toHaveCount(0);
  expect(reviews[0]).toMatchObject({
    action: "correct",
    if_match_sha256: meetingDecision(KEY).content_sha256,
    fields: { outcome: "Keep the in-process cache at 80 MB" },
  });
  await expect(drawer.getByRole("button", { name: "Withdraw my confirmation (your edit stays)" })).toBeVisible();
});

test("a writer marks a meeting decision wrong, and Undo reopens it", async ({ page }) => {
  await installApi(page);
  const reviews: Record<string, unknown>[] = [];
  const marked = {
    state: "unconfirmed",
    by: [],
    process_checked: false,
    stale_review: false,
    needs_evidence: false,
    marked_wrong: { actor: "human:e2e@example.com", at: "2026-12-14 08:00:00" },
  };
  let decision = meetingDecision(KEY, { review_actions: ["confirm", "correct", "reject"] });
  await page.route("**/v1/memory.get", (r) => r.fulfill({ json: decision }));
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    const reject = call.action === "reject";
    const answer = {
      ...decisionReviewed(decision, { action: "withdraw" }),
      status: reject ? "rejected" : "active",
      reopened: !reject,
    };
    decision = reject
      ? meetingDecision(KEY, {
          status: "rejected",
          confirmation: marked,
          review_actions: ["withdraw"],
          caller_review: "reject",
        })
      : meetingDecision(KEY, { review_actions: ["confirm", "correct", "reject"] });
    return r.fulfill({ json: answer });
  });
  await page.goto(OPEN);
  const drawer = page.getByRole("dialog", { name: KEY });
  await drawer.getByRole("button", { name: "Mark as wrong…" }).click();
  const dialog = page.getByRole("dialog", { name: "Mark as wrong" });
  await expect(dialog).toContainText("Loom will not mine it again from this quote in this transcript");
  await dialog.getByLabel(/Reason/).fill("Not decided in this meeting");
  await dialog.getByRole("button", { name: "Mark as wrong", exact: true }).click();
  const toast = page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Marked as wrong." });
  await expect(toast).toBeVisible();
  expect(reviews[0]).toMatchObject({ action: "reject", reason: "Not decided in this meeting" });
  await expect(drawer.getByText("Marked wrong", { exact: true })).toBeVisible();
  await expect(drawer.getByRole("button", { name: "Reopen" })).toBeVisible();

  await toast.getByRole("button", { name: "Undo" }).click();
  await expect(
    page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Decision reopened." }),
  ).toBeVisible();
  expect(reviews[1]).toMatchObject({ action: "withdraw" });
  await expect(drawer.getByRole("button", { name: "Mark as wrong…" })).toBeVisible();
});
