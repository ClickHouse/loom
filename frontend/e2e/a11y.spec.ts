import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installCoordination, questionTask } from "./coordination";
import {
  ARCHIVE_SOURCE,
  boxOf,
  catalogPages,
  CODE_REPO,
  codeReposFixture,
  COMPOSITE_FILE,
  DERIVED_LINKS,
  HEALTH_WARNING,
  installApi,
  installComposites,
  knowledgeSourcesFixture,
  liveSourceRow,
  MIN_TARGET_PX,
  memoryDetail,
  NAMESPACE,
  pickOption,
  queuePage,
  queueRow,
  repoGroupsFixture,
  routeArchiveImports,
  routeDocumentLinks,
  ROUTES,
  settled,
  UNRESOLVED_REPORT,
} from "./fixtures";
import { installSourceSetup, listedRow, withDetails } from "./sourceSetupSteps";

// axe-core on the rendered dashboard (e2e/axe.ts): every route at desktop and phone width,
// and the shell's dialog and menu open. Any violation fails. Contrast is only measurable
// here, not in jsdom.

async function open(page: Page, path: string) {
  await installApi(page, { memoryRows: 8, knowledgeRows: 4, runRows: 6 });
  await page.goto(path);
  await expect(page.locator("main h1").first()).toBeVisible();
  await page.waitForLoadState("networkidle"); // late rows, counts and badges
  await page.waitForTimeout(300); // their entry animation
}

for (const width of [1400, 375]) {
  test.describe(`${width} px`, () => {
    test.use({ viewport: { width, height: 900 } });
    for (const path of ROUTES) {
      test(`${path} has no WCAG A/AA violations`, async ({ page }) => {
        await open(page, path);
        expect(await violations(page)).toEqual([]);
      });
    }
  });
}

for (const width of [1400, 375]) {
  test(`the procedure inspector at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 850 });
    await open(page, "/memories");
    await page.route("**/v1/memory.get", (route) =>
      route.fulfill({
        json: {
          ...route.request().postDataJSON(),
          found: true,
          memory_type: "procedural",
          version: 1,
          tags: [],
          value: {
            name: "Triage a failed job",
            situation: "A scheduled job fails",
            steps: ["Open the runbook in Documents", "Check the error"],
            graph: {
              nodes: [
                { id: "runbook", text: "Open the runbook in Documents", tool: "knowledge.get" },
                { id: "escalate", text: "Escalate to the owner" },
              ],
              edges: [{ src: "runbook", dst: "escalate", condition: "The error is unfamiliar" }],
            },
            run_stats: { total: 5, ok: 3 },
          },
        },
      }),
    );
    await page.locator("[data-memory-open]").first().click();
    const drawer = page.getByRole("dialog");
    await expect(drawer.getByRole("heading", { name: "Triage a failed job" })).toBeVisible();
    await expect(drawer.getByText("Start Open the runbook in Documents", { exact: true })).toBeVisible();
    await expect(drawer.getByText("The error is unfamiliar", { exact: true })).toBeVisible();
    await expect(drawer.getByText("3 of 5 summarized runs succeeded.")).toBeVisible();
    expect(await violations(page)).toEqual([]);
    const stored = drawer.getByText(/"total": 5/);
    await expect(stored).toBeHidden();
    await drawer.getByText("Stored value", { exact: true }).click();
    await expect(stored).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}

// The dimmed turns around a quote and its flagged words are where contrast can fail.
for (const width of [1400, 375]) {
  test(`the review queue's Decisions tab at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    await page.route("**/v1/decision.review_queue", (r) =>
      r.fulfill({ json: queuePage([queueRow("decision-rollout")]) }),
    );
    await page.goto("/admin/review_queue?tab=meetings_chat");
    const item = page.getByRole("listitem").filter({ hasText: "Roll out payments in Rusk at 18%" });
    await expect(item.locator("blockquote mark").filter({ hasText: "18%" })).toBeVisible();
    await expect(item.getByText("Ana Ruiz: Where do we start?")).toBeVisible();
    await page.waitForTimeout(300); // the rows' entry animation
    expect(await violations(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}

async function routeReviewText(page: Page, people: Record<string, string> = {}) {
  const row = queueRow("decision-rollout", { review_actions: ["confirm", "correct"] });
  await page.route("**/v1/memory.get_by_id", (route) => {
    const read = route.request().postDataJSON();
    if (!read.include_review_text) return route.fallback();
    expect(read.memory_id).toBe(row.memory_id);
    return route.fulfill({
      json: {
        ...row,
        ...people,
        memory_type: "decision",
        found: true,
        version_text: "1152921504606846977",
        review_record_version: "1152921504606846991",
        review_text: { outcome: row.outcome, reasoning: "The market is ready", alternatives: [] },
      },
    });
  });
}

// The Decisions tab's dialogs: Edit and confirm… with the people fields and their helper
// text, a proposed revision's Accept dialog with its changes table, and the Decline question.
test("the Decisions tab's edit, accept and decline dialogs", async ({ page }) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await installApi(page);
  const revision = {
    proposed_revision_id: "pr-1",
    base_record_id: "rec-1",
    said_at: "2026-12-11T10:00:00Z",
    source: { title: "Pricing sync", origin: "meeting", link: "" },
    quotes: [],
    changes: [{ field: "outcome", current: "Roll out at 18%", proposed: "Roll out at 20%" }],
  };
  await page.route("**/v1/decision.review_queue", (r) =>
    r.fulfill({
      json: queuePage([
        queueRow("decision-rollout", {
          kind: "proposed_revision",
          kinds: ["proposed_revision"],
          owner: "Ben",
          owner_basis: "asserted",
          review_actions: ["confirm", "correct", "accept", "decline"],
          proposed_revision: revision,
        }),
      ]),
    }),
  );
  await routeReviewText(page, { owner: "Ben", decision_maker: "Ana", due: "2026-12-31" });
  await page.goto("/admin/review_queue?tab=meetings_chat");
  const item = page.getByRole("listitem").filter({ hasText: "Roll out payments in Rusk at 18%" });
  await expect(item.getByText("Proposed revision from Pricing sync, said Dec 11, 2026")).toBeVisible();
  await page.waitForTimeout(300); // the rows' entry animation
  expect(await violations(page)).toEqual([]);

  await item.getByRole("button", { name: "Edit and confirm…" }).click();
  const edit = page.getByRole("dialog", { name: "Edit and confirm" });
  await expect(edit.getByRole("textbox", { name: "Owner", exact: true })).toHaveValue("Ben");
  await expect(edit.getByRole("button", { name: "Clear Owner" })).toBeVisible();
  expect(await violations(page)).toEqual([]);
  await page.keyboard.press("Escape");

  await item.getByRole("button", { name: "Accept…" }).click();
  const accept = page.getByRole("dialog", { name: "Accept the proposed revision" });
  await expect(accept.getByRole("cell", { name: "Roll out at 20%" })).toBeVisible();
  expect(await violations(page)).toEqual([]);
  await page.keyboard.press("Escape");

  await item.getByRole("button", { name: "Decline…" }).click();
  await expect(page.getByRole("dialog", { name: "Decline the proposed revision" })).toBeVisible();
  expect(await violations(page)).toEqual([]);
});

// Edit and confirm… once its dry run answers that the text may draw on restricted documents:
// the notice before the save, with the documents it names.
for (const width of [1400, 375]) {
  test(`the Decisions tab's editor with its drawn-from notice at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    await page.route("**/v1/decision.review_queue", (r) =>
      r.fulfill({ json: queuePage([queueRow("decision-rollout", { review_actions: ["confirm", "correct"] })]) }),
    );
    await routeReviewText(page);
    const sent: Record<string, unknown>[] = [];
    await page.route("**/v1/decision.review", (r) => {
      sent.push(r.request().postDataJSON());
      return r.fulfill({
        status: 422,
        json: {
          detail: {
            code: "VALIDATION_FAILED",
            message: "This text draws on restricted documents.",
            reason: "derived_from_mirror",
            namespaces: [],
            items: ["knowledge:acl-0123456789abcdef01234567/https://docs.example.com/pricing-plan"],
          },
        },
      });
    });
    await page.goto("/admin/review_queue?tab=meetings_chat");
    const item = page.getByRole("listitem").filter({ hasText: "Roll out payments in Rusk at 18%" });
    await item.getByRole("button", { name: "Edit and confirm…" }).click();
    const edit = page.getByRole("dialog", { name: "Edit and confirm" });
    await edit.getByLabel("Outcome").fill("Roll out payments in Rusk at 20%");
    await expect(edit.getByRole("status")).toContainText("Loom can’t save this edit yet");
    await expect(edit.getByText(/^Drawn from: knowledge:acl-/)).toBeVisible();
    expect(sent).toEqual([expect.objectContaining({ action: "correct", dry_run: true })]);
    expect(await violations(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}

// The Decisions tab's Delete dialog for a collection's orphaned decisions, after its count.
test("the Decisions tab's Delete dialog for orphaned decisions", async ({ page }) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await installApi(page);
  await page.route("**/v1/decision.review_queue", (r) => r.fulfill({ json: queuePage([]) }));
  const kinds = [{ kind: "decision_orphaned", total: 1, settle_role: "admin" }];
  await page.route("**/v1/namespace.worklist", (r) =>
    r.fulfill({
      json: r.request().postDataJSON().count_only
        ? { kinds }
        : {
            kinds,
            entries: [
              {
                kind: "decision_orphaned",
                target_kind: "memory",
                target_key: "",
                agent: "-",
                ref: "",
                revision: null,
                state: "open",
                label: "Orphaned decisions",
                waiting_since: "2026-12-01 00:00:00",
                open_count: 3,
              },
            ],
          },
    }),
  );
  await page.route("**/v1/decision.purge_orphaned", (r) =>
    r.fulfill({ json: { count: 3, capped: false, preview_sha256: "a".repeat(64), queued: 0 } }),
  );
  await page.goto("/admin/review_queue?tab=meetings_chat");
  await page.getByRole("button", { name: "Delete…" }).click();
  const dialog = page.getByRole("dialog", { name: "Delete orphaned decisions" });
  await expect(dialog.getByText("Delete 3 decisions that no one can read? This cannot be undone.")).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Delete", exact: true })).toBeVisible();
  expect(await violations(page)).toEqual([]);
});

// Publish to <namespace>… on a row whose label view offers it: the preview the server filled,
// and the Disclosures list of Labelled outputs.
for (const width of [1400, 375]) {
  test(`the Publish dialog at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page, { memoryRows: 8 });
    await page.route("**/v1/memory.get", (route) =>
      route.fulfill({
        json: memoryDetail(route.request().postDataJSON().memory_key, {
          ...route.request().postDataJSON(),
          memory_id: "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192",
          label: {
            namespaces: [],
            person_only: true,
            lapsed: [],
            can_disclose: true,
            disclosure_target: NAMESPACE,
            can_share: true,
          },
        }),
      }),
    );
    await page.route("**/v1/memory.update_by_id", (route) =>
      route.fulfill({
        json: {
          updated: false,
          dry_run: true,
          disclosure_preview: {
            items: ["knowledge:acl-0123456789abcdef01234567/https://docs.example.com/plan#a"],
            item_count: 1,
            target_readers: 12,
            newly_reading: 4,
            readers_over: null,
            preview_sha256: "e".repeat(64),
          },
        },
      }),
    );
    await page.goto("/memories");
    await page.locator("[data-memory-open]").first().click();
    const drawer = page.getByRole("dialog");
    await drawer.getByRole("button", { name: "More actions" }).click();
    await page.getByRole("menuitem", { name: `Publish to ${NAMESPACE}…` }).click();
    const dialog = page.getByRole("dialog", { name: `Publish to ${NAMESPACE}` });
    await expect(
      dialog.getByText(`12 people read ${NAMESPACE}; 4 of them will read it for the first time.`),
    ).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });

  test(`the Disclosures list at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    await page.route("**/v1/governance.labelled_list", (route) => {
      const view = route.request().postDataJSON().view;
      route.fulfill({
        json:
          view === "namespaces"
            ? { view, namespaces: [{ namespace: NAMESPACE, role: "target_admin", pending: null }] }
            : {
                view,
                disclosures: [
                  {
                    memory_id: "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192",
                    from_memory_id: "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708193",
                    op: "memory.update_by_id",
                    person: "ana@example.com",
                    disclosed_at: "2026-03-01T10:00:00Z",
                    item_count: 2,
                    items: null,
                    sources: [{ source: "Team drive", count: 2 }],
                  },
                ],
              },
      });
    });
    await page.goto("/admin/review_queue?tab=labelled");
    await page.getByRole("button", { name: "Disclosures", exact: true }).click();
    await expect(page.getByText("2 items from Team drive")).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });

  // Request publication… on a memory kept for its person: the drawer's request state, and the
  // dialog's target picker with who could publish to the picked target.
  test(`the Request publication dialog at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page, { memoryRows: 8 });
    await page.route("**/v1/memory.get", (route) =>
      route.fulfill({
        json: memoryDetail(route.request().postDataJSON().memory_key, {
          ...route.request().postDataJSON(),
          memory_id: "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192",
          label: { namespaces: [], person_only: true, lapsed: [], can_request_publication: true },
        }),
      }),
    );
    await page.route("**/v1/memory.publish_request", (route) =>
      route.fulfill({
        json: {
          found: true,
          dry_run: true,
          requested: false,
          holders: ["grace@example.com", "alan@example.com"],
          request: {
            request_id: "req-1",
            state: "declined",
            target: NAMESPACE,
            opened_at: "2026-03-01T10:00:00Z",
            closed_at: "2026-03-02T10:00:00Z",
            holders: ["grace@example.com"],
          },
        },
      }),
    );
    await page.goto("/memories");
    await page.locator("[data-memory-open]").first().click();
    const drawer = page.getByRole("dialog");
    await expect(drawer.getByText(/^Declined on/)).toBeVisible();
    expect(await violations(page)).toEqual([]);
    await drawer.getByRole("button", { name: "Request publication…" }).click();
    const dialog = page.getByRole("dialog", { name: "Request publication" });
    await expect(dialog.getByText("Who can publish it: grace@example.com and alan@example.com.")).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });

  test(`the Requests list at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    await page.route("**/v1/governance.labelled_list", (route) => {
      const view = route.request().postDataJSON().view;
      route.fulfill({
        json:
          view === "namespaces"
            ? { view, namespaces: [{ namespace: NAMESPACE, role: "target_admin", pending: null }] }
            : {
                view,
                requests: [
                  {
                    request_id: "req-1",
                    memory_id: "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192",
                    title: "launch_plan",
                    target: NAMESPACE,
                    requester: "ana@example.com",
                    opened_at: "2026-03-01T10:00:00Z",
                    items: ["knowledge:acl-0123456789abcdef01234567/https://docs.example.com/plan#a"],
                    keeps: [],
                  },
                ],
              },
      });
    });
    await page.goto("/admin/review_queue?tab=labelled");
    await page.getByRole("button", { name: "Requests", exact: true }).click();
    await expect(page.getByText("asked by ana@example.com")).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });

  // The drawer's edit of a row whose dry run keeps it in the person's own scope: the notice
  // before the save, naming the items, with its saves.
  test(`the memory editor with its kept notice at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page, { memoryRows: 8 });
    await page.route("**/v1/memory.set", (route) => {
      const sent = route.request().postDataJSON();
      route.fulfill({
        json: sent.disclosure
          ? {
              dry_run: true,
              disclosure_preview: {
                items: ["Q3 plan"],
                item_count: 1,
                target_readers: 12,
                newly_reading: 4,
                readers_over: null,
                preview_sha256: "e".repeat(64),
              },
            }
          : {
              dry_run: true,
              withheld: {
                reason: "derived_from_mirror",
                message: `Some readers of ${NAMESPACE} may not read what this draws on, so it is kept in your own scope.`,
                kept_in: { namespace: `${NAMESPACE}~derived`, user_id: "user:maya@example.com#kept" },
                ways_forward: [],
                items: ["Q3 plan", "Pricing notes"],
                items_total: 2,
              },
            },
      });
    });
    await page.goto("/memories");
    await page.locator("[data-memory-open]").first().click();
    const drawer = page.getByRole("dialog");
    await drawer.getByRole("button", { name: "Edit" }).click();
    await expect(drawer.getByRole("button", { name: `Publish to ${NAMESPACE}…` })).toBeVisible();
    await expect(drawer.getByText(/it draws on Q3 plan and Pricing notes/)).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });

  // Share with the readers its items admit, on a row kept for its person: the count its dry
  // run states before the confirm.
  test(`the Share dialog at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page, { memoryRows: 8 });
    await page.route("**/v1/memory.get", (route) =>
      route.fulfill({
        json: memoryDetail(route.request().postDataJSON().memory_key, {
          ...route.request().postDataJSON(),
          memory_id: "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192",
          label: { namespaces: [], person_only: true, lapsed: [], can_share: true },
        }),
      }),
    );
    await page.route("**/v1/memory.update_by_id", (route) =>
      route.fulfill({ json: { updated: false, dry_run: true, withheld_from_readers: 3 } }),
    );
    await page.goto("/memories");
    await page.locator("[data-memory-open]").first().click();
    const drawer = page.getByRole("dialog");
    await drawer.getByRole("button", { name: "Share with readers its items admit" }).click();
    const dialog = page.getByRole("dialog", { name: "Share with readers its items admit" });
    await expect(dialog.getByText(`3 readers of ${NAMESPACE} will not see it; the others will.`)).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });

  // Keeps contexts apart in a bot's detail, a platform admin's: the confirm says what the flag
  // costs and that saving ends the bot's tokens.
  test(`the bot's Keeps contexts apart confirm at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page, { platformAdmin: true });
    await page.route("**/v1/admin/bots.list", (route) =>
      route.fulfill({
        json: {
          bots: [
            {
              name: "triage-bot",
              org: "acme",
              active: true,
              namespace_roles: [`${NAMESPACE}=writer`],
              key: false,
              issuer: "https://ci.example.com",
              flags: {
                read_only: false,
                grants_only: false,
                grants_only_max_role: "viewer",
                acting_for: "attribution",
                require_audience: false,
                unknown: [],
                delegation: "",
              },
              label: "",
              audience_groups: [],
              reads_as: [],
              reads_as_complete: true,
              quota: { rate_per_s: null, burst: null, daily_requests: 0, daily_cost_usd: 0, own: false },
              use: { requests: 0, cost_usd: 0 },
            },
          ],
          bot_flags: "enforced",
          use_window_s: 86_400,
          use_unread: false,
        },
      }),
    );
    await page.goto("/admin/users?tab=bots");
    await page.getByRole("button", { name: "Details for triage-bot" }).click();
    await page.getByRole("switch", { name: "Keeps contexts apart" }).click();
    const dialog = page.getByRole("dialog", { name: "Keep contexts apart for triage-bot?" });
    await expect(dialog.getByText("Saving ends this bot's current tokens", { exact: false })).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}

// A pair of duplicate memories with its texts open: the key is the row's disclosure, and the
// row keeps Keep both and its menu in the window. At 375 px the screen is a touch screen, so
// the key's touch target is measured.
for (const width of [1400, 375]) {
  test.describe(`${width} px`, () => {
    test.use({ viewport: { width, height: 900 }, hasTouch: width === 375, isMobile: width === 375 });
    test(`the review queue's Duplicates tab with a pair's texts open at ${width} px`, async ({ page }) => {
      await installApi(page);
      await page.route("**/v1/memory.dedup_list", (r) =>
        r.fulfill({
          json: {
            clusters: [
              {
                canonical_id: "mem-canonical",
                bulk_revision: "before",
                canonical_key: "profile/home_city",
                canonical_agent: "claude-code",
                dup_count: 1,
                duplicates: [{ memory_id: "mem-duplicate", memory_key: "profile/user_city", agent: "cursor" }],
              },
            ],
          },
        }),
      );
      await page.route("**/v1/knowledge.dedup_list", (r) => r.fulfill({ json: { doc_clusters: [] } }));
      await page.route("**/v1/memory.get_by_id", (r) => {
        const { memory_id } = r.request().postDataJSON() as { memory_id: string };
        const canonical = memory_id === "mem-canonical";
        return r.fulfill({
          json: {
            found: true,
            memory_id,
            namespace: NAMESPACE,
            memory_key: canonical ? "profile/home_city" : "profile/user_city",
            agent: canonical ? "claude-code" : "cursor",
            value: canonical ? "Lives in Berlin" : "The user lives in Berlin, Germany, near the Spree",
            version: 1,
            pinned: false,
            created_at: null,
          },
        });
      });
      await page.goto("/admin/review_queue?tab=duplicates");
      const key = page.getByRole("button", { name: "profile/user_city", exact: true });
      if (width === 375) expect((await boxOf(key)).height).toBeGreaterThanOrEqual(MIN_TARGET_PX);
      await key.click();
      await expect(key).toHaveAttribute("aria-expanded", "true");
      await expect(page.getByText("Lives in Berlin", { exact: true })).toBeVisible();
      await expect(page.getByText("The user lives in Berlin, Germany, near the Spree")).toBeVisible();
      for (const name of ["Keep both: profile/user_city", "Actions for profile/user_city"])
        await expect(page.getByRole("button", { name, exact: true })).toBeInViewport({ ratio: 1 });
      await page.waitForTimeout(300); // the rows' entry animation
      expect(await violations(page)).toEqual([]);
      expect(
        await page.evaluate(() => {
          const main = document.getElementById("main");
          return Math.max(
            document.documentElement.scrollWidth - window.innerWidth,
            main ? main.scrollWidth - main.clientWidth : 0,
          );
        }),
      ).toBeLessThanOrEqual(0);
      await page.getByRole("button", { name: "Review all duplicate memories" }).click();
      const dialog = page.getByRole("dialog", { name: "Review duplicate memories" });
      await expect(dialog.getByText("Keep profile/home_city")).toBeVisible();
      await expect(dialog.getByRole("button", { name: "Delete 1 copy" })).toBeVisible();
      // Measure the dialog's text contrast once it has faded in.
      await dialog.evaluate(async (el) => {
        await Promise.all(el.getAnimations().map((animation) => animation.finished));
      });
      expect(await violations(page)).toEqual([]);
      await dialog.getByRole("button", { name: "Cancel" }).click();
    });
  });
}

// A sample of an extractor's links to label: the matched text marked in its context, the
// item, the relation and both ends, and the card's Correct, Incorrect and Skip wrap inside
// the window rather than past its edge.
for (const width of [1400, 375]) {
  test.describe(`${width} px`, () => {
    test.use({ viewport: { width, height: 900 }, hasTouch: width === 375, isMobile: width === 375 });
    test(`the review queue's Link audits tab with a sample to label at ${width} px`, async ({ page }) => {
      const owner = { address: "https://tracker.example.com/acme/41", title: "Deploy fails on boot", state: "live" };
      await installApi(page, {
        knowledgeSources: [
          {
            ...knowledgeSourcesFixture()[0],
            extractors: [
              {
                id: "error_codes",
                version: 2,
                origin: "deployment",
                matched: 4,
                linked: 4,
                dropped: {},
                serving: "lead",
                labels: 12,
                lower_bound: 0.7575,
                labels_to_promote: 61,
              },
            ],
          },
        ],
      });
      await page.route("**/v1/knowledge.links.audit", (r) =>
        r.fulfill({
          json: {
            source: "design-docs",
            extractor: "error_codes",
            version: 2,
            origin: "deployment",
            serving: "lead",
            verdict: "undecided",
            labels: 12,
            correct: 12,
            incorrect: 0,
            unlabelled: 1,
            lower_bound: 0.7575,
            upper_bound: 1,
            floor: 0.95,
            min_labels: 50,
            labels_to_promote: 61,
            samples: [
              {
                sample_id: "00000000000000a1",
                owner,
                owner_revision: 3,
                relation: "mentions",
                from: owner,
                to: { address: "entity:error_code/E1042", title: null, state: "unresolved" },
                span: {
                  start: 45,
                  end: 56,
                  text: "error E1042",
                  before: "Deploy fails on boot\n\nThe service exits with ",
                  after: " once the config loads.",
                },
                stale: false,
                label: "unlabelled",
              },
            ],
          },
        }),
      );
      await page.goto("/admin/review_queue?tab=link_audits");
      const card = page.getByRole("region", { name: "Sample from Deploy fails on boot" });
      await expect(card.locator("mark").filter({ hasText: "error E1042" })).toBeVisible();
      await expect(page.getByText("61 more correct labels to promote", { exact: false })).toBeVisible();
      const buttons = ["Correct", "Incorrect", "Skip"].map((name) => card.getByRole("button", { name, exact: true }));
      // Let the counts settle before bringing the three actions above the bottom navigation.
      await page.waitForLoadState("networkidle");
      await buttons[2].evaluate((el) => el.scrollIntoView({ block: "center" }));
      for (const button of buttons) await expect(button).toBeInViewport({ ratio: 1 });
      expect(await violations(page)).toEqual([]);
      expect(
        await page.evaluate(() => {
          const main = document.getElementById("main");
          return Math.max(
            document.documentElement.scrollWidth - window.innerWidth,
            main ? main.scrollWidth - main.clientWidth : 0,
          );
        }),
      ).toBeLessThanOrEqual(0);
    });
  });
}

test.describe("a health warning on a 375 px touch screen", () => {
  test.use({ viewport: { width: 375, height: 812 }, hasTouch: true, isMobile: true });

  test("the banner's headline opens its problems, is a whole target, and holds its dismiss", async ({ page }) => {
    await installApi(page, { memoryRows: 8, platformAdmin: true });
    await page.route("**/v1/health", (r) => r.fulfill({ json: HEALTH_WARNING }));
    await page.goto("/memories");
    const banner = page.getByTestId("problems-banner");
    const headline = banner.locator("summary");
    await expect(headline).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect((await boxOf(headline)).height).toBeGreaterThanOrEqual(MIN_TARGET_PX);
    const box = await boxOf(banner.getByTestId("click-alert"));
    const dismiss = await boxOf(banner.getByRole("button", { name: "Dismiss for this session" }));
    expect(dismiss.y + dismiss.height).toBeLessThanOrEqual(box.y + box.height);
    // Its chevron turns while its own <details> is open, with no class on the <details>.
    const turn = () => headline.locator(".details-chevron").evaluate((el) => getComputedStyle(el).rotate);
    expect(await turn()).toBe("none");
    await headline.tap();
    await expect(banner.getByText("1 code-index tier is failing.")).toBeVisible();
    await expect.poll(turn).toBe("90deg");
    expect(await violations(page)).toEqual([]);
  });
});

// The answer dialog with the notice that the answer would be kept in the person's own
// scope, which its dry run at open answers.
const KEPT_ANSWER = {
  reason: "derived_from_mirror",
  message: "Some readers of factory may not read what this answer draws on, so it is kept in your own scope.",
  kept_in: { namespace: "factory", user_id: "maya@example.com" },
  ways_forward: [],
  items: null,
};
for (const [width, height] of [
  [1400, 900],
  [375, 812],
]) {
  test(`the answer dialog with its kept notice at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    const member = (namespace: string) => ({
      namespace,
      role: "admin",
      status: "active",
      visibility: "private",
      kind: "memory",
      description: "",
      joined_at: "2026-01-01T00:00:00Z",
      is_new: false,
    });
    await installApi(page, { mine: [member(NAMESPACE), member("factory")] });
    const question = questionTask("q-kept", "questions-factory", "2026-09-20T00:00:00");
    const calls = await installCoordination(page, {
      questions: [{ namespace: "factory", task: question }],
      answerWithheld: KEPT_ANSWER,
    });
    await page.goto("/tasks?namespace=factory&inbox=questions-factory&task=q-kept");
    await page.locator(".tq-panel").getByRole("button", { name: "Answer" }).click();
    const dialog = page.getByRole("dialog", { name: "Answer a question" });
    await expect(dialog.getByText("Kept in your own scope.")).toBeVisible();
    expect(calls["question.answer:dry_run"]).toHaveLength(1);
    expect(await violations(page)).toEqual([]);
  });
}

test("the New menu has no WCAG A/AA violations", async ({ page }) => {
  await open(page, "/memories");
  await page.getByRole("button", { name: "New" }).click();
  await expect(page.getByRole("menu")).toBeVisible();
  expect(await violations(page)).toEqual([]);
});

// The shell's overlays, open: axe sees what a user sees once a dialog, popover or menu is up.
test.describe("open overlays", () => {
  test("the header search popover", async ({ page }) => {
    await open(page, "/memories");
    await page.getByRole("combobox", { name: "Search Loom" }).fill("alerts");
    await expect(page.getByRole("listbox")).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  test("the header search panel stays open on Tab focus and leaves no focus guard behind", async ({ page }) => {
    await open(page, "/memories");
    const search = page.getByRole("combobox", { name: "Search Loom" });
    const guards = page.locator("[data-radix-focus-guard]");
    await page.getByRole("button", { name: /^Namespace: / }).focus();
    await page.keyboard.press("Tab");
    await expect(search).toBeFocused();
    // The empty box's recent memories are options of the listbox; ↓ highlights the first.
    const listbox = page.getByRole("listbox", { name: "Search results" });
    await expect(listbox).toBeVisible();
    await page.waitForTimeout(300);
    await expect(listbox).toBeVisible();
    expect(await violations(page)).toEqual([]);
    await page.keyboard.press("ArrowDown");
    await expect(search).toHaveAttribute(
      "aria-activedescendant",
      (await listbox.getByRole("option").first().getAttribute("id")) ?? "",
    );
    // Focus stays in the field, so the active option draws the focus ring itself.
    const ring = await listbox
      .getByRole("option")
      .first()
      .evaluate((el) => {
        const probe = document.createElement("span");
        probe.style.color = "var(--color-focus)";
        document.body.append(probe);
        const focus = getComputedStyle(probe).color;
        probe.remove();
        return { shadow: getComputedStyle(el).boxShadow, focus };
      });
    expect(ring.shadow).toContain(ring.focus);

    await page.keyboard.press("Tab");
    await expect(listbox).toBeHidden();
    await expect(guards).toHaveCount(0);

    await search.click();
    await expect(listbox).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(listbox).toBeHidden();
    await expect(guards).toHaveCount(0);
    await expect(search).toBeFocused();
  });

  test("the namespace picker", async ({ page }) => {
    await open(page, "/memories");
    await page.getByRole("button", { name: /^Namespace: / }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  test("the members dialog the picker's Invite opens on its add field", async ({ page }) => {
    await open(page, "/memories");
    await page.getByRole("button", { name: /^Namespace: / }).click();
    await page.getByRole("button", { name: "Invite people to this namespace" }).click();
    await expect(page.getByRole("dialog", { name: /^Members of / })).toBeVisible();
    await expect(page.getByRole("textbox", { name: /member to add/ })).toBeFocused();
    expect(await violations(page)).toEqual([]);
  });

  test("the memory inspector", async ({ page }) => {
    await open(page, "/memories");
    await page.locator("[data-memory-key] button").first().click();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.waitForLoadState("networkidle");
    expect(await violations(page)).toEqual([]);
  });

  test("the arrows move focus over the memory cards, one ring on the card, and the inspector returns it", async ({
    page,
  }) => {
    await open(page, "/memories");
    const opens = page.locator("[data-memory-open]");
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowDown");
    await expect(opens.nth(1)).toBeFocused();
    // The card draws the ring; its stretched button draws none of its own.
    const rings = await opens.nth(1).evaluate((el) => ({
      button: getComputedStyle(el).outlineStyle,
      card: getComputedStyle(el.closest("[data-card]") as Element).outlineStyle,
    }));
    expect(rings).toEqual({ button: "none", card: "solid" });
    await page.keyboard.press("Enter");
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("dialog")).toBeHidden();
    await expect(opens.nth(1)).toBeFocused();
    // Space selects the focused card instead of opening it.
    await page.keyboard.press(" ");
    await expect(page.locator("[data-card]").nth(1).getByRole("checkbox")).toBeChecked();
    await expect(page.getByRole("dialog")).toBeHidden();
  });

  test("the Add memory dialog, and focus back on New after Escape", async ({ page }) => {
    await open(page, "/memories");
    const trigger = page.getByRole("button", { name: "New" });
    await trigger.click();
    await page.getByRole("menuitem", { name: /Memory/ }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    expect(await violations(page)).toEqual([]);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("dialog")).toBeHidden();
    await expect(trigger).toBeFocused();
  });

  test("the two header bells", async ({ page }) => {
    await open(page, "/memories");
    // The task bell is named for what waits: "1 task in triage", or "Tasks waiting for a person".
    const taskBell =
      /^(Tasks waiting for a person|\d+ (questions? for you|tasks? in triage|tasks? blocked on a person))/;
    for (const name of [/^Pending approvals/, taskBell]) {
      await page.getByRole("button", { name }).click();
      await expect(page.getByRole("dialog")).toBeVisible();
      expect(await violations(page)).toEqual([]);
      await page.keyboard.press("Escape");
      await expect(page.getByRole("dialog")).toBeHidden();
    }
  });

  test("the profile's read-by popover", async ({ page }) => {
    await installApi(page);
    await page.route("**/v1/profile.activity", (route) =>
      route.fulfill({
        json: {
          entries: [
            {
              agent: "claude-code",
              last_activated_at: new Date(Date.now() - 3_600_000).toISOString(),
              event_count: 4,
              operations: ["profile.get"],
            },
          ],
        },
      }),
    );
    await page.goto("/profile");
    await expect(page.locator("main h1").first()).toBeVisible();
    await page.getByRole("button", { name: /^(Read|Checked) by/ }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  test("the token dialog returns focus to Create token", async ({ page }) => {
    await open(page, "/settings");
    // A slow mint: Click UI disables the loading button, which drops its focus first.
    await page.route("**/v1/me/service_accounts.create", async (route) => {
      await new Promise((r) => setTimeout(r, 300));
      await route.fulfill({
        json: {
          token: "eyJhbGciOiJFUzI1NiJ9.e30.sig",
          name: "token-2026-01-01-abcdef",
          sa_subject: "sa:token-2026-01-01-abcdef-123456",
          org: "dev",
          namespaces: ["dev", "*"],
          ns_roles: {},
          roles: ["writer"],
          reads_everything: true,
          saves_to: "dev",
          created_at: "2026-01-01T00:00:00",
          expires_at: null,
          restricted_namespaces: [],
          mcp_url: "http://127.0.0.1/mcp",
        },
      });
    });
    // A signed-in person picks the credential type before Create token is enabled.
    await page.getByRole("radio", { name: "Standard token" }).click();
    const create = page.getByRole("button", { name: "Create token" });
    await create.focus();
    await page.keyboard.press("Enter");
    await expect(page.getByRole("dialog", { name: "Token created" })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("dialog")).toBeHidden();
    await expect(create).toBeFocused();
  });

  test("a button that loads in place keeps focus through its loading state", async ({ page }) => {
    // The usage audit is the assistant's audit card (an old Insights link opens it).
    await open(page, "/memories?section=insights");
    const run = page.locator("[data-card='namespace.audit']").getByRole("button", { name: "Read again" });
    await expect(page.getByTestId("audit-summary")).toBeVisible();
    await page.route("**/v1/namespace.audit", async (route) => {
      await new Promise((r) => setTimeout(r, 300));
      await route.fulfill({ status: 503, json: { detail: "audit unavailable", code: "UNAVAILABLE" } });
    });
    await run.focus();
    await page.keyboard.press("Enter");
    await expect(run).toBeEnabled();
    await expect(run).toBeFocused();
  });

  test("the thread dialog's last Load more leaves Tab moving inside the dialog", async ({ page }) => {
    const now = new Date().toISOString();
    const turn = (i: number) => ({ msg_id: `m${i}`, agent: "cursor", role: "user", content: `turn ${i}`, ts: now });
    await installApi(page);
    await page.route("**/v1/conversation.threads", (route) =>
      route.fulfill({
        json: {
          threads: [
            {
              thread_id: "t-long",
              agent: "cursor",
              msg_count: 3,
              first_seen: now,
              last_seen: now,
              last_role: "user",
              last_content_excerpt: "x",
              title: "Long thread",
            },
          ],
        },
      }),
    );
    await page.route("**/v1/conversation.get", (route) =>
      route.fulfill({
        json: {
          found: true,
          thread_id: "t-long",
          title: "Long thread",
          agent: "cursor",
          msg_count: 3,
          created_at: null,
          updated_at: null,
          messages: [turn(0), turn(1)],
          next_cursor: "c-1",
        },
      }),
    );
    await page.route("**/v1/conversation.list", (route) =>
      route.fulfill({ json: { rows: [turn(2)], next_cursor: null } }),
    );
    await page.goto("/conversations");
    await page.getByText("Long thread").first().click();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("button", { name: /Load more/ }).focus();
    await page.keyboard.press("Enter");
    const transcript = dialog.getByRole("region", { name: "Transcript" });
    await expect(transcript).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(transcript).not.toBeFocused();
    expect(await dialog.evaluate((d) => d.contains(document.activeElement))).toBe(true);
  });

  test("a loading button inside a dialog keeps focus inside the dialog", async ({ page }) => {
    const now = new Date().toISOString();
    const turn = (i: number) => ({ msg_id: `m${i}`, agent: "cursor", role: "user", content: `turn ${i}`, ts: now });
    await installApi(page);
    await page.route("**/v1/conversation.threads", (route) =>
      route.fulfill({
        json: {
          threads: [
            {
              thread_id: "t-long",
              agent: "cursor",
              msg_count: 3,
              first_seen: now,
              last_seen: now,
              last_role: "user",
              last_content_excerpt: "x",
              title: "Long thread",
            },
          ],
        },
      }),
    );
    await page.route("**/v1/conversation.get", (route) =>
      route.fulfill({
        json: {
          found: true,
          thread_id: "t-long",
          title: "Long thread",
          agent: "cursor",
          msg_count: 3,
          created_at: null,
          updated_at: null,
          messages: [turn(0), turn(1)],
          next_cursor: "c-1",
        },
      }),
    );
    await page.route("**/v1/conversation.list", async (route) => {
      await new Promise((r) => setTimeout(r, 3000));
      await route.fulfill({ json: { rows: [turn(2)], next_cursor: null } });
    });
    await page.goto("/conversations");
    await page.getByText("Long thread").first().click();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("button", { name: /Load more/ }).focus();
    await page.keyboard.press("Enter");
    // Click UI disables a loading button, which drops its focus; Tab must not leave the dialog.
    for (let i = 0; i < 5; i++) {
      await page.keyboard.press("Tab");
      expect(await dialog.evaluate((d) => d.contains(document.activeElement))).toBe(true);
    }
  });

  test("a long dialog scrolls the control Tab wraps to into view", async ({ page }) => {
    const now = new Date().toISOString();
    const turn = (i: number) => ({ msg_id: `m${i}`, agent: "cursor", role: "user", content: `turn ${i}`, ts: now });
    await installApi(page);
    await page.route("**/v1/conversation.threads", (route) =>
      route.fulfill({
        json: {
          threads: [
            {
              thread_id: "t-long",
              agent: "cursor",
              msg_count: 200,
              first_seen: now,
              last_seen: now,
              last_role: "user",
              last_content_excerpt: "x",
              title: "Long thread",
            },
          ],
        },
      }),
    );
    await page.route("**/v1/conversation.get", (route) =>
      route.fulfill({
        json: {
          found: true,
          thread_id: "t-long",
          title: "Long thread",
          agent: "cursor",
          msg_count: 200,
          created_at: null,
          updated_at: null,
          messages: Array.from({ length: 200 }, (_, i) => turn(i)),
        },
      }),
    );
    await page.goto("/conversations");
    await page.getByText("Long thread").first().click();
    const dialog = page.getByRole("dialog");
    // The transcript is the dialog's last stop; Tab wraps from it to Close at the top.
    await dialog.getByRole("region", { name: "Transcript" }).focus();
    await page.keyboard.press("Tab");
    const close = dialog.getByRole("button", { name: "Close" });
    await expect(close).toBeFocused();
    await expect(close).toBeInViewport();
  });

  test("Conversations with recent threads", async ({ page }) => {
    const now = new Date().toISOString();
    await installApi(page);
    await page.route("**/v1/conversation.threads", (route) =>
      route.fulfill({
        json: {
          threads: [
            {
              thread_id: "t-1",
              agent: "cursor",
              msg_count: 2,
              first_seen: now,
              last_seen: now,
              last_role: "user",
              last_content_excerpt: "x",
              title: "Deploy plan",
            },
          ],
        },
      }),
    );
    await page.goto("/conversations");
    await expect(page.getByText("Deploy plan").first()).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  test("an open Select list", async ({ page }) => {
    await open(page, "/settings");
    await page.getByRole("button", { name: /Saves memories to/ }).click();
    await expect(page.locator("[cui-select-item]").first()).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  // A Zoom recording (`turn`) and a Meet export (`marker`), whose muted precision line is
  // audited for contrast with the rest. The recording's first turn holds a word its vendor
  // scored low: its mark and the muted line that lists it are audited too.
  const unsure = { char_start: 16, char_end: 22, asr_confidence: 0.42, offset_ms: 1500 };
  const unsureLine = "Low confidence: Friday (0.42) at 0:01. Check the recording.";
  const meetings = {
    turn: { link: "https://zoom.us/rec/share/abc", files: 1, file: 1, end: 4000, at: "12:34 into the recording" },
    marker: { link: null, files: 0, file: 0, end: null, at: "12:34 into the meeting" },
  } as const;
  for (const width of [1400, 375]) {
    for (const [precision, m] of Object.entries(meetings)) {
      test(`the Library preview of a meeting with its turn list at ${precision} precision at ${width} px`, async ({
        page,
      }) => {
        await page.setViewportSize({ width, height: 900 });
        await installApi(page, { knowledgeRows: 4 });
        const content = "Ana: we ship on Friday.\n\nBen: latency is fine.";
        const turn = (id: number, speaker: string, start: number, end: number, ms: number) => ({
          turn_id: id,
          speaker,
          offset_start_ms: ms,
          offset_end_ms: m.end === null ? null : ms + m.end,
          recording_file: m.file,
          said_at: precision === "turn" ? "2026-09-18T14:00:00Z" : null,
          permalink: "",
          char_start: start,
          char_end: end,
        });
        await page.route("**/v1/knowledge.get", (route) => {
          const body = route.request().postDataJSON() as Record<string, unknown>;
          return route.fulfill({
            json: {
              found: true,
              source_uri: body.source_uri,
              title: "Runbook 0: lane 0 recovery",
              content,
              revision: 2,
              tags: [],
              discussion: {
                kind: "meeting",
                title: "Weekly",
                topic: "",
                item_time: "2026-09-18T14:00:00Z",
                recording_link: m.link,
                recording_files: m.files,
                time_precision: precision,
                confidence_available: precision === "turn",
                low_confidence_spans: precision === "turn" && body.include_turns ? [unsure] : [],
                participants: [{ name: "Ana Ruiz", email: null }],
                turns: body.include_turns ? [turn(1, "Ana", 0, 23, 1000), turn(2, "Ben", 25, 46, 754000)] : [],
                next_turns_cursor: null,
              },
            },
          });
        });
        await page.goto("/documents");
        await page.getByRole("button", { name: "Preview Runbook 0: lane 0 recovery", exact: true }).click();
        const dialog = page.getByRole("dialog");
        await expect(dialog.getByText(m.at)).toBeVisible();
        if (precision === "turn") {
          await expect(dialog.getByText("Opens at the start.")).toBeVisible();
          await expect(dialog.getByText(unsureLine)).toBeVisible();
          await expect(dialog.locator("mark")).toHaveCount(1);
        } else
          await expect(
            dialog.getByText("Times are the transcript's time markers; turns have no end time."),
          ).toBeVisible();
        expect(await violations(page)).toEqual([]);
      });
    }

    test(`a Library passage row of a transcript with a low-confidence word at ${width} px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await installApi(page, { knowledgeRows: 4 });
      const content = "Ana: we ship on Friday.";
      const hit = {
        source_uri: "uploads/weekly.vtt",
        chunk_idx: 0,
        content,
        title: "Weekly",
        section: "",
        score: 0.8,
        revision: 2,
        discussion: {
          kind: "meeting",
          title: "Weekly",
          topic: "",
          item_time: "2026-09-18T14:00:00Z",
          recording_link: null,
          recording_files: 1,
          time_precision: "turn",
          confidence_available: true,
          low_confidence_spans: [unsure],
          offset_text: "0:01 into the recording",
          turns: [
            {
              turn_id: 1,
              speaker: "Ana",
              offset_start_ms: 1000,
              offset_end_ms: 5000,
              recording_file: 1,
              said_at: "2026-09-18T14:00:01Z",
              permalink: "",
              char_start: 0,
              char_end: 23,
              asr_confidence: 0.81,
            },
          ],
          turn_count: 1,
          speakers: ["Ana"],
          turns_truncated: false,
        },
      };
      await page.route("**/v1/knowledge.search", (route) => route.fulfill({ json: { results: [hit] } }));
      await page.goto("/documents");
      await expect(page.locator("main [data-doc-row]").first()).toBeVisible();
      await page.getByRole("button", { name: "Find a passage" }).click();
      const panel = page.getByRole("region", { name: "Find a passage" });
      const field = panel.getByRole("textbox", { name: "Passage to find" });
      await field.fill("ship date");
      await field.press("Enter");
      await expect(panel.getByText(unsureLine)).toBeVisible();
      await expect(panel.locator("mark")).toHaveCount(1);
      expect(await violations(page)).toEqual([]);
    });
  }

  for (const width of [1400, 375]) {
    test(`the document view's Links section at two steps with leads at ${width} px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await installApi(page, { knowledgeRows: 4 });
      const { links: sent } = await routeDocumentLinks(page);
      await page.goto("/documents");
      await page.getByRole("button", { name: "Preview Runbook 0: lane 0 recovery", exact: true }).click();
      const dialog = page.getByRole("dialog");
      await dialog.getByRole("button", { name: /^Links/ }).click();
      await expect(dialog.getByRole("region", { name: "Directly linked" })).toBeVisible();
      await dialog.getByRole("radio", { name: "2 steps" }).click();
      await expect(dialog.getByRole("region", { name: "Two steps away" })).toBeVisible();
      await dialog.getByRole("checkbox", { name: "Show leads" }).click();
      await expect(dialog.getByText("Lead", { exact: true })).toBeVisible();
      expect(sent.at(-1)).toEqual({ depth: 2, authority: "all" });
      expect(await violations(page)).toEqual([]);
    });

    test(`the document view's Links section with derived links at ${width} px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await installApi(page, { knowledgeRows: 4 });
      const { links: sent } = await routeDocumentLinks(page, { derivedLinks: DERIVED_LINKS });
      await page.goto("/documents");
      await page.getByRole("button", { name: "Preview Runbook 0: lane 0 recovery", exact: true }).click();
      const dialog = page.getByRole("dialog");
      await dialog.getByRole("button", { name: /^Links/ }).click();
      await expect(dialog.getByRole("region", { name: "Directly linked" })).toBeVisible();
      await dialog.getByRole("checkbox", { name: "Include derived" }).click();
      await expect(dialog.getByRole("region", { name: "Derived", exact: true }).getByRole("listitem")).toHaveCount(2);
      expect(sent.at(-1)).toEqual({ derived: true });
      expect(await violations(page)).toEqual([]);
    });
  }

  for (const width of [1400, 375]) {
    test(`the document view's Links section with an agent finding and its Confirm at ${width} px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await installApi(page, { knowledgeRows: 4 });
      await routeDocumentLinks(page, { linksConfirm: "ok" });
      await page.goto("/documents");
      await page.getByRole("button", { name: "Preview Runbook 0: lane 0 recovery", exact: true }).click();
      const dialog = page.getByRole("dialog");
      await dialog.getByRole("button", { name: /^Links/ }).click();
      await dialog.getByRole("checkbox", { name: "Show leads" }).click();
      const row = dialog.getByRole("listitem").filter({ hasText: "Agent finding" });
      await expect(row).toBeVisible();
      expect(await violations(page)).toEqual([]);
      await row.getByRole("button", { name: "Confirm", exact: true }).click();
      await expect(page.getByRole("dialog", { name: "Confirm this finding?" })).toBeVisible();
      expect(await violations(page)).toEqual([]);
    });
  }

  test("the Library's collections, a collection's menu, Share and the New collection dialog", async ({ page }) => {
    // Under 1280 px, where the select lists the places (the tree's own scan is in
    // library-tree.spec.ts).
    await page.setViewportSize({ width: 1100, height: 900 });
    await open(page, "/documents");
    await page.getByRole("button", { name: "Show the documents of" }).click();
    await expect(page.locator("[cui-select-item]").first()).toBeVisible();
    expect(await violations(page)).toEqual([]);
    await page.getByText("col-handbook · Team handbook").last().click();
    await expect(page).toHaveURL(/collection=col-handbook/);
    await expect(page.getByRole("group", { name: "Who can see it" })).toBeVisible();
    await page.getByRole("main").getByRole("button", { name: "Share", exact: true }).click();
    await expect(page.getByRole("dialog", { name: /^Members of / })).toBeVisible();
    expect(await violations(page)).toEqual([]);
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "Actions for col-handbook" }).click();
    await expect(page.getByRole("menuitem", { name: "Move…" })).toBeVisible();
    expect(await violations(page)).toEqual([]);
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "New collection" }).click();
    await expect(page.getByRole("dialog", { name: "New collection" })).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  test("the Repositories page's groups, a group's menu and the New group dialog", async ({ page }) => {
    // The caller maintains the trunk and 25.8, so it may group them.
    const repos = codeReposFixture().map((r) =>
      r.branch === "25.7" ? r : { ...r, my_status: "member" as const, my_role: "admin" as const },
    );
    await installApi(page, { codeRepos: repos, repoGroups: repoGroupsFixture() });
    await page.goto("/repositories");
    const groups = page.getByRole("region", { name: "Repository groups" });
    await expect(groups.getByRole("button", { name: "Request access: ClickHouse/ClickHouse @ 25.7" })).toBeVisible();
    await expect(groups.getByText("and 1 repository you cannot see")).toBeVisible();
    expect(await violations(page)).toEqual([]);
    await groups.getByRole("button", { name: "Actions for clickhouse-releases" }).click();
    await expect(page.getByRole("menuitem", { name: /Edit/ })).toHaveAttribute("aria-disabled", "true");
    expect(await violations(page)).toEqual([]);
    await page.keyboard.press("Escape");
    await groups.getByRole("button", { name: "New group" }).click();
    await expect(page.getByRole("dialog", { name: "New repository group" })).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  test("a repository's Settings tab", async ({ page }) => {
    const repos = codeReposFixture().map((r) =>
      r.branch === "25.7" ? r : { ...r, my_status: "member" as const, my_role: "viewer" as const },
    );
    await installApi(page, { codeRepos: repos });
    await page.goto("/repositories?repo=code-clickhouse&tab=settings");
    await expect(page.getByRole("tab", { name: "Settings" })).toHaveAttribute("aria-selected", "true");
    await expect(page.getByRole("table", { name: "This branch settings" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Change Depends on" })).toHaveCount(0);
    expect(await violations(page)).toEqual([]);
  });

  test("a repository's Agent use tab", async ({ page }) => {
    const repos = codeReposFixture().map((r) =>
      r.branch === "25.7" ? r : { ...r, my_status: "member" as const, my_role: "viewer" as const },
    );
    await installApi(page, { codeRepos: repos });
    await page.goto("/repositories?repo=code-clickhouse&tab=agent-use");
    await expect(page.getByRole("tab", { name: "Agent use" })).toHaveAttribute("aria-selected", "true");
    await expect(page.getByRole("table", { name: "By client" })).toBeVisible();
    await expect(page.getByText("Reads and searches checked", { exact: true }).first()).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  test("the source form with the tier alert and the override reason field open", async ({ page }) => {
    // The caller administers the trunk's docs namespace, so it records an override itself.
    const repos = codeReposFixture().map((r) => ({
      ...r,
      my_status: "member" as const,
      my_role: "admin" as const,
      docs_namespace: "code-clickhouse",
    }));
    await installApi(page, { codeRepos: repos, knowledgeSources: knowledgeSourcesFixture() });
    const refused = { reason: "tier_mismatch", tier: "staging", deployment_tier: "production" };
    await page.route("**/v1/knowledge.source.add", (route) =>
      route.fulfill({ status: 422, json: { detail: { code: "VALIDATION_FAILED", message: "refused", ...refused } } }),
    );
    await page.goto("/repositories");
    const card = page.getByRole("region", { name: CODE_REPO, exact: true });
    await card.getByRole("button", { name: CODE_REPO, exact: true }).click();
    await card.getByRole("group", { name: "Sources" }).getByRole("button", { name: "Add a source" }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("radio", { name: "Shared credential", exact: true }).click();
    await dialog.getByLabel(/^Name/).fill("design-notes");
    await dialog.getByRole("radio", { name: "Enter IDs", exact: true }).click();
    await dialog.getByLabel(/^Folders/).fill("1AbCdEfGhIjKlMnOp");
    await dialog.getByLabel(/^Service account key/).fill('{"type": "service_account", "private_key": "k"}');
    await pickOption(dialog, "Environment tier", "staging");
    await dialog.getByRole("button", { name: "Check", exact: true }).click();
    await expect(
      dialog.getByText(/^This source's tier is staging and this deployment's tier is production\./),
    ).toBeVisible();
    await expect(dialog.getByLabel(/^Override reason/)).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  test("the task sheet at 1000 px", async ({ page }) => {
    await page.setViewportSize({ width: 1000, height: 900 });
    await open(page, "/tasks");
    await page.getByRole("row", { name: "Task 2: a regression the public bot found" }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });

  test.describe("375 px", () => {
    test.use({ viewport: { width: 375, height: 812 } });
    test("the More dialog opens on the dialog itself, not on Close", async ({ page }) => {
      await open(page, "/memories");
      await page.getByRole("button", { name: "More" }).click();
      const dialog = page.getByRole("dialog");
      await expect(dialog).toBeVisible();
      await expect(page.getByRole("button", { name: "Close" })).not.toBeFocused();
      expect(await violations(page)).toEqual([]);
      await page.keyboard.press("Escape");
      await expect(dialog).toBeHidden();
    });
  });
});

// The header search loads late; a keyboard user who tabs through its placeholder before it
// arrives keeps the focus where they put it (WCAG 3.2.1).
for (const gap of [200, 600]) {
  test(`the late header search leaves focus where Tab put it (${gap} ms)`, async ({ page }) => {
    await installApi(page, { memoryRows: 8 });
    await page.route(/HeaderSearch-.*\.js$/, async (route) => {
      await new Promise((r) => setTimeout(r, 1500));
      await route.continue();
    });
    await page.goto("/memories");
    await expect(page.locator("main h1").first()).toBeVisible();
    await page.getByRole("button", { name: /^Namespace:/ }).focus();
    await page.keyboard.press("Tab");
    await page.waitForTimeout(gap);
    await page.keyboard.press("Tab");
    const there = await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 80));
    await page.waitForTimeout(2500);
    expect(await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 80))).toBe(there);
    await expect(page.getByRole("listbox", { name: "Search results" })).toHaveCount(0);
  });
}

// A fast Tab walk through the header search leaves its panel closed and no Radix focus
// guards (invisible, ringless tab stops) behind.
test("a fast Tab walk through header search leaves nothing open behind it", async ({ page }) => {
  await installApi(page);
  for (let walk = 0; walk < 6; walk++) {
    await page.goto("/admin/usage");
    await expect(page.locator("main h1").first()).toBeVisible();
    await page.waitForLoadState("networkidle");
    await page.waitForTimeout(400);
    await page.locator("body").click({ position: { x: 1, y: 1 } });
    await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
    for (let i = 0; i < 30; i++) await page.keyboard.press("Tab");
    expect(await page.evaluate(() => document.querySelectorAll("[data-radix-focus-guard]").length)).toBe(0);
    await expect(page.getByRole("dialog", { name: "Search results" })).toHaveCount(0);
  }
});

/** The focus colour, resolved, and the outline colour of `el` in the same frame. */
function ringColours(el: Element) {
  const probe = document.createElement("span");
  probe.style.color = "var(--color-focus)";
  document.body.append(probe);
  const focus = getComputedStyle(probe).color;
  probe.remove();
  return { outline: getComputedStyle(el).outlineColor, focus };
}

// Click UI's focus ring shows at once; Tailwind's transition-colors would fade it in.
test("the focus ring is the focus colour from the first frame", async ({ page }) => {
  await open(page, "/memories");
  const trigger = page.getByRole("button", { name: /^Namespace: / });
  await page.keyboard.press("Tab");
  await trigger.focus();
  const ring = await trigger.evaluate(ringColours);
  expect(ring.outline).toBe(ring.focus);
});

// The memory card draws the ring of the stretched button inside it; the card's own
// transition-colors must not fade it in either.
test("a memory card's focus ring is the focus colour from the first frame", async ({ page }) => {
  await open(page, "/memories");
  const card = page.locator("[data-card]").first();
  await page.keyboard.press("Tab");
  await card.locator("[data-memory-open]").focus();
  const ring = await card.evaluate(ringColours);
  expect(ring.outline).toBe(ring.focus);
});

test("an errored field shows the focus ring", async ({ page }) => {
  await open(page, "/memories");
  const outline = await page.evaluate(() => {
    const input = document.createElement("input");
    input.setAttribute("aria-invalid", "true");
    document.querySelector("main")?.append(input);
    input.focus();
    const cs = getComputedStyle(input);
    return `${cs.outlineStyle} ${cs.outlineWidth}`;
  });
  expect(outline).toBe("solid 2px");
});

// The profile section dialog is read-only: it opens on itself, with no tooltip up, and one
// Escape closes it.
test("the profile section dialog opens on itself and closes on one Escape", async ({ page }) => {
  await installApi(page, { profileRows: 3 });
  await page.goto("/profile");
  const section = page.getByRole("button", { name: "role", exact: true });
  await section.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog).toBeFocused();
  await expect(page.getByRole("tooltip")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
});

// Click UI's skeleton shimmer is a fixed layer two viewports wide; a dialog's loading
// shapes keep it out of the dialog's scroll area.
test("a dialog loading its content does not scroll past it", async ({ page }) => {
  await installApi(page, { profileRows: 3 });
  await page.goto("/profile");
  const section = page.getByRole("button", { name: "role", exact: true });
  await expect(section).toBeVisible();
  await page.route("**/v1/memory.list", () => {});
  await section.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.locator(".loading-shapes[data-shown]")).toBeVisible();
  const box = await dialog.evaluate((el) => [el.scrollWidth - el.clientWidth, el.scrollHeight - el.clientHeight]);
  expect(box).toEqual([0, 0]);
});

// A date field keeps Click UI's active border while focus is anywhere in it, its calendar
// button included (the browser draws that button's own ring; author styles cannot).
test("a date field keeps its focus border on its calendar button", async ({ page }) => {
  await open(page, "/graph");
  const field = page.locator("#graph-as-of");
  await field.focus();
  const active = await field.evaluate((el) => getComputedStyle(el).borderColor);
  // Through the month, day and year segments to the calendar button.
  for (let i = 0; i < 3; i++) await page.keyboard.press("Tab");
  expect(await field.evaluate((el) => el.matches(":focus"))).toBe(false);
  expect(await field.evaluate((el) => el.matches(":focus-within"))).toBe(true);
  expect(await field.evaluate((el) => getComputedStyle(el).borderColor)).toBe(active);
});

test("reduced motion stops Click UI's dialog animation", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, "/memories");
  await page.getByRole("button", { name: "New" }).click();
  await page.getByRole("menuitem", { name: /Memory/ }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  expect(await dialog.evaluate((el) => getComputedStyle(el).animationName)).toBe("none");
});

// The token form's search order: the ticked namespaces as one ordered list, moved by drag or
// by arrows. Axe-clean at both widths; on a touch phone each name keeps room to be read,
// the role and arrows wrapping under it.
for (const [width, touch] of [
  [1400, false],
  [375, true],
] as const) {
  test.describe(`the token form's search order at ${width} px`, () => {
    test.use({ viewport: { width, height: 900 }, hasTouch: touch });
    test("is axe-clean, keeps names readable, and moves rows by grip or, on touch, by arrows only", async ({
      page,
    }) => {
      const row = (namespace: string, role: string) => ({
        namespace,
        role,
        status: "active",
        visibility: "private",
        kind: "memory",
        description: "",
        joined_at: "2026-01-01T00:00:00Z",
        is_new: false,
      });
      await installApi(page, {
        mine: [row("bench", "admin"), row("team-research-notes", "writer"), row("shared-handbook", "viewer")],
      });
      await page.goto("/settings");
      await page.getByRole("radio", { name: "Only what you choose" }).click();
      await page.getByRole("checkbox", { name: "Read team-research-notes" }).click();
      await page.getByRole("checkbox", { name: "Read shared-handbook" }).click();
      const order = page.getByRole("list", { name: "Search order" });
      await expect(order.getByRole("listitem")).toHaveCount(2);
      expect(await violations(page)).toEqual([]);
      const name = order.getByText("team-research-notes", { exact: true });
      expect((await boxOf(name)).width).toBeGreaterThanOrEqual(140);
      // The arrows stay inside the list, wrapped under the name where the row is narrow.
      const list = await boxOf(order);
      const down = await boxOf(order.getByRole("button", { name: "Move team-research-notes down" }));
      expect(down.x + down.width).toBeLessThanOrEqual(list.x + list.width);
      if (touch) {
        // On a touch screen no grip shows, the hint names the arrows, and an arrow moves a row.
        await expect(order.locator("[draggable]")).toHaveCount(0);
        // The arrows are the way here: each enabled one is a 44 px touch target.
        const up = await boxOf(order.getByRole("button", { name: "Move shared-handbook up" }));
        for (const arrow of [down, up])
          expect(Math.min(arrow.width, arrow.height)).toBeGreaterThanOrEqual(MIN_TARGET_PX);
        await expect(page.getByText(/Use a row's arrows to change the order/)).toBeVisible();
        await order.getByRole("button", { name: "Move team-research-notes down" }).tap();
        await expect(order.getByRole("listitem").nth(0)).toContainText("shared-handbook");
      } else {
        await expect(page.getByText(/Drag a row by its grip, or use its arrows, to change the order/)).toBeVisible();
        // A real drag by the grip: the second row takes the first place.
        const rows = order.getByRole("listitem");
        await rows.nth(1).locator("[draggable]").dragTo(rows.nth(0));
        await expect(rows.nth(0)).toContainText("shared-handbook");
      }
    });
  });
}

// The Library's Sources panel on each tab, a source's details, a namespace's settings on
// each tab and a collection's settings, at desktop and phone width.
for (const width of [1400, 375]) {
  test.describe(`the Sources panel and the settings' tabs at ${width} px`, () => {
    test.use({ viewport: { width, height: 900 } });
    const sources = knowledgeSourcesFixture();

    for (const query of ["sources=open", "sources=open&sources_tab=catalogue", "sources=open&sources_tab=live"]) {
      test(`/library?${query} has no WCAG A/AA violations`, async ({ page }) => {
        // The Catalogue shows a namespace admin's cards: spend, rate and lint.
        const catalog = [catalogPages().admin];
        await installApi(page, { memoryRows: 8, knowledgeRows: 4, knowledgeSources: sources, catalog });
        await page.goto(`/library?${query}`);
        await expect(page.getByRole("tablist", { name: "Document sources" })).toBeVisible();
        await page.waitForLoadState("networkidle");
        expect(await violations(page)).toEqual([]);
      });
    }

    test("the live sources with a source opened, and each of their dialogs", async ({ page }) => {
      const pending = liveSourceRow({ name: "orders", source_id: "src-orders" });
      await installApi(page, { knowledgeRows: 4, liveSources: [liveSourceRow({ serving: "ready" }), pending] });
      await page.goto("/library?sources=open&sources_tab=live");
      const table = page.getByRole("table", { name: "Live sources" });
      // At phone width the list keeps Name and State; the details show the rest.
      const headers = table.getByRole("columnheader");
      if (width < 640) {
        await expect(headers.filter({ visible: true })).toHaveText(["Name", "State"]);
      }
      await table.getByRole("button", { name: "orders", exact: true }).click();
      await expect(page.getByRole("list", { name: "Checklist" })).toBeVisible();
      expect(await violations(page)).toEqual([]);
      for (const [action, title] of [
        ["Edit", "Edit live source"],
        ["Set spec", "Set the spec of orders"],
        ["Remove", "Remove live source"],
      ]) {
        await page.getByRole("button", { name: action, exact: true }).click();
        const dialog = page.getByRole("dialog", { name: title });
        await expect(dialog).toBeVisible();
        if (action === "Remove") await expect(dialog.getByLabel("Type orders to confirm")).toBeVisible();
        expect(await violations(page), title).toEqual([]);
        await page.keyboard.press("Escape");
        await expect(dialog).toBeHidden();
      }
    });

    test("the live source form with the tier alert and the override reason field open", async ({ page }) => {
      const held = liveSourceRow({
        serving: "ready",
        tier: "production",
        tier_check: { state: "mismatch", tier: "production", deployment_tier: "staging" },
      });
      await installApi(page, { knowledgeRows: 4, liveSources: [held] });
      const refused = { reason: "tier_mismatch", tier: "development", deployment_tier: "staging" };
      await page.route("**/v1/live.source.add", (route) =>
        route.fulfill({ status: 422, json: { detail: { code: "VALIDATION_FAILED", message: "refused", ...refused } } }),
      );
      await page.goto("/library?sources=open&sources_tab=live");
      const table = page.getByRole("table", { name: "Live sources" });
      await expect(table.getByText(/^Not serving: tier production does not match/)).toBeVisible();
      await table.getByRole("button", { name: "events", exact: true }).click();
      await page.getByRole("button", { name: "Edit", exact: true }).click();
      const dialog = page.getByRole("dialog", { name: "Edit live source" });
      await expect(dialog.getByLabel(/^Override reason/)).toBeVisible();
      await pickOption(dialog, "Environment tier", "development");
      await dialog.getByRole("button", { name: "Save", exact: true }).click();
      await expect(
        dialog.getByText(/^This source's tier is development and this deployment's tier is staging\./),
      ).toBeVisible();
      expect(await violations(page)).toEqual([]);
    });

    test("a Catalogue card's mode advice with its confirm step open", async ({ page }) => {
      await installApi(page, { knowledgeRows: 4, knowledgeSources: sources, catalog: [catalogPages().admin] });
      await page.goto("/library?sources=open&sources_tab=catalogue");
      const advice = page.getByRole("region", { name: "runbooks" }).getByRole("region", { name: "Mode advice" });
      await advice.getByRole("button", { name: "Apply" }).click();
      await expect(advice.getByRole("group", { name: /^Change documents from/ })).toBeFocused();
      expect(await violations(page)).toEqual([]);
    });

    test("the Composite reads' Add from file and Approve dialogs", async ({ page }) => {
      await installApi(page, { knowledgeRows: 4, knowledgeSources: sources });
      await installComposites(page, catalogPages().admin);
      await page.goto("/library?sources=open&sources_tab=catalogue");
      const section = page.getByRole("region", { name: "Composite reads" });
      await section.getByRole("button", { name: "Add from file" }).click();
      const add = page.getByRole("dialog", { name: "Add a composite read from a file" });
      await add.getByLabel("Choose a file").setInputFiles({
        name: "blocker_fixes.json",
        mimeType: "application/json",
        buffer: Buffer.from(JSON.stringify(COMPOSITE_FILE)),
      });
      await add.getByRole("button", { name: "Check" }).click();
      await expect(add.getByRole("list", { name: "Checked parts" })).toBeVisible();
      expect(await violations(page), "Add from file").toEqual([]);
      await add.getByRole("button", { name: "Save" }).click();
      await section
        .getByRole("region", { name: /Pending approval/ })
        .getByRole("button", { name: "Approve" })
        .click();
      const approve = page.getByRole("dialog", { name: "Approve blocker_fixes" });
      await expect(approve.getByRole("checkbox")).toBeVisible();
      expect(await violations(page), "Approve").toEqual([]);
    });

    test("a source's details", async ({ page }) => {
      await installApi(page, { knowledgeRows: 4, knowledgeSources: sources });
      await page.route("**/v1/knowledge.source.inspect", (route) =>
        route.fulfill({ json: { ...sources[0], documents: [] } }),
      );
      await page.goto("/library?sources=open");
      await page.getByRole("button", { name: "design-docs", exact: true }).click();
      const dialog = page.getByRole("dialog", { name: "design-docs" });
      await expect(dialog.getByRole("heading", { name: "Jobs", exact: true })).toBeVisible();
      expect(await violations(page)).toEqual([]);
    });

    test("a rolling source's question before its decision mining turns on", async ({ page }) => {
      await installApi(page, { knowledgeRows: 4, knowledgeSources: sources });
      const mining = {
        mine_decisions: false,
        origin: "document",
        default_reason: "rolling",
        select: [],
        exclude: [],
        daily_budget_usd: 25,
        daily_budget_default: true,
        spent_today_usd: 0,
        queued: 0,
        pending: 0,
        discovering: false,
        quiet_period_s: 0,
        quiet_period_default: true,
        rolling: true,
      };
      await page.route("**/v1/knowledge.source.inspect", (route) =>
        route.fulfill({ json: { ...sources[0], documents: [], mining } }),
      );
      await page.goto("/library?sources=open");
      await page.getByRole("button", { name: "design-docs", exact: true }).click();
      const details = page.getByRole("dialog", { name: "design-docs" });
      await details.getByRole("switch", { name: "Mine decisions from these documents" }).click();
      const question = page.getByRole("dialog", { name: "Turn on decision mining?" });
      await settled(question);
      await expect(question.getByRole("button", { name: "Cancel" })).toBeFocused();
      expect(await violations(page)).toEqual([]);
      await question.getByRole("button", { name: "Cancel" }).click();
      await expect(question).toBeHidden();
    });

    test("a source's Edit card dialog", async ({ page }) => {
      await installApi(page, { knowledgeRows: 4, knowledgeSources: sources, catalog: [catalogPages().admin] });
      await page.route("**/v1/knowledge.source.inspect", (route) =>
        route.fulfill({ json: { ...sources[0], documents: [], card: { description: "Design notes.", tags: [] } } }),
      );
      await page.goto("/library?sources=open");
      await page.getByRole("button", { name: "design-docs", exact: true }).click();
      await page.getByRole("dialog", { name: "design-docs" }).getByRole("button", { name: "Edit card…" }).click();
      const card = page.getByRole("dialog", { name: "Edit card: design-docs" });
      await expect(card.getByLabel("Description", { exact: true })).toHaveValue("Design notes.");
      expect(await violations(page)).toEqual([]);
    });

    // An assigned source moved to the per-item lists: the review lists the kept decisions
    // whose versions move or are stated again.
    test("an assigned source's narrowing review with the kept decisions it changes", async ({ page }) => {
      const assigned = {
        ...sources[0],
        name: "notes",
        kind: "mcp",
        credential_mode: "worker",
        config: {},
        items: [{ id: "page-1" }],
        worker_subject: "sa:docs-sync",
        reader: "wiki_pages",
        created_by: "e2e@example.com",
        managed_by: "e2e@example.com",
        max_documents: 500,
        paused: false,
      };
      const assignment = {
        ref: "conn-7",
        generation: 3,
        profile_digest: "ab".repeat(32),
        selection: "selected",
        changed_since: false,
      };
      const affected = [
        {
          memory_key: "decision:pricing",
          scenario: "Pricing for the acme plan",
          moving: ["r2", "r3"],
          staying: ["r1"],
          rederive: ["r1"],
        },
        { memory_key: "decision:launch", scenario: "", moving: ["r9"], staying: [], rederive: [] },
      ];
      await installApi(page, { knowledgeRows: 4, knowledgeSources: [assigned] });
      await page.route("**/v1/ops.capabilities", (route) => route.fulfill({ json: { access_lists: "enforced" } }));
      await page.route("**/v1/knowledge.source.inspect", (route) =>
        route.fulfill({ json: { ...assigned, assignment, documents: [] } }),
      );
      await page.route("**/v1/knowledge.source.worker_assign_preview", (route) =>
        route.fulfill({
          json: {
            name: "notes",
            source_id: "0b9d7c1e-5a55-4a0e-9a53-6f0f4d1f3c11",
            created: false,
            changed: true,
            access_rule: {
              reader_policy: "source_permission_checked",
              reason: "",
              stores_copy: true,
              later_matches: false,
            },
            stores_copy: true,
            includes_later_matches: false,
            item_count: 1,
            switch: "narrow",
            copies: 2,
            decisions: { move: 0, retire: 0, affected, affected_total: 3 },
          },
        }),
      );
      await page.goto("/library?sources=open");
      await page.getByRole("button", { name: "Actions for notes", exact: true }).click();
      await page.getByRole("menuitem", { name: "Edit assignment", exact: true }).click();
      const dialog = page.getByRole("dialog", { name: "Edit the assignment of notes" });
      const lists = dialog.getByRole("radio", { name: "Only the people each document's list names", exact: true });
      await expect(lists).not.toHaveAttribute("aria-disabled", "true");
      await lists.click();
      await dialog.getByRole("button", { name: "Review", exact: true }).click();
      await expect(
        dialog.getByText("Pricing for the acme plan: 2 versions move, 1 stays (1 stated again)."),
      ).toBeVisible();
      await expect(
        dialog.getByText("…and 1 more kept decision whose versions move or are stated again."),
      ).toBeVisible();
      await settled(dialog);
      expect(await violations(page)).toEqual([]);
    });

    // A chat source's history import in its details' Jobs section, named for the source.
    async function historyImport(page: Page, cases: string[]) {
      await installApi(page, { knowledgeRows: 4 });
      await routeArchiveImports(page, cases);
      await page.goto("/library?sources=open");
      await page.getByRole("button", { name: ARCHIVE_SOURCE, exact: true }).click();
      const job = page
        .getByRole("dialog", { name: ARCHIVE_SOURCE })
        .getByRole("group", { name: `History import of ${ARCHIVE_SOURCE}` });
      await expect(job).toBeVisible();
      return job;
    }

    test("a source's running history import and its stop step", async ({ page }) => {
      const job = await historyImport(page, ["running", "undone"]);
      await expect(job.getByText("40 of 120 documents written", { exact: false })).toBeVisible();
      expect(await violations(page)).toEqual([]);
      await job.getByRole("button", { name: "Stop import", exact: true }).click();
      await settled(page.getByRole("dialog", { name: "Stop the import?" }));
      expect(await violations(page)).toEqual([]);
    });

    test("a source's previewed history import and its confirm command", async ({ page }) => {
      const job = await historyImport(page, ["previewed"]);
      await expect(job.getByRole("button", { name: "Copy the confirm command" })).toBeVisible();
      // The command wraps inside its block: neither the page nor the job's group is wider.
      for (const el of [page.locator("html"), job])
        expect(await el.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0);
      expect(await violations(page)).toEqual([]);
    });

    test("a source's ended history import and its undo step", async ({ page }) => {
      const job = await historyImport(page, ["done_undo_previewed"]);
      await job.getByRole("button", { name: "Undo import", exact: true }).click();
      const step = page.getByRole("dialog", { name: `Undo the import into ${ARCHIVE_SOURCE}?` });
      await settled(step);
      await expect(step.getByLabel(/to confirm$/)).toBeFocused();
      expect(await violations(page)).toEqual([]);
    });

    test("a source's Unfurl links dialog", async ({ page }) => {
      await installApi(page, { knowledgeRows: 4, knowledgeSources: sources, catalog: [catalogPages().admin] });
      const limits = { per_item: 3, timeout_s: 10, max_chars: 10000 };
      const stored = { hosts: ["docs.example.com"], per_item: 2, timeout_s: null, max_chars: null, key_patterns: [] };
      const unfurl = { ...stored, per_item: 2, timeout_s: 10, max_chars: 10000, key_pattern_count: 0 };
      await page.route("**/v1/knowledge.source.inspect", (route) =>
        route.fulfill({
          json: {
            ...sources[0],
            documents: [],
            unfurl: { ...unfurl, limits, readable: true, active: true, stored },
          },
        }),
      );
      await page.goto("/library?sources=open");
      await page.getByRole("button", { name: "design-docs", exact: true }).click();
      await page
        .getByRole("dialog", { name: "design-docs" })
        .getByRole("button", { name: "Edit unfurl links" })
        .click();
      const dialog = page.getByRole("dialog", { name: "Unfurl links · design-docs" });
      await expect(dialog.getByLabel("Unfurl hosts, one per line")).toHaveValue("docs.example.com");
      expect(await violations(page)).toEqual([]);
    });

    test("a source's Access section with an Explain access answer", async ({ page }) => {
      await installApi(page, {
        knowledgeRows: 4,
        knowledgeSources: sources,
        accessExplain: { reads: true, codes: ["namespace_grant", "listed_email"] },
      });
      await page.route("**/v1/knowledge.source.inspect", (route) =>
        route.fulfill({ json: { ...sources[0], documents: [] } }),
      );
      await page.goto("/library?sources=open");
      await page.getByRole("button", { name: "design-docs", exact: true }).click();
      const explain = page.getByRole("dialog", { name: "design-docs" }).getByRole("form", { name: "Explain access" });
      await explain.getByLabel("Item").fill("docs/runbook.md");
      await explain.getByLabel("Person").fill("ana@example.com");
      await explain.getByRole("button", { name: "Explain", exact: true }).click();
      await expect(page.getByRole("list", { name: "Reasons" }).getByRole("listitem")).toHaveCount(2);
      expect(await violations(page)).toEqual([]);
    });

    // An indexed match, a document a person erasure keeps out, and an entry that names nothing.
    const locate = {
      entries: [
        {
          entry: "https://docs.google.com/document/d/abc123/edit",
          matches: [
            {
              source: "design-docs",
              kind: "gdrive",
              state: "indexed",
              address: "https://docs.google.com/document/d/abc123/edit",
              reason: "",
              rule_id: "",
              holders: [],
              listing_state: "",
              seen_at: "",
            },
          ],
          more: false,
          unrecognised: null,
        },
        {
          entry: "gdrive:file:1",
          matches: [
            {
              source: "design-docs",
              kind: "gdrive",
              state: "excluded",
              address: "gdrive:file:1",
              reason: "person",
              rule_id: "",
              holders: [{ entry_id: "sx_1", created_at: "2026-03-04T00:00:00+00:00", whole: true }],
              listing_state: "",
              seen_at: "",
            },
          ],
          more: false,
          unrecognised: null,
        },
        {
          entry: "https://acme.example.com/page",
          matches: [],
          more: false,
          unrecognised: {
            state: "unrecognised",
            message: "link not recognised: no link form or link pattern here reads it",
            kinds_not_reading: [],
            sources_without_pattern: ["pages"],
          },
        },
      ],
    };
    const openDetail = async (page: Page) => {
      await installApi(page, { knowledgeRows: 4, knowledgeSources: sources, locate });
      await page.route("**/v1/knowledge.source.inspect", (route) =>
        route.fulfill({ json: { ...sources[0], documents: [] } }),
      );
      await page.goto("/library?sources=open");
      await page.getByRole("button", { name: "design-docs", exact: true }).click();
      return page.getByRole("dialog", { name: "design-docs" });
    };

    test("a source's Check a link dialog with an answer", async ({ page }) => {
      const detail = await openDetail(page);
      await detail.getByRole("button", { name: "Check a link" }).click();
      const check = page.getByRole("dialog", { name: "Check a link" });
      await check.getByLabel("Links or addresses, one a line").fill(locate.entries.map((e) => e.entry).join("\n"));
      await check.getByRole("button", { name: "Check", exact: true }).click();
      await expect(check.getByRole("list", { name: "Answers" }).getByRole("listitem")).not.toHaveCount(0);
      await expect(check.getByText("link not recognised: no link form or link pattern here reads it")).toBeVisible();
      expect(await violations(page)).toEqual([]);
    });

    test("Check a link opens and closes from the keyboard", async ({ page }) => {
      const detail = await openDetail(page);
      const button = detail.getByRole("button", { name: "Check a link" });
      await expect(button).toBeVisible();
      const focused = () => button.evaluate((el) => el === document.activeElement);
      for (let i = 0; i < 80 && !(await focused()); i++) await page.keyboard.press("Tab");
      await expect(button).toBeFocused();
      await page.keyboard.press("Enter");
      const check = page.getByRole("dialog", { name: "Check a link" });
      await expect(check).toBeVisible();
      await expect.poll(() => check.evaluate((el) => el.contains(document.activeElement))).toBe(true);
      await page.keyboard.press("Escape");
      await expect(check).toBeHidden();
      await expect(button).toBeFocused();
    });

    test("a source's Coverage section with its unresolved references open", async ({ page }) => {
      await installApi(page, {
        knowledgeRows: 4,
        knowledgeSources: sources,
        unresolved: { "design-docs": UNRESOLVED_REPORT },
      });
      await page.route("**/v1/knowledge.source.inspect", (route) =>
        route.fulfill({ json: { ...sources[0], documents: [] } }),
      );
      await page.goto("/library?sources=open");
      await page.getByRole("button", { name: "design-docs", exact: true }).click();
      const dialog = page.getByRole("dialog", { name: "design-docs" });
      await dialog.getByRole("button", { name: "Unresolved references", exact: true }).click();
      await expect(
        dialog.getByRole("table", { name: "Unresolved references by relation, scheme and container" }),
      ).toBeVisible();
      expect(await violations(page)).toEqual([]);
    });

    test("a namespace's settings on each tab", async ({ page }) => {
      await installApi(page);
      const info = {
        found: true,
        namespace: NAMESPACE,
        owner_email: "e2e@example.com",
        description: "",
        tags: [],
        active: true,
        visibility: "private",
        requires_approval: false,
        join_policy: "inherit",
        captured_conflict_policy: "manual_review",
        capture_generation_io: null,
        classification: "standard",
        kind: "memory",
        consolidation_enabled: false,
        conflict_threshold: null,
        daily_cost_cap_usd: 5,
        created_at: "",
        updated_at: "",
      };
      await page.route("**/v1/namespace.get", (route) => route.fulfill({ json: info }));
      await page.goto("/spaces");
      await page.getByRole("button", { name: `Actions for ${NAMESPACE}` }).click();
      await page.getByRole("menuitem", { name: "Settings", exact: true }).click();
      const dialog = page.getByRole("dialog", { name: `Settings · ${NAMESPACE}` });
      await expect(dialog.getByLabel("Description")).toBeVisible();
      expect(await violations(page)).toEqual([]);
      for (const name of ["Answers", "Governance", "Vector search"]) {
        await dialog.getByRole("tab", { name }).click();
        await expect(dialog.getByRole("tab", { name })).toHaveAttribute("aria-selected", "true");
        await page.waitForLoadState("networkidle");
        expect(await violations(page)).toEqual([]);
      }
    });

    test("a collection's Settings…", async ({ page }) => {
      await installApi(page, { knowledgeRows: 4 });
      await page.goto("/documents?collection=col-handbook");
      await page.getByRole("button", { name: "Actions for col-handbook" }).click();
      await page.getByRole("menuitem", { name: "Settings…" }).click();
      const dialog = page.getByRole("dialog", { name: "Settings · col-handbook" });
      await expect(dialog.getByRole("tab", { name: "General" })).toHaveAttribute("aria-selected", "true");
      expect(await violations(page)).toEqual([]);
    });
  });
}

// Health's Index methods, with rows of this org each linked to the settings that change
// them and another org's row, and a namespace's Vector search tab with a table a class and
// its change dialog, at desktop and phone width.
for (const width of [1400, 375]) {
  test.describe(`Health's Index methods and the Vector search tab at ${width} px`, () => {
    test.use({ viewport: { width, height: 900 } });
    const entry = {
      org: "dev",
      namespace: NAMESPACE,
      label: "",
      vector_class: "documents",
      scope: "",
      scope_kind: "namespace",
      configured: "codes_first",
      serving: "codes_first",
      threshold_state: "report",
      not_helping: false,
      share: 0.92,
      binding: "vector_rows",
      scan_cpu_share: 0.31,
      scope_vectors: 980_000,
      projected_p95_ms: 230,
      cpu_ms_per_search: 460,
      filtered_share: 0.04,
      rate_source: "ledger",
      recommended: ["hnsw"],
      cost: { storage_bytes: 1, memory_bytes: 1_288_490_188, build_seconds: 2_400 },
      flags: ["method_threshold_passed"],
      evaluated_at: "2026-01-01T00:00:00Z",
    };

    test("Index methods with a current org's rows and another org's", async ({ page }) => {
      // Every org's report is a platform admin's read, on its own route.
      await installApi(page, { platformAdmin: true });
      await page.route("**/v1/admin/vector_search.report", (route) =>
        route.fulfill({
          json: {
            entries: [
              entry,
              { ...entry, vector_class: "memory", scope: "shared", scope_kind: "memory" },
              { ...entry, org: "acme", namespace: "ops" },
            ],
            next_cursor: null,
            last_pass_at: new Date().toISOString(),
            report_share: 0.8,
          },
        }),
      );
      await page.goto("/admin/health?tab=indexmethods");
      await page.getByRole("button", { name: "Every organization" }).click();
      const table = page.getByRole("table", { name: "Index methods" });
      await expect(table.getByRole("link", { name: `Open the Vector search settings of ${NAMESPACE}` })).toHaveCount(2);
      await expect(table.getByText("Switch to acme to change it")).toBeVisible();
      await page.waitForLoadState("networkidle");
      expect(await violations(page)).toEqual([]);
    });

    test("the Vector search tab's tables and its change dialog", async ({ page }) => {
      await installApi(page);
      await page.route("**/v1/namespace.get", (route) =>
        route.fulfill({
          json: {
            found: true,
            namespace: NAMESPACE,
            owner_email: "e2e@example.com",
            description: "",
            tags: [],
            active: true,
            visibility: "private",
            kind: "memory",
            consolidation_enabled: false,
            conflict_threshold: null,
            created_at: "",
            updated_at: "",
          },
        }),
      );
      const scope = {
        scope: "",
        label: "",
        configured: "codes_first",
        serving: "codes_first",
        phase: "ready",
        source: "default",
        reason: "",
        detail: "",
        refused: {},
        threshold: null,
      };
      const status = {
        classes: ["documents", "memory"].map((c) => ({
          vector_class: c,
          default: "codes_first",
          exact_tables: [],
          embedding_model: "text-embedding-3-small",
          embedding_dim: 1536,
          vector_copy: null,
          scopes: [c === "memory" ? { ...scope, scope: "shared" } : scope],
        })),
        can_change_defaults: false,
        org_budget: { memory_share: 0.42, parts_share: null },
      };
      const dryRun = {
        method: "hnsw",
        partitions: 1,
        parts: 3,
        table_parts: 40,
        part_budget: 2_500,
        memory_bytes: 790_835_200,
        storage_bytes: 8_053_063_680,
        build_seconds: 1_740,
        rebuild_seconds: 1_740,
        cold_load_seconds: 12,
        p95_ms: 9,
        cpu_ms_per_search: 14,
        org_share: 0.5,
        warnings: [],
      };
      await page.route("**/v1/knowledge.vector_search_status", (route) => route.fulfill({ json: status }));
      await page.route("**/v1/knowledge.vector_search_set", (route) =>
        route.fulfill({ json: { ...status, dry_run: dryRun, changed: false } }),
      );
      await page.goto(`/spaces?namespace=${NAMESPACE}&settings=open&settings_tab=vector_search`);
      const settings = page.getByRole("dialog", { name: `Settings · ${NAMESPACE}` });
      await expect(settings.getByRole("table", { name: "Documents" })).toBeVisible();
      await expect(settings.getByRole("table", { name: "Memory" })).toBeVisible();
      // Each Change button names the class and the scope it changes.
      const names = await settings
        .getByRole("button", { name: /^Change method/ })
        .evaluateAll((buttons) => buttons.map((b) => b.getAttribute("aria-label")));
      expect(names).toEqual(["Change method: Documents, Whole namespace", "Change method: Memory, Shared memories"]);
      await page.waitForLoadState("networkidle");
      expect(await violations(page)).toEqual([]);
      await settings.getByRole("button", { name: names[1] ?? "" }).click();
      const change = page.getByRole("dialog", { name: names[1] ?? "" });
      await change.getByRole("radio", { name: "Graph index (HNSW)" }).click();
      await expect(change.getByRole("button", { name: "Confirm" })).not.toHaveAttribute("aria-disabled");
      expect(await violations(page)).toEqual([]);
    });
  });
}

// Add document with an audio file picked: its transcription options, at desktop and phone width.
for (const width of [1400, 375]) {
  test(`Add document's transcription options for an audio file at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await open(page, "/documents");
    await page.getByRole("main").getByRole("button", { name: "Add document", exact: true }).first().click();
    const dialog = page.getByRole("dialog", { name: "Add document", exact: true });
    await dialog
      .getByLabel("Choose a file to upload")
      .setInputFiles({ name: "standup.m4a", mimeType: "audio/mp4", buffer: Buffer.from("audio") });
    await expect(dialog.getByRole("group", { name: "Transcription" })).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });
}

// Settings → Structure's Add derived rule dialog, open, at desktop and phone width.
for (const width of [1400, 375]) {
  test(`the Add derived rule dialog at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    await page.route("**/v1/memory_schema.list", (route) => route.fulfill({ json: { schemas: [] } }));
    await page.route("**/v1/profile_schema.get", (route) =>
      route.fulfill({ json: { found: false, json_schema: {}, updated_by: "", updated_at: null } }),
    );
    await page.route("**/v1/namespace.list_ontology", (route) =>
      route.fulfill({ json: { entries: [], derived_max_path: 3 } }),
    );
    await page.route("**/v1/namespace.list_categories", (route) => route.fulfill({ json: { categories: [] } }));
    await page.goto("/settings?tab=structure");
    await page.getByRole("button", { name: "Add rule" }).click();
    const dialog = page.getByRole("dialog", { name: "Add derived rule" });
    await expect(dialog.getByRole("button", { name: "Add step" })).toBeVisible();
    await page.waitForLoadState("networkidle");
    expect(await violations(page)).toEqual([]);
  });
}

// Edit items over a source's details, with each native kind's fields.
const NATIVE_SOURCES = {
  "acme-issues": "github",
  "acme-wiki": "notion",
  "acme-chat": "slack",
  "acme-tracker": "linear",
};
for (const width of [1400, 375]) {
  test(`Edit items of each native kind at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const sources = Object.entries(NATIVE_SOURCES).map(([name, kind]) => listedRow(kind, name));
    await installSourceSetup(page, { sources: { [NAMESPACE]: sources } });
    for (const name of Object.keys(NATIVE_SOURCES)) {
      await withDetails(page, name, async (details) => {
        await details.getByRole("button", { name: "Edit items and options", exact: true }).click();
        const edit = page.getByRole("dialog", { name: `Edit items · ${name}` });
        await expect(edit.getByRole("button", { name: "Save changes" })).toBeVisible();
        await page.waitForLoadState("networkidle");
        expect(await violations(page), name).toEqual([]);
        await edit.getByRole("button", { name: "Cancel", exact: true }).click();
        await expect(edit).toHaveCount(0);
      });
    }
  });
}
