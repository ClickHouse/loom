import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { decisionReviewed, installApi, meetingDecision, NAMESPACE, posted, queuePage, queueRow } from "./fixtures";

// A person reviews a decision mined from a meeting, against a mocked API. In the memory
// drawer a participant confirms it: Confirm takes Verify's place, sends the hash of the text
// the drawer shows, and the toast's Undo withdraws the confirmation. A writer edits and
// confirms it, or marks it wrong and undoes the mark. On the review queue's Meetings and
// chat tab a confirmed decision leaves the list, and one marked wrong moves to the Marked
// wrong view, where Reopen takes it back.

const KEY = "decision:redis";
const OPEN = `/memories?memory=${encodeURIComponent(KEY)}`;

test("Escape as More actions opens leaves the decision ready to review", async ({ page }) => {
  await installApi(page);
  await page.route("**/v1/memory.get", (r) => r.fulfill({ json: meetingDecision(KEY) }));
  await page.goto(OPEN);
  const drawer = page.getByRole("dialog", { name: KEY });
  const more = drawer.getByRole("button", { name: "More actions" });
  await expect(more).toBeVisible();

  // Send Escape on the first frame of the menu, before its keyboard effects settle.
  await page.evaluate(() => {
    const observer = new MutationObserver(() => {
      const menu = document.querySelector('[role="menu"][aria-label="More actions"]');
      if (!menu) return;
      observer.disconnect();
      menu.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    observer.observe(document.body, { childList: true, subtree: true });
  });
  await more.click();
  await expect(page.getByRole("menu", { name: "More actions" })).toBeHidden();
  await expect(more).toBeFocused();
  await expect(page.getByRole("tooltip")).toBeHidden();
  await expect(drawer.getByRole("button", { name: "Confirm" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
});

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
  await expect(page.getByRole("menu", { name: "More actions" })).toBeVisible();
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
  const previews: Record<string, unknown>[] = [];
  let decision = meetingDecision(KEY, { review_actions: ["confirm", "correct", "reject"] });
  await page.route("**/v1/memory.get", (r) => r.fulfill({ json: decision }));
  await page.route("**/v1/memory.get_by_id", (r) => {
    if (!posted(r).include_review_text) return r.fallback();
    expect(posted(r).memory_id).toBe(decision.memory_id);
    return r.fulfill({
      json: {
        ...decision,
        found: true,
        namespace: NAMESPACE,
        memory_key: KEY,
        version_text: "1152921504606846977",
        review_record_version: "1152921504606846991",
        review_text: {
          outcome: "Drop the Redis session cache",
          reasoning: "One cache is enough",
          alternatives: ["Keep both"],
        },
      },
    });
  });
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    if (call.dry_run) {
      // The editor's dry run on its first change: the decision as it stands.
      previews.push(call);
      return r.fulfill({ json: { ...decisionReviewed(decision, call), changed: false, dry_run: true } });
    }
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
  expect(reviews).toHaveLength(1);
  expect(reviews[0]).toMatchObject({
    action: "correct",
    if_match_sha256: meetingDecision(KEY).content_sha256,
    if_version: "1152921504606846977",
    if_record_version: "1152921504606846991",
    fields: { outcome: "Keep the in-process cache at 80 MB" },
  });
  expect(previews).toHaveLength(1);
  expect(previews[0]).toMatchObject({
    action: "correct",
    if_version: "1152921504606846977",
    if_record_version: "1152921504606846991",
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

test("the Decisions tab lists a waiting decision with its marks, and Confirm takes it off", async ({ page }) => {
  await installApi(page);
  const reads: Record<string, unknown>[] = [];
  const reviews: Record<string, unknown>[] = [];
  const row = queueRow("decision-rollout");
  await page.route("**/v1/decision.review_queue", (r) => {
    reads.push(posted(r));
    return r.fulfill({ json: queuePage(reviews.length ? [] : [row]) });
  });
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    return r.fulfill({ json: decisionReviewed(row, call) });
  });
  // The Review queue's counts: the tab counts what namespace.worklist counts, a departed
  // owner of open decisions among them.
  await page.route("**/v1/namespace.worklist", (r) =>
    r.fulfill({
      json: {
        kinds: [
          { kind: "discussion_decision", total: reviews.length ? 0 : 1, settle_role: "writer" },
          { kind: "decision_owner_inactive", total: 0, settle_role: "writer" },
        ],
      },
    }),
  );
  await page.goto("/admin/review_queue?tab=meetings_chat");
  const tab = page.getByRole("tab", { name: /Decisions/ });
  await expect(tab).toHaveAttribute("aria-selected", "true");
  await expect(tab).toContainText("1");
  const item = page.getByRole("listitem").filter({ hasText: "Roll out payments in Rusk at 18%" });
  const flag = item.getByRole("button", { name: "18% · number" });
  await expect(flag).toHaveAccessibleDescription("18% (check flag: number)");
  const span = await flag.getAttribute("aria-describedby");
  await expect(item.locator(`blockquote [id="${span}"] mark`)).toHaveText(/18%/);
  await expect(item.getByText("Ana Ruiz: Where do we start?")).toBeVisible();
  await expect(item.getByText("Cy: Agreed.")).toBeVisible();
  // The caller took part in the waiting decision's meeting, so the list opens on their own
  // conversations, in the server's default window.
  expect(reads.at(-1)).toMatchObject({ namespace: "bench", participant_mine: true });
  expect(reads.at(-1)).not.toHaveProperty("window_days");
  expect(await violations(page)).toEqual([]);

  await item.getByRole("button", { name: "Confirm" }).click();
  const dialog = page.getByRole("dialog", { name: "Confirm" });
  await expect(dialog).toContainText("Confirming marks 1 check flag as checked: 18% · number.");
  expect(reviews).toHaveLength(0);
  await dialog.getByRole("button", { name: "Confirm" }).click();
  await expect(page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: "Confirmed." })).toBeVisible();
  expect(reviews[0]).toMatchObject({
    memory_id: "m-decision-rollout",
    action: "confirm",
    if_match_sha256: row.content_sha256,
  });
  await expect(page.getByText("Nothing you took part in, own or confirmed.")).toBeVisible();
});

test("a complete owner filter ignores unrelated count warnings on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await installApi(page);
  await page.route("**/v1/decision.review_queue", (route) => {
    const read = posted(route);
    return route.fulfill({
      json: {
        ...queuePage([]),
        degraded: read.kind === "owner_unadmitted" ? [] : ["decision_trust: review_records_over_cap"],
      },
    });
  });
  await page.goto("/admin/review_queue?tab=meetings_chat&kind=owner_unadmitted");
  await expect(page.getByText("No private decisions have an owner who lost access.")).toBeVisible();
  await expect(page.getByText(/too many review records/)).toHaveCount(0);
  await page.getByRole("button", { name: "Show every decision that waits" }).click();
  await expect(page.getByText(/too many review records/)).toBeVisible();
  await expect(page.getByText("No decisions wait for review.")).toHaveCount(0);
});

test("Browse lets you open older decisions when roles are unread", async ({ page }) => {
  await installApi(page);
  await page.route("**/v1/namespace.worklist", (r) =>
    r.fulfill({
      json: { kinds: (posted(r).kinds as string[]).map((kind) => ({ kind, total: 0, settle_role: "writer" })) },
    }),
  );
  await page.route("**/v1/decision.review_queue", (r) => {
    const read = posted(r);
    const older = read.window_days === 0;
    return r.fulfill({
      json: {
        ...queuePage(older ? [queueRow("decision-rollout")] : []),
        degraded: older ? [] : ["decision_trust: roles_unread (TimeoutError)"],
        older_total: read.limit === 1 || older ? 0 : 2,
      },
    });
  });
  await page.goto("/admin/review_queue");
  await page
    .getByRole("navigation", { name: "Browse the review queue" })
    .getByRole("button", { name: "Decisions", exact: true })
    .click();
  await expect(page.getByRole("button", { name: "Waiting", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: "Retry checks" })).toBeVisible();
  await expect(page.getByText("2 older decisions wait.", { exact: true })).toBeVisible();
  await expect(page.getByText("No decisions wait for review.")).toHaveCount(0);
  await page.getByRole("button", { name: "Show older" }).click();
  await expect(page.getByRole("listitem").filter({ hasText: "Roll out payments in Rusk at 18%" })).toBeVisible();
});

test("Retry checks follows the new cursor to the last page the participant read", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await installApi(page);
  let passes = 0;
  const cursors: string[] = [];
  await page.route("**/v1/namespace.worklist", (r) =>
    r.fulfill({
      json: { kinds: (posted(r).kinds as string[]).map((kind) => ({ kind, total: 0, settle_role: "writer" })) },
    }),
  );
  await page.route("**/v1/decision.review_queue", (r) => {
    const read = posted(r);
    const first = queueRow("decision-rollout");
    if (read.limit === 1) return r.fulfill({ json: { ...queuePage([first]), participant_items: 2, total: 2 } });
    const cursor = String(read.cursor ?? "");
    cursors.push(cursor);
    if (!cursor) {
      passes++;
      return r.fulfill({ json: { ...queuePage([first]), next_cursor: "part-" + passes } });
    }
    if (cursor === "part-1")
      return r.fulfill({ json: { ...queuePage([]), degraded: ["decision_trust: item_facts_unread"] } });
    const later = queueRow("decision-staffing", { outcome: "Hire two engineers" });
    return r.fulfill({ json: queuePage(read.participant_mine ? [later] : []) });
  });
  await page.goto("/admin/review_queue?tab=meetings_chat");
  await page.getByRole("button", { name: "Load more", exact: true }).click();
  const retry = page.getByRole("button", { name: "Retry checks" });
  await retry.click();
  await expect(page.getByText("Hire two engineers", { exact: true })).toBeVisible();
  await expect(page.getByText("Roll out payments in Rusk at 18%", { exact: true })).toBeVisible();
  await expect(retry).toHaveCount(0);
  expect(cursors).toEqual(["", "part-1", "", "part-2"]);
});

for (const interrupted of [false, true]) {
  test(`a failed reviewer count leaves both decision pages available on a phone${interrupted ? " after a role failure" : ""}`, async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await installApi(page);
    let counts = 0;
    const cursors: string[] = [];
    await page.route("**/v1/namespace.worklist", (r) =>
      r.fulfill({
        json: { kinds: (posted(r).kinds as string[]).map((kind) => ({ kind, total: 0, settle_role: "writer" })) },
      }),
    );
    await page.route("**/v1/decision.review_queue", (r) => {
      const read = posted(r);
      const first = queueRow("decision-rollout");
      if (read.limit === 1) {
        counts++;
        if (interrupted && counts === 2)
          return r.fulfill({ json: { ...queuePage([first]), degraded: ["decision_trust: roles_unread"] } });
        return r.fulfill({ json: { ...queuePage([first]), no_reviewer_count: counts > 1 ? 2 : 0 } });
      }
      cursors.push(String(read.cursor ?? ""));
      if (read.cursor === "second")
        return r.fulfill({ json: queuePage([queueRow("decision-staffing", { outcome: "Hire two engineers" })]) });
      return r.fulfill({
        json: { ...queuePage([first]), next_cursor: "second", degraded: ["decision_trust: reviewer_count_unread"] },
      });
    });
    await page.goto("/admin/review_queue?tab=meetings_chat");
    await page.getByRole("button", { name: "Load more", exact: true }).click();
    await expect(page.getByText("Hire two engineers", { exact: true })).toBeVisible();
    const retry = page.getByRole("button", { name: "Retry checks" });
    await expect(retry).toBeVisible();
    await retry.click();
    if (interrupted) {
      await expect(retry).toBeEnabled();
      await retry.click();
    }
    await expect(page.getByText(/2 private decisions have no eligible reviewer/)).toBeVisible();
    await expect(page.getByText("Hire two engineers", { exact: true })).toBeVisible();
    await expect(page.getByText("Roll out payments in Rusk at 18%", { exact: true })).toBeVisible();
    await expect(retry).toHaveCount(0);
    expect(cursors).toEqual(["", "second"]);
    expect(counts).toBe(interrupted ? 3 : 2);
  });
}

for (const note of ["owners_unjudged", "person_unread"]) {
  test(`retrying an incomplete owner check keeps the decision list open (${note})`, async ({ page }) => {
    await installApi(page);
    let checked = false;
    let pages = 0;
    await page.route("**/v1/namespace.worklist", (r) => {
      const read = posted(r);
      if (read.fresh && !read.count_only) checked = true;
      return r.fulfill({
        json: {
          kinds: (read.kinds as string[]).map((kind) => ({ kind, total: 0, settle_role: "writer" })),
          degraded: checked ? [] : [`decision_people: ${note} (TimeoutError)`],
        },
      });
    });
    await page.route("**/v1/decision.review_queue", (r) => {
      if (posted(r).limit !== 1) pages++;
      return r.fulfill({ json: queuePage([]) });
    });
    await page.goto("/admin/review_queue?tab=meetings_chat");
    const retry = page.getByRole("button", { name: "Retry checks" });
    await expect(retry).toBeVisible();
    const empty = page.getByText("No decisions wait for review.", { exact: true });
    await expect(empty).toHaveCount(0);
    const unknown = page.getByText(/Counts unavailable for .*Decisions/);
    await expect(unknown).toBeVisible();
    await retry.click();
    await expect(empty).toBeVisible();
    await expect(unknown).toHaveCount(0);
    expect(pages).toBe(1);
    await expect(retry).toHaveCount(0);
    expect(checked).toBe(true);
  });
}

test("Browse explains why a private decision cannot be reviewed and still opens earlier marks", async ({ page }) => {
  await installApi(page);
  await page.route("**/v1/namespace.worklist", (r) =>
    r.fulfill({
      json: {
        kinds: (posted(r).kinds as string[]).map((kind) => ({ kind, total: 0, settle_role: "writer" })),
      },
    }),
  );
  await page.route("**/v1/decision.review_queue", (r) =>
    r.fulfill({
      json: { ...queuePage([]), no_reviewer_count: posted(r).marked_wrong ? 0 : 1 },
    }),
  );
  await page.goto("/admin/review_queue");
  await page
    .getByRole("navigation", { name: "Browse the review queue" })
    .getByRole("button", { name: "Decisions", exact: true })
    .click();
  await expect(page.getByText(/1 private decision has no eligible reviewer/)).toBeVisible();
  await expect(page.getByText("No decisions wait for review.")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Waiting", exact: true })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "Marked wrong" }).click();
  await expect(page.getByText("No decision is marked wrong.")).toBeVisible();
  await expect(page.getByText(/1 private decision has no eligible reviewer/)).toHaveCount(0);
});

test("a writer marks a waiting decision wrong, finds it under Marked wrong, and Reopen takes it back", async ({
  page,
}) => {
  await installApi(page);
  const reviews: Record<string, unknown>[] = [];
  let markedWrong = false;
  const waiting = queueRow("decision-rollout", { review_actions: ["confirm", "correct", "reject"] });
  const marked = queueRow("decision-rollout", {
    confirmation: {
      state: "unconfirmed",
      by: [],
      process_checked: false,
      stale_review: false,
      needs_evidence: false,
      marked_wrong: { actor: "human:e2e@example.com", at: "2026-12-14T08:00:00Z" },
    },
    review_actions: ["withdraw"],
    caller_review: "reject",
  });
  await page.route("**/v1/decision.review_queue", (r) => {
    const read = posted(r);
    const rows = read.marked_wrong ? (markedWrong ? [marked] : []) : markedWrong ? [] : [waiting];
    return r.fulfill({ json: queuePage(rows) });
  });
  await page.route("**/v1/decision.review", (r) => {
    const call = posted(r);
    reviews.push(call);
    markedWrong = call.action === "reject";
    const answer = {
      ...decisionReviewed(waiting, { action: "withdraw" }),
      status: markedWrong ? "rejected" : "active",
      reopened: !markedWrong,
    };
    return r.fulfill({ json: answer });
  });
  const toast = (text: string) => page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: text });
  const row = () => page.getByRole("listitem").filter({ hasText: "Roll out payments in Rusk at 18%" });
  await page.goto("/admin/review_queue?tab=meetings_chat");
  await row().getByRole("button", { name: "Mark as wrong…" }).click();
  const dialog = page.getByRole("dialog", { name: "Mark as wrong" });
  await dialog.getByRole("button", { name: "Mark as wrong", exact: true }).click();
  await expect(toast("Marked as wrong.")).toBeVisible();
  expect(reviews[0]).toMatchObject({
    memory_id: "m-decision-rollout",
    action: "reject",
    if_match_sha256: waiting.content_sha256,
  });
  await expect(row()).toHaveCount(0);

  await page.getByRole("button", { name: "Marked wrong", exact: true }).click();
  await expect(row().getByText(/Marked wrong by e2e@example\.com/)).toBeVisible();
  await row().getByRole("button", { name: "Reopen" }).click();
  await expect(toast("Decision reopened.")).toBeVisible();
  expect(reviews[1]).toMatchObject({ memory_id: "m-decision-rollout", action: "withdraw" });
  await expect(page.getByText("No decision is marked wrong.")).toBeVisible();
});
