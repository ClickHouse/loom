import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { installApi, memoryDetail, NAMESPACE, posted, SMALL_SEED } from "./fixtures";

for (const [task, path] of [
  ["duplicates", "/admin/review_queue?namespace=" + NAMESPACE + "&tab=duplicates"],
  ["skills", "/skills?namespace=" + NAMESPACE],
] as const) {
  test(`a failed membership check can recover on the same ${task} page`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await installApi(page, { viewer: true });
    let available = false;
    let retries = 0;
    let copies = 0;
    await page.route("**/v1/namespace.list_mine", async (route) => {
      if (!available) return route.fulfill({ status: 503, json: { code: "UNAVAILABLE" } });
      retries++;
      return route.fallback();
    });
    await page.route("**/v1/memory.dedup_list", (route) => {
      copies++;
      return route.fulfill({ json: { clusters: [] } });
    });
    await page.route("**/v1/knowledge.dedup_list", (route) => route.fulfill({ json: { doc_clusters: [] } }));
    await page.route("**/v1/memory.agents_list", (route) => route.fulfill({ json: { agents: [] } }));
    await page.goto(path);
    const retry = page.getByRole("button", { name: "Retry access check" });
    await expect(retry).toBeVisible();
    await expect(retry).toBeInViewport();
    expect(copies).toBe(0);
    const before = page.url();
    available = true;
    await retry.focus();
    await page.keyboard.press("Enter");
    await expect(retry).toHaveCount(0);
    await expect(page.getByRole("heading", { level: 1 })).toBeFocused();
    expect(retries).toBe(1);
    expect(page.url()).toBe(before);
    if (task === "duplicates") {
      await expect(page.getByRole("tab", { name: /Duplicates/, selected: true })).toBeVisible();
      await expect.poll(() => copies).toBeGreaterThan(0);
      await page.getByRole("button", { name: "Browse", exact: true }).click();
      await expect(page.getByRole("tab", { name: "Curator" })).toBeVisible();
    } else {
      await expect(page.getByRole("button", { name: "New skill", exact: true })).toBeEnabled();
    }
  });
}

for (const timing of ["immediate", "delayed"]) {
  test(`retirement links distinguish sessions and keep focus after deletion (${timing} refresh)`, async ({ page }) => {
    await installApi(page);
    const key = "preferred-format";
    const shared = { namespace: NAMESPACE, agent: "planner", user_id: "reviewer", memory_key: key };
    const old = {
      ...shared,
      session_id: "s1",
      memory_id: "older",
      status: "superseded",
      superseded_by: "newer",
      value: "Use a table.",
    };
    const current = { ...shared, session_id: "s2", memory_id: "newer", status: "active", value: "Use a list." };
    await page.route("**/v1/memory.auto_retirements", (route) =>
      route.fulfill({
        json: {
          rows: [
            {
              ...old,
              value: undefined,
              superseded_by_key: key,
              reason: "kept_in_review",
              ts: new Date(Date.now() - 60_000).toISOString(),
            },
          ],
          next_cursor: null,
        },
      }),
    );
    let deleted = false;
    let release = () => {};
    const drawerClosed = new Promise<void>((resolve) => {
      release = resolve;
    });
    await page.route("**/v1/memory.delete", (route) => {
      deleted = true;
      return route.fulfill({ json: { tombstoned: true } });
    });
    await page.route("**/v1/memory.statuses", async (route) => {
      if (deleted && timing === "delayed") await drawerClosed;
      return route.fulfill({
        json: {
          rows: [
            { memory_id: old.memory_id, status: old.status, superseded_by: current.memory_id },
            { memory_id: current.memory_id, status: deleted ? "deleted" : current.status },
          ],
        },
      });
    });
    await page.route("**/v1/memory.get_by_id", (route) =>
      route.fulfill({ json: memoryDetail(key, posted(route).memory_id === old.memory_id ? old : current) }),
    );
    await page.route("**/v1/memory.get", (route) => {
      const body = posted(route);
      const match = [old, current].find(
        (row) =>
          row.session_id === body.session_id &&
          row.agent === body.agent &&
          row.user_id === body.user_id &&
          row.memory_key === body.memory_key &&
          row.namespace === body.namespace,
      );
      return route.fulfill({ json: match ? memoryDetail(key, match) : { found: false } });
    });
    await page.goto(`/admin/review_queue?namespace=${NAMESPACE}&tab=auto`);
    for (const [side, value] of [
      ["retired", old.value],
      ["replacement", current.value],
    ]) {
      await page.getByRole("button", { name: `Open ${side} memory ${key}` }).click();
      const drawer = page.getByRole("dialog");
      await expect(drawer.getByText(value, { exact: true })).toBeVisible();
      if (side === "retired") {
        await page.keyboard.press("Escape");
      } else {
        await drawer.getByRole("button", { name: "Delete", exact: true }).click();
        await page.getByRole("button", { name: "Delete", exact: true }).last().click();
      }
      await expect(drawer).toBeHidden();
    }
    if (timing === "delayed")
      await expect(page.getByRole("button", { name: `Open replacement memory ${key}` })).toBeFocused();
    release();
    await expect(page.getByRole("table", { name: "Auto-resolved memories" }).getByText("Deleted")).toBeVisible();
    await expect(page.getByRole("button", { name: `Open retired memory ${key}` })).toBeFocused();
  });
}

for (const [reason, title] of [
  ["clear", "the resolver history distinguishes pairs from individual memories"],
  ["low_confidence", "a comparison can explain an open pair without suggesting a bulk change"],
] as const) {
  test(title, async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 850 });
    await installApi(page);
    const entry = (key: string, peers: string[]) => ({
      memory_key: key,
      memory_id: key,
      content_sha256: key,
      conflict_with: peers,
      memory_type: "semantic",
      agent: "support",
      created_at: "2026-01-01T00:00:00Z",
      version: 7,
      value: `Claim about ${key}`,
      pinned: false,
    });
    const rows = [
      entry("plan", ["draft", "guide"]),
      entry("draft", ["plan"]),
      entry("guide", ["plan"]),
      entry("note", []),
    ];
    await page.route("**/v1/conflicts.list", (route) => {
      const body = posted(route);
      const json = body.count_only
        ? { rows: [], total: 4, open_conflicts: 3 }
        : body.keys_only
          ? { rows: [], keys: rows.map((r) => r.memory_key) }
          : { rows, next_before_version: null };
      return route.fulfill({ json });
    });
    const reads: unknown[] = [];
    await page.route("**/v1/audit.list", (route) => {
      const body = posted(route);
      if (body.event_type !== "memory.conflict_resolver") return route.fallback();
      reads.push(body.cursor);
      const event = {
        ts: "2026-01-02T00:00:00Z",
        event_type: body.event_type,
        row_hash: "comparison",
        subject: JSON.stringify({
          memory_id: "plan",
          content_sha256: "plan",
          pairs:
            reason === "clear"
              ? [{ peer_id: "draft", action: "clear", verdict: "related" }]
              : [
                  {
                    peer_id: "draft",
                    memory_sha256: "plan",
                    peer_sha256: "draft",
                    action: "nothing",
                    verdict: "update",
                    same_entity: true,
                    same_attribute: true,
                    reason,
                    confidence: 0.42,
                  },
                ],
        }),
      };
      const json = body.cursor ? { rows: [event], next_cursor: null } : { rows: [], next_cursor: "older" };
      return route.fulfill({ json });
    });
    await page.route("**/v1/conflicts.propose_revision", (route) =>
      route.fulfill({ json: { found: true, suggestions: [], memories: rows } }),
    );
    await page.goto(`/admin/review_queue?namespace=${NAMESPACE}&tab=conflicts`);
    const show = page.getByRole("button", { name: "Show resolver suggestions" });
    await show.click();
    const note = page.getByRole("status").filter({ hasText: "No verified updates" });
    await expect(note).toContainText("1 of 2 loaded pairs has a saved comparison.");
    await expect(note).toContainText("1 memory is listed without a pair.");
    if (reason === "clear") {
      await expect(note).toContainText("There is no update to apply for 1 pair.");
    } else {
      await expect(note).toContainText("1 pair needs an individual decision.");
      await expect(page.getByText(/confidence was too low/i)).toBeVisible();
      await expect(page.getByRole("button", { name: "Accept selected" })).toHaveCount(0);
    }
    expect(reads).toEqual([undefined, "older"]);
    await expect(show).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Load older suggestions" })).toHaveCount(0);
    expect(await page.locator("main").evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
  });
}

for (const [groups, capped, notice, via] of [
  [0, false, "No memories need review for earlier decisions."],
  [1, false, "Review memories about 1 earlier decision."],
  [2, false, "Review memories about 2 earlier decisions."],
  [3, true, "Review memories about at least 3 earlier decisions."],
  [2, false, "Review memories about 2 earlier decisions.", "Browse"],
  [0, false, "No memories need review for earlier decisions.", "Memories"],
] as const) {
  test(`an admin can recheck the count for earlier decisions without reloading the queue (${groups}${via ? " via " + via : ""})`, async ({
    page,
  }) => {
    if (!via) await page.setViewportSize({ width: 375, height: 850 });
    await installApi(page);
    await page.route("**/v1/conflicts.list", (route) =>
      route.fulfill({ json: { rows: [], total: 0, open_conflicts: 0, next_before_version: null } }),
    );
    const attempts: Record<string, unknown>[] = [];
    let finish = () => {};
    const pending = new Promise<void>((resolve) => {
      finish = resolve;
    });
    await page.route("**/v1/namespace.worklist", async (route) => {
      const body = posted(route);
      const kinds = body.kinds as string[] | undefined;
      if (!body.count_only || !kinds) return route.fallback();
      const target = kinds.length === 1 && kinds[0] === "names_replaced";
      if (target) {
        attempts.push(body);
        if (via) await pending;
      }
      return route.fulfill({
        json: {
          kinds: kinds.map((kind) => {
            if (kind === "names_replaced")
              return target
                ? { kind, total: groups * 3, groups_total: groups, capped, settle_role: "writer" }
                : { kind, total: 0, groups_total: 0, capped: true, settle_role: "writer" };
            return { kind, total: kind === "proposal" ? 4 : kind === "conflict" ? 1 : 0, settle_role: "admin" };
          }),
        },
      });
    });
    await page.goto(`/admin/review_queue?namespace=${NAMESPACE}&tab=conflicts`);
    const retry = page.getByRole("button", { name: "Recheck count", exact: true });
    await expect(retry).toBeVisible();
    await expect(page.getByText(/Counts unavailable for/)).toContainText("Upstream changes");
    expect(attempts).toHaveLength(0);
    expect(await page.locator("main").evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
    try {
      await retry.press("Enter");
      if (via) {
        await expect.poll(() => attempts.length).toBe(1);
        if (via === "Browse") {
          await page.getByRole("button", { name: "Browse", exact: true }).click();
          await expect(retry).toHaveCount(0);
          await page.getByRole("button", { name: "To decide", exact: true }).click();
        } else {
          const nav = page.getByRole("navigation", { name: "Sections" });
          await nav.getByRole("link", { name: "Memories", exact: true }).click();
          await expect(page.getByRole("heading", { name: "Memories", level: 1 })).toBeVisible();
          await nav.getByRole("link", { name: /Review queue/ }).click();
        }
        await expect(retry).toHaveAttribute("aria-busy", "true");
        await retry.press("Enter");
      }
    } finally {
      finish();
    }
    const upstream = page.getByRole("tab", { name: /Upstream changes/ });
    if (groups) await expect(upstream).toHaveText(new RegExp(`Upstream changes\\s*${groups}${capped ? "\\+" : ""}$`));
    else await expect(upstream).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "Review queue", level: 1 })).toBeFocused();
    await expect(
      page.locator('[data-toast-viewport][aria-live="polite"]').getByText(notice, { exact: true }),
    ).toBeVisible();
    await expect(page.getByRole("tab", { name: /Proposals/ })).toHaveText(/Proposals\s*4/);
    await expect(page.getByRole("tab", { name: /Conflicts/ })).toHaveAttribute("aria-selected", "true");
    await expect(retry).toHaveCount(0);
    expect(attempts).toEqual([
      expect.objectContaining({ namespace: NAMESPACE, kinds: ["names_replaced"], count_only: true, fresh: true }),
    ]);
  });
}

for (const scenario of [
  "cache expired",
  "cache shared",
  "retry fails first",
  "retry fails last",
  "retry denied first",
  "retry denied last",
  "retry remount last",
  "poll denied first",
  "poll denied last",
  "role restriction first",
  "role restriction last",
]) {
  test(`the queue keeps earlier decisions current during an older poll (${scenario})`, async ({ page }) => {
    const expired = scenario === "cache expired";
    const restricted = scenario.startsWith("role restriction");
    const split = restricted || scenario.startsWith("poll denied");
    const fails = split || scenario.startsWith("retry");
    const denied = scenario.includes("denied");
    const remount = scenario.includes("remount");
    let attempts = 0;
    let finishRetry = () => {};
    const manual = new Promise<void>((r) => {
      finishRetry = r;
    });
    await page.clock.install();
    await installApi(page);
    await page.route("**/v1/conflicts.list", (r) =>
      r.fulfill({ json: { rows: [], total: 0, open_conflicts: 0, next_before_version: null } }),
    );
    let polls = 0,
      release = () => {};
    const resume = new Promise<void>((r) => {
      release = r;
    });
    let primary = 0,
      releaseSecond = () => {};
    const later = new Promise<void>((r) => {
      releaseSecond = r;
    });
    await page.route("**/v1/namespace.worklist", async (r) => {
      const body = posted(r);
      const kinds = body.kinds as string[] | undefined;
      if (!body.count_only || !kinds) return r.fallback();
      const target = kinds.includes("names_replaced");
      const single = kinds.length === 1;
      const poll = target && !single ? ++polls : 0;
      // Hold both parts of the poll and deliver the refusal on either side of a transient failure.
      if (split && (poll === 2 || (!single && kinds.includes("conflict") && ++primary === 2))) {
        await resume;
        if (target === scenario.endsWith("first")) await later;
        if (restricted && !target)
          return r.fulfill({
            json: {
              kinds: [{ kind: "conflict", total: 1, settle_role: "admin" }],
              not_listed: [{ kind: "duplicate", cause: "role" }],
            },
          });
        return r.fulfill({ status: target ? 502 : 403, json: { detail: { message: "Count failed" } } });
      }
      if (poll === 2) await resume;
      if (target && single && fails) {
        attempts++;
        if (split || scenario.endsWith("last")) await manual;
        if (denied && !split)
          return r.fulfill({ status: 403, json: { detail: { code: "AUTH_INSUFFICIENT", message: "No access." } } });
        return r.fulfill({ status: 502, json: { detail: { message: "Count failed" } } });
      }
      if (poll > 2)
        return r.fulfill({ status: 403, json: { detail: { code: "AUTH_INSUFFICIENT", message: "Restricted." } } });
      return r.fulfill({
        json: {
          kinds: kinds.map((kind) => {
            const groups = single ? 2 : poll === 2 ? 7 : 0;
            return kind === "names_replaced"
              ? { kind, total: groups * 3, groups_total: groups, capped: poll === 1, settle_role: "writer" }
              : {
                  kind,
                  total: kind === "conflict" ? 1 : restricted && kind === "duplicate" ? 8 : 0,
                  settle_role: "admin",
                };
          }),
        },
      });
    });
    // The queue can fill the badge before the sidebar starts its five-minute poll.
    const sidebar = page.waitForResponse(
      (r) => r.url().endsWith("/v1/agents.connected") && r.request().postDataJSON()?.count_only,
    );
    await page.goto(`/admin/review_queue?namespace=${NAMESPACE}&tab=conflicts`);
    const controls = page.getByRole("navigation", { name: "Sections" });
    await sidebar;
    const queue = controls.getByRole("link", { name: /Review queue/ });
    const badge = queue.getByRole("img", { name: /items? you can decide/ });
    const retry = page.getByRole("button", { name: "Recheck count", exact: true });
    const tab = page.getByRole("tab", { name: /Upstream changes/ });
    await expect(retry).toBeVisible();
    await expect(badge).toHaveText(restricted ? "9" : "1");
    if (restricted) await expect(page.getByRole("tab", { name: /Duplicates/ })).toHaveText(/Duplicates\s*8/);
    for (let i = 0; i < 5; i++) await page.clock.fastForward(60010);
    await expect.poll(() => polls).toBe(2);
    if (split) {
      const response = (status: number) =>
        page.waitForResponse(
          (r) =>
            r.url().endsWith("/v1/namespace.worklist") &&
            r.request().postDataJSON().kinds?.length > 1 &&
            r.status() === status,
        );
      const refusal = response(restricted ? 200 : 403),
        failed = response(502);
      try {
        await retry.click();
        await expect.poll(() => attempts).toBe(1);
        release();
        await (scenario.endsWith("first") ? refusal : failed);
        releaseSecond();
        await Promise.all([refusal, failed]);
      } finally {
        release();
        releaseSecond();
        finishRetry();
      }
      if (restricted) {
        await expect(page.getByText(/count for earlier decisions is still incomplete/)).toBeVisible();
        await expect(badge).toHaveText("1");
        await expect(page.getByRole("tab", { name: /Duplicates/ })).toHaveCount(0);
        await expect(retry).toBeEnabled();
        return;
      }
      await expect(page.getByText(/Queue counts are unavailable/)).toBeVisible();
      await expect(retry).toHaveCount(0);
      await expect(badge).toHaveCount(0);
      await expect(page.getByRole("tab", { name: /Conflicts/ })).toHaveText("Conflicts");
      return;
    }
    const older = page.waitForResponse(
      (res) =>
        res.url().endsWith("/v1/namespace.worklist") &&
        res.request().postDataJSON().kinds?.length > 1 &&
        res.request().postDataJSON().kinds.includes("names_replaced") &&
        res.status() === 200,
    );
    if (fails) {
      const requested = page.waitForRequest(
        (r) =>
          r.url().endsWith("/v1/namespace.worklist") &&
          r.postDataJSON().kinds?.length === 1 &&
          r.postDataJSON().kinds[0] === "names_replaced",
      );
      try {
        await retry.click();
        await requested;
        if (scenario.endsWith("first"))
          await expect(
            page.getByText(denied ? /Queue counts are unavailable/ : /count for earlier decisions is still incomplete/),
          ).toBeVisible();
        release();
        await older;
        if (remount) {
          await controls.getByRole("link", { name: "Memories", exact: true }).click();
          await expect(page.getByRole("heading", { level: 1, name: "Memories" })).toBeVisible();
          await queue.click();
          await expect(page.getByRole("heading", { level: 1, name: "Review queue" })).toBeVisible();
        }
        if (scenario.endsWith("last")) await expect(retry).toHaveAttribute("aria-busy", "true");
        if (remount) await retry.press("Enter");
      } finally {
        release();
        finishRetry();
      }
      if (denied) {
        await expect(page.getByText(/Queue counts are unavailable/)).toBeVisible();
        await page.waitForLoadState("networkidle");
        await expect(badge).toHaveCount(0);
        await expect(tab).toHaveText("Upstream changes");
      } else {
        await expect(tab).toHaveText(/Upstream changes\s*7/);
        await expect(badge).toHaveText("8");
      }
      await expect(retry).toHaveCount(0);
      expect(attempts).toBe(1);
      await expect(page.getByRole("heading", { level: 1, name: "Review queue" })).toBeFocused();
      return;
    }
    try {
      await retry.click();
      await expect(tab).toHaveText(/Upstream changes\s*2/);
      await expect(badge).toHaveText("3");
      await controls.getByRole("link", { name: "Memories", exact: true }).click();
      await expect(page.getByRole("heading", { level: 1, name: "Memories" })).toBeVisible();
      if (expired) await page.clock.fastForward(26000);
      await queue.click();
      await expect(page.getByRole("heading", { level: 1, name: "Review queue" })).toBeVisible();
      if (expired) await expect(page.getByText(/Queue counts are unavailable/)).toBeVisible();
    } finally {
      release();
    }
    await older;
    await page.waitForLoadState("networkidle");
    expect(polls).toBe(expired ? 3 : 2);
    if (expired) {
      await expect(badge).toHaveCount(0);
      await expect(tab).toHaveText("Upstream changes");
    } else {
      await expect(badge).toHaveText("3");
      await expect(tab).toHaveText(/Upstream changes\s*2/);
    }
  });
}

test("Graph keeps a hit with no writer separate from the unnamed writer", async ({ page }) => {
  await installApi(page);
  const hit = { memory_key: "dock", memory_type: "semantic", agent: "", user_id: "", session_id: "" };
  await page.route("**/v1/memory.search", (r) =>
    r.fulfill({
      json: {
        embedding_model: "e2e",
        results: [
          { ...hit, content_excerpt: "Writer unavailable" },
          { ...hit, user_id: "-", session_id: "-", content_excerpt: "Departure time" },
        ],
      },
    }),
  );
  const reads: unknown[] = [];
  await page.route("**/v1/memory.get", (r) => {
    reads.push(r.request().postDataJSON());
    return r.fulfill({
      json: memoryDetail("dock", { agent: "", user_id: "-", session_id: "-", value: "Load at noon" }),
    });
  });
  await page.goto(`/graph?seed=${SMALL_SEED}`);
  const tree = page.getByRole("tree", { name: "Walk outline" });
  await tree.getByText(`${SMALL_SEED}-h1-0`, { exact: true }).click();
  const panel = page.getByRole("complementary", { name: "Inspector" });
  await panel.getByText("Writer unavailable", { exact: true }).click();
  await expect(panel.getByRole("button", { name: /Open in Memories/ })).toBeDisabled({ timeout: 2200 });
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(reads).toHaveLength(0);
  await panel.getByText("Departure time", { exact: true }).click();
  await expect(page.getByRole("dialog").getByText("Load at noon", { exact: true })).toBeVisible();
  expect(reads).toEqual([expect.objectContaining({ agent: "", user_id: "-", session_id: "-", memory_key: "dock" })]);
});

test("Graph shows the session passage in place and leaves the memory drawer closed", async ({ page }) => {
  await installApi(page);
  const key = "chunk:handoff:evening:0";
  const session_id = "handoff:evening";
  const content = "Find the last departure in the depot manifest.";
  await page.route("**/v1/memory.search", (r) =>
    r.fulfill({
      json: {
        embedding_model: "e2e",
        results: [
          {
            memory_key: key,
            agent: "dispatch",
            memory_type: "episodic",
            session_id,
            source: "chunk",
            content_excerpt: content,
          },
        ],
      },
    }),
  );
  let reads = 0;
  await page.route("**/v1/memory.get", (r) => {
    reads++;
    return r.fulfill({
      json: {
        found: true,
        agent: "",
        user_id: "",
        session_id: "",
        memory_type: "episodic",
        version: 0,
        value: { session_id, chunk_index: 0, content, neighbor_count: 0, parent_memory_key: "" },
      },
    });
  });
  await page.goto(`/graph?seed=${SMALL_SEED}`);
  const tree = page.getByRole("tree", { name: "Walk outline" });
  await tree.getByText(`${SMALL_SEED}-h1-0`, { exact: true }).click();
  const inspector = page.getByRole("complementary", { name: "Inspector" });
  await inspector.getByText(content, { exact: true }).click();
  await expect(inspector.getByText("Passage preview", { exact: true })).toBeVisible({ timeout: 2500 });
  await expect(inspector.getByText(key, { exact: true })).toBeVisible();
  await expect(inspector.getByRole("button", { name: "Open in Memories (passage preview only)" })).toBeDisabled();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(reads).toBe(0);
});

test("Graph leaves an empty search key closed when it has no memory ID", async ({ page }) => {
  await installApi(page);
  let emptyReads = 0;
  await page.route("**/v1/memory.search", (r) =>
    r.fulfill({
      json: {
        embedding_model: "e2e",
        results: [{ memory_key: "", memory_type: "semantic", content_excerpt: "An unkeyed memory" }],
      },
    }),
  );
  page.on("request", (r) => {
    if (r.url().endsWith("/v1/memory.get") && r.postDataJSON().memory_key === "") emptyReads++;
  });
  await page.goto(`/graph?seed=${SMALL_SEED}`);
  const tree = page.getByRole("tree", { name: "Walk outline" });
  await tree.getByText(`${SMALL_SEED}-h1-0`, { exact: true }).click();
  const inspector = page.getByRole("complementary", { name: "Inspector" });
  await inspector.getByText("An unkeyed memory", { exact: true }).click();
  await expect(inspector.getByText("No key to open", { exact: true })).toBeVisible({ timeout: 2500 });
  await expect(inspector.getByRole("button", { name: "Open in Memories (no memory key)" })).toBeDisabled();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(emptyReads).toBe(0);
});

for (const scenario of [
  "two writers",
  "key reused",
  "unnamed writer",
  "empty key",
  "blank owner",
  "Graph",
  "Graph blank redirect",
  "Graph changed writer",
  "restored writer",
  "restored original",
]) {
  test(`the original of a duplicate stays bound to its ID (${scenario})`, async ({ page }) => {
    const replaced = scenario === "key reused";
    const graph = scenario.startsWith("Graph");
    await page.setViewportSize(
      graph ? { width: 1440, height: 940 } : { width: scenario === "two writers" ? 320 : 375, height: 850 },
    );
    await installApi(page);
    const key =
      scenario === "empty key" || scenario === "Graph blank redirect"
        ? ""
        : "shipping/dispatch/notification-on-delayed-delivery/guide";
    const copy = {
      namespace: NAMESPACE,
      memory_id: "copy",
      memory_key: "dispatch-note",
      agent: "desk",
      user_id: scenario === "blank owner" ? "" : "staff",
      session_id: scenario === "blank owner" ? "" : "a",
      status: "duplicate",
      value: "See the dispatch guide.",
      canonical_key: key,
      duplicate_of: "original",
    };
    const original = {
      namespace: NAMESPACE,
      memory_id: "original",
      memory_key: key,
      agent: scenario === "unnamed writer" || scenario === "Graph blank redirect" ? "" : "dispatch",
      user_id: "plant",
      session_id: "b",
      value: "Call the carrier.",
    };
    const other = "Ask about vacation days.";
    const historyKeys: string[] = [];
    page.on("request", (req) => {
      if (req.url().endsWith("/v1/memory.history")) historyKeys.push(req.postDataJSON().memory_key);
    });
    await page.route("**/v1/memory.dedup_list", (r) =>
      r.fulfill({
        json: {
          clusters: [
            {
              canonical_id: original.memory_id,
              canonical_key: key,
              canonical_agent: original.agent,
              canonical_created_at: "2026-01-01",
              dup_count: 1,
              duplicates: [{ memory_id: copy.memory_id, memory_key: copy.memory_key, agent: copy.agent }],
            },
          ],
        },
      }),
    );
    await page.route("**/v1/knowledge.dedup_list", (r) => r.fulfill({ json: { doc_clusters: [] } }));
    let copiesRead = 0;
    let restoredAfterOpen = false;
    const opened: string[] = [];
    await page.route("**/v1/memory.get_by_id", (r) => {
      const target = posted(r).memory_id === original.memory_id ? original : copy;
      if (restoredAfterOpen && target === original)
        return r.fulfill({ json: memoryDetail(key, { ...original, agent: "rebound", value: other }) });
      if (target === copy && ++copiesRead > 1 && scenario === "restored writer")
        return r.fulfill({ json: memoryDetail(copy.memory_key, { ...copy, agent: "rebound", value: other }) });
      return r.fulfill({ json: memoryDetail(target.memory_key, target) });
    });
    await page.route("**/v1/memory.get", (r) => {
      const body = posted(r);
      if (body.memory_key === key) opened.push(String(body.agent));
      if (restoredAfterOpen && body.agent === "rebound")
        return r.fulfill({ json: memoryDetail(key, { ...original, agent: body.agent, value: other }) });
      if (body.memory_key === copy.memory_key) {
        if (scenario === "Graph changed writer")
          return r.fulfill({ json: memoryDetail(copy.memory_key, { ...copy, agent: "planner", value: other }) });
        const row = scenario === "blank owner" ? { ...copy, user_id: "-", session_id: "-" } : copy;
        return r.fulfill({ json: memoryDetail(copy.memory_key, row) });
      }
      const exact =
        body.namespace === NAMESPACE &&
        body.memory_key === key &&
        body.agent === original.agent &&
        body.user_id === original.user_id &&
        body.session_id === original.session_id;
      return r.fulfill({
        json: memoryDetail(key, exact && !replaced ? original : { ...original, memory_id: "other", value: other }),
      });
    });
    if (graph) {
      await page.route("**/v1/memory.search", (r) =>
        r.fulfill({
          json: {
            embedding_model: "e2e",
            results: [{ ...copy, memory_type: "semantic", content_excerpt: copy.value }],
          },
        }),
      );
      await page.goto(`/graph?seed=${SMALL_SEED}`);
      const tree = page.getByRole("tree", { name: "Walk outline" });
      await tree.getByText(`${SMALL_SEED}-h1-0`, { exact: true }).click();
      const panel = page.getByRole("complementary", { name: "Inspector" });
      const detail = page.waitForRequest(
        (r) => r.url().endsWith("/v1/memory.get") && r.postDataJSON().memory_key === copy.memory_key,
      );
      if (scenario === "Graph changed writer") await panel.getByText(copy.value, { exact: true }).click();
      else await panel.getByRole("button", { name: `Open in Memories: ${copy.memory_key}`, exact: true }).click();
      expect((await detail).postDataJSON()).toMatchObject({
        namespace: NAMESPACE,
        agent: copy.agent,
        user_id: copy.user_id,
        session_id: copy.session_id,
      });
      if (scenario === "Graph changed writer") {
        const drawer = page.getByRole("dialog");
        await expect(drawer.getByText(/Memory not found/)).toBeVisible();
        await expect(drawer.getByText(other, { exact: true })).toHaveCount(0);
        return;
      }
    } else {
      await page.goto(`/admin/review_queue?namespace=${NAMESPACE}&tab=duplicates`);
      if (!key) await expect(page.getByText(/Compare only/)).toBeVisible();
      await page.getByRole("button", { name: copy.memory_key, exact: true }).click();
      if (scenario === "restored writer") await expect(page.getByText(copy.value, { exact: true })).toBeVisible();
      await page.getByRole("button", { name: `Open memory ${copy.memory_key}`, exact: true }).click();
      if (scenario === "restored writer") {
        await expect(page.getByText(/writer.*changed/i).first()).toBeVisible({ timeout: 3500 });
        await expect(page.getByRole("dialog")).toHaveCount(0);
        await expect(page.getByText(other, { exact: true })).toHaveCount(0);
        expect(copiesRead).toBe(2);
        return;
      }
    }
    const drawer = page.getByRole("dialog");
    await expect(drawer.getByText(copy.value, { exact: true })).toBeVisible();
    const originalNote = drawer.getByRole("region", { name: "Original memory" });
    const redirect = originalNote.getByRole("button", { name: "Open original", exact: true });
    const targetId = originalNote.getByText("ID " + original.memory_id, { exact: true });
    await expect(targetId).toBeInViewport({ ratio: 1, timeout: 3000 });
    if (key) {
      const label = originalNote.getByText(key, { exact: true });
      await expect(label).toBeInViewport({ ratio: 1 });
      expect(await label.evaluate((el) => el.scrollWidth <= el.clientWidth && el.clientWidth > 0)).toBe(true);
    }
    expect(await drawer.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
    await expect(redirect).toBeInViewport({ ratio: 1 });
    if (scenario === "restored original") {
      restoredAfterOpen = true;
      await redirect.click();
      await expect(page.getByText(/original.*changed|verify the original memory/i).first()).toBeVisible({
        timeout: 3500,
      });
      await expect(drawer.getByText(copy.value, { exact: true })).toBeVisible();
      await expect(drawer.getByText(other, { exact: true })).toHaveCount(0);
      expect(opened).toEqual([]);
      return;
    }
    if (replaced || scenario === "two writers") {
      await drawer.getByRole("button", { name: /^History/ }).click();
      await expect.poll(() => historyKeys).toContain(copy.memory_key);
    }
    const lookup = page.waitForRequest(
      (r) => r.url().endsWith("/v1/memory.get") && r.postDataJSON().memory_key === key,
    );
    await redirect.click();
    expect((await lookup).postDataJSON()).toMatchObject({
      namespace: NAMESPACE,
      agent: original.agent,
      memory_key: key,
      user_id: original.user_id,
      session_id: original.session_id,
    });
    if (replaced) await expect(drawer.getByText(/Memory not found/)).toBeVisible();
    else await expect(drawer.getByText(original.value, { exact: true })).toBeVisible();
    if (replaced) expect(historyKeys).not.toContain(key);
    if (scenario === "two writers") await expect.poll(() => historyKeys).toContain(key);
    if (scenario === "empty key") {
      await drawer.getByRole("button", { name: "More actions", exact: true }).click();
      await page.getByRole("menuitem", { name: "Runs that read this" }).click();
      await expect(page).toHaveURL(/\/runs\?/);
      await page.goBack();
      await expect(page).toHaveURL(/\/admin\/review_queue\?/);
      await expect(drawer.getByText(original.value, { exact: true })).toBeVisible({ timeout: 3500 });
      expect(opened).toEqual([original.agent, original.agent]);
      await drawer.getByRole("button", { name: "Close inspector", exact: true }).click();
      await page.goForward();
      await expect(page).toHaveURL(/\/runs\?/);
      await page.goBack();
      await expect(page).toHaveURL(/\/admin\/review_queue\?/);
      await expect(page.getByRole("button", { name: copy.memory_key, exact: true })).toBeVisible({ timeout: 3500 });
      await expect(drawer).toHaveCount(0);
      expect(opened).toEqual([original.agent, original.agent]);
    }
    if (graph) await expect(page).toHaveURL(/\/graph\?/);
    await expect(drawer.getByText(other, { exact: true })).toHaveCount(0);
  });
}

for (const width of [320, 390]) {
  test(`duplicate keys that differ at the end stay readable at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 850 });
    await installApi(page);
    const prefix = "shipping/howto/dispatch-and-retry-on-a-delayed-delivery/";
    const copies = ["first", "second"].map((name) => ({
      memory_id: name,
      memory_key: prefix + name,
      agent: "dispatch-notification-handler-" + name,
    }));
    await page.route("**/v1/memory.dedup_list", (r) =>
      r.fulfill({
        json: {
          clusters: [
            {
              canonical_id: "original",
              canonical_key: prefix + "original",
              canonical_agent: "dispatcher",
              dup_count: copies.length,
              duplicates: copies,
            },
          ],
        },
      }),
    );
    await page.route("**/v1/knowledge.dedup_list", (r) => r.fulfill({ json: { doc_clusters: [] } }));
    await page.route("**/v1/memory.get_by_id", (r) => {
      const id = String(posted(r).memory_id);
      return r.fulfill({
        json: memoryDetail(prefix + id, {
          namespace: NAMESPACE,
          memory_id: id,
          agent: id === "original" ? "dispatcher" : copies.find((c) => c.memory_id === id)?.agent,
          value: "Text for " + id,
        }),
      });
    });
    await page.goto(`/admin/review_queue?namespace=${NAMESPACE}&tab=duplicates`);
    for (const copy of copies) {
      const key = page.getByRole("button", { name: copy.memory_key, exact: true });
      await expect(key).toBeVisible();
      for (const label of [
        key.getByText(copy.memory_key, { exact: true }),
        page.getByText(copy.agent, { exact: false }),
      ]) {
        await expect(label).toBeVisible();
        expect(await label.evaluate((el) => el.clientWidth > 0 && el.scrollWidth <= el.clientWidth)).toBe(true);
      }
      // A reviewer can open the comparison from the last visible line.
      await key.evaluate((el) => el.scrollIntoView({ block: "end" }));
      await key.press("Enter");
      await expect(key).toHaveAttribute("aria-expanded", "true");
      await expect(page.getByText("Text for " + copy.memory_id, { exact: true })).toBeVisible();
      for (const name of [`Keep both: ${copy.memory_key}`, `Actions for ${copy.memory_key}`]) {
        const action = page.getByRole("button", { name, exact: true });
        await expect(action).toBeInViewport({ ratio: 1 });
      }
      const menu = page.getByRole("button", { name: "Actions for " + copy.memory_key, exact: true });
      const removeOriginal = copy.memory_id === "first";
      await menu.click();
      const item = page.getByRole("menuitem", {
        name: removeOriginal ? "Delete original…" : "Delete this copy…",
        exact: true,
      });
      await expect(item).toBeVisible();
      expect(await item.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
      await item.click();
      const dialog = page.getByRole("dialog");
      await expect(dialog).toContainText(removeOriginal ? "Delete the original?" : "Delete this copy?");
      for (const text of [
        prefix + "original",
        copy.memory_key,
        copy.agent,
        "dispatcher",
        "ID original",
        "ID " + copy.memory_id,
      ])
        await expect(dialog).toContainText(text);
      await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
      expect(await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
      await dialog.getByRole("button", { name: "Cancel" }).click();
      await expect(dialog).toBeHidden();
    }
    expect(await page.locator("main").evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
  });
}

test("Curator separates live findings from the requirement blocking scheduled reviews", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 900 });
  await installApi(page);
  await page.route("**/v1/curator.status", (route) =>
    route.fulfill({
      json: {
        mode: "findings",
        state: "deployment_off",
        setup: [
          {
            code: "deployment_on",
            title: "Curator is enabled",
            changed_by: "operator",
            needed_for: "pass",
            met: false,
          },
        ],
        stale: {
          items: [
            {
              memory_id: "first",
              memory_key: "hint:first",
              agent: "analyst",
              user_id: "analyst-".repeat(12),
              session_id: "run-7",
              title: "Runbook changed",
              code: "stale_link",
            },
          ],
        },
      },
    }),
  );
  await page.goto(`/admin/review_queue?namespace=${NAMESPACE}&tab=curator`);
  await expect(page.getByRole("button", { name: /Out of date \(1\)/ })).toBeVisible();
  await expect(page.getByText("Not running")).toBeVisible();
  const next = page.getByText(/Ask a deployment operator to check LOOM_CURATOR_ENABLED/);
  await expect(next).toBeInViewport({ ratio: 1 });
  await page.getByRole("button", { name: "Full report" }).click();
  await expect(next).toBeVisible();
  const schedule = page.getByRole("region", { name: "Scheduled reviews" });
  await expect(schedule.getByRole("button", { name: "Curator run history" })).toBeVisible();
  await expect(schedule).not.toContainText("is due");
  await expect(page.getByRole("button", { name: "hint:first" })).toBeVisible();
  await expect(page.getByRole("button", { name: "hint:first" })).toHaveAccessibleDescription(
    `Memory · Agent analyst · User ${"analyst-".repeat(12)} · Session run-7`,
  );
  expect(await page.locator("main").evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
  expect(await violations(page)).toEqual([]);
});

for (const width of [1400, 375]) {
  test(`browse tabs explain empty lists and lead to live findings at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    const current = {
      memory_id: "newer",
      memory_key: "hint:current",
      agent: "support",
      user_id: "-",
      session_id: "-",
    };
    const entries = {
      "memory.auto_retirements": {
        rows: [
          {
            ...current,
            memory_id: "older",
            memory_key: "hint:earlier",
            superseded_by: current.memory_id,
            superseded_by_key: current.memory_key,
            reason: "conflict_resolver",
            ts: new Date(Date.now() - 60_000).toISOString(),
          },
        ],
        next_cursor: null,
      },
      "memory.statuses": { rows: [{ memory_id: "older", status: "superseded", superseded_by: "newer" }] },
      "conflicts.allowlist_list": { rows: [] },
      "stewardship.list": { items: [], counts: { total: 0 }, fallback_steward: "lead" },
      "knowledge.schema_checks.list": { items: [], counts: { total: 0, by_state: {} } },
      "curator.status": {
        state: "off",
        flagged: {
          items: [
            {
              ...current,
              memory_id: "flagged",
              memory_key: "hint:flagged",
              title: "Needs review",
              code: "graded_fails",
            },
          ],
        },
        stale: {
          items: Array.from({ length: 10 }, (_, i) => ({
            ...current,
            memory_id: i ? `other-${i}` : current.memory_id,
            memory_key: i ? `hint:other-${i}` : current.memory_key,
            title: "Linked code changed",
            code: "stale_link",
          })),
        },
      },
      "memory.definitions.disputes": { disputes: [], compared: 0, skipped: 0, unread_names: [] },
      "memory.definitions.list": { definitions: [], count: 0, ceiling: 500 },
      "knowledge.reports.list": { reports: [], truncated: false },
      "knowledge.corrections.list": { items: [], next_cursor: "" },
    };
    for (const [op, json] of Object.entries(entries)) {
      await page.route(`**/v1/${op}`, (route) => route.fulfill({ json }));
    }
    const button = (name: string) => page.getByRole("button", { name, exact: true });
    const visit = async (tab: string) => {
      await page.goto(`/admin/review_queue?namespace=${NAMESPACE}&tab=${tab}`);
      await expect(page.getByRole("tab", { selected: true })).toBeVisible();
    };
    const check = async () => {
      expect(await page.locator("main").evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
      expect(await violations(page)).toEqual([]);
    };
    await visit("auto");
    await expect(button("Open retired memory hint:earlier")).toBeVisible();
    await expect(button("Open replacement memory hint:current")).toBeVisible();
    await check();
    const finder = page.getByText("Find a queue by task");
    await finder.press("Enter");
    const tasks = page.getByRole("navigation", { name: "Review tasks" });
    await expect(tasks.getByText("Owners & review dates")).toBeVisible();
    await expect(tasks.getByText("Proposals")).toBeVisible();
    await check();
    await tasks.getByRole("button", { name: /Check the tables and columns/ }).press("Enter");
    await expect(page).toHaveURL(/tab=schema_checks/);
    await expect(page.getByRole("heading", { level: 1 })).toBeFocused();
    await expect(tasks).toHaveCount(0);
    await finder.click();
    await tasks.getByRole("button", { name: /Revisit a pair/ }).click();
    await expect(page).toHaveURL(/tab=exceptions/);
    await expect(page.getByRole("tab", { name: /Conflicts/, selected: true })).toBeVisible();
    await visit("conflicts");
    await button("Exceptions").press("Enter");
    await expect(page.getByRole("tab", { name: /Conflicts/, selected: true })).toBeVisible();
    await expect(page).toHaveURL(/tab=exceptions/);
    await button("Open Definitions").press("Enter");
    await expect(page.getByRole("heading", { level: 1 })).toBeFocused();
    await expect(page.getByText("No definitions were compared.")).toBeVisible();
    await expect(button("Open Memories")).toBeVisible();
    await expect(page).toHaveURL(/tab=definitions/);
    await page.getByText("How agents use definitions", { exact: true }).click();
    await expect(page.getByText(/save each meaning/)).toBeVisible();
    await check();
    await visit("stewardship");
    await expect(page.getByText("No items assigned for review")).toBeVisible();
    await expect(button("Open Documents")).toBeVisible();
    await page.getByText("Who can review an item?", { exact: true }).click();
    await expect(page.getByText(/Choose a person with direct writer/)).toBeVisible();
    await check();
    await visit("schema_checks");
    await expect(page.getByText(/Catch outdated database instructions/)).toBeVisible();
    await expect(button("Open Documents")).toBeVisible();
    await page.getByText("How to check a saved query", { exact: true }).click();
    await expect(page.getByText(/Name the database/)).toBeVisible();
    await check();
    await visit("curator");
    await expect(page.getByText("Schedule off")).toBeVisible();
    const copy = button("Copy command for team review");
    await expect(copy).toBeVisible();
    // The copy button can wrap below the command. It must stay in the same row container.
    const command = page.locator("code").filter({ hasText: "loom curator run", visible: true });
    await expect(command).toHaveText(`loom curator run --org=dev --namespace=${NAMESPACE}`);
    const row = await command.locator("..").boundingBox();
    const box = await copy.boundingBox();
    expect(box!.y).toBeGreaterThanOrEqual(row!.y);
    expect(box!.y + box!.height).toBeLessThanOrEqual(row!.y + row!.height);
    await expect(button("hint:current")).toHaveCount(0);
    await check();
    await button("Out of date (10)").press("Enter");
    await expect(button("hint:current")).toBeFocused();
    await expect(page.getByRole("heading", { name: "Out of date", exact: true })).toBeInViewport({ ratio: 1 });
    await expect(button("hint:current")).toBeInViewport({ ratio: 1 });
    await expect(button("hint:flagged")).toHaveCount(0);
    await button("Full report").click();
    await button("hint:current").focus();
    await page.keyboard.press("ArrowUp");
    await expect(button("hint:flagged")).toBeFocused();
    await page.keyboard.press("ArrowDown");
    await expect(button("hint:current")).toBeFocused();
    await check();
    await visit("reports");
    let sent: unknown;
    await page.route("**/v1/knowledge.reports.submit", (route) => {
      sent = posted(route);
      return route.fulfill({ json: { report_id: "r-missing", state: "open", version: 1 } });
    });
    await button("Report missing knowledge…").click();
    const form = page.getByRole("dialog", { name: "Report missing knowledge" });
    const problem = "No answer about annual refunds.";
    await form.getByRole("textbox", { name: "What is missing (required)" }).fill(problem);
    await form.getByRole("button", { name: "File report" }).click();
    await expect(form.getByText("Problem report filed")).toBeVisible();
    expect(sent).toMatchObject({ kind: "missing", problem, namespace: NAMESPACE });
    expect(sent).not.toHaveProperty("search");
    await page.keyboard.press("Escape");
    await expect(form).toHaveCount(0);
    await page.getByRole("button", { name: /^Corrections/ }).click();
    await expect(page.getByRole("tab", { name: /Reports/, selected: true })).toBeVisible();
    await expect(page).toHaveURL(/tab=corrections/);
    await button("Open Reports").click();
    await expect(page).toHaveURL(/tab=reports/);
    await button("Show all reports").press("Enter");
    await expect(page.getByRole("heading", { level: 1 })).toBeFocused();
    await expect(page.getByRole("heading", { name: "No reports" })).toBeVisible();
    await check();
    await button("Open Memories").click();
    await expect(page).toHaveURL(`/memories?namespace=${NAMESPACE}`);
  });
}
