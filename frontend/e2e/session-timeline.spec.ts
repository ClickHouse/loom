import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import {
  boxOf,
  codeReposFixture,
  installApi,
  memoryDetail,
  posted,
  sessionReceiptFixture,
  sessionTimelineFixture,
  settled,
} from "./fixtures";

// One session's timeline, code steps and memory steps together, where it is laid out: what
// each state says fits a desktop and a phone, and the filter, the rows and a memory's drawer
// keep the reader's place. What each row says is SessionTimeline.test.tsx's.

const NOW = Date.now();
const at = (minutes: number) => new Date(NOW - 3 * 3_600_000 + minutes * 60_000).toISOString();
const memory = (memory_key: string, over: Record<string, unknown> = {}) => ({
  namespace: "team",
  memory_key,
  version: "2",
  since: "current",
  pinned: false,
  verified: false,
  used: false,
  likely_used: false,
  misled: false,
  ...over,
});
const read = (minutes: number, trigger: string, cause: string, items: Record<string, unknown>[]) => ({
  ts: at(minutes),
  request_id: `req-${minutes}`,
  trigger,
  cause,
  operation: "context.pack",
  items,
});
const TIMELINE = sessionTimelineFixture(NOW);
const WHOLE = sessionReceiptFixture(NOW);
const COST = WHOLE.cost as Record<string, unknown>;
const RECEIPT = {
  ...WHOLE,
  reads: [
    read(-1, "session_start", "", [
      memory("mergetree/parts-limit", { pinned: true, used: true }),
      memory("mergetree/settings-owner", { since: "changed" }),
      memory("deploy/token-ttl", { since: "deleted", misled: true }),
      memory("deploy/freeze-window", { likely_used: true }),
      memory(`deploy/${"retry-limits-of-the-merge-queue-".repeat(4)}x`, { namespace: "platform" }),
    ]),
    read(2, "error", "make test", [memory("tests/clickhouse-binary", { used: true })]),
    read(6, "file", "src/Storages/MergeTree/MergeTreeSettingsImplementation.cpp", [memory("core/settings-review")]),
    read(33, "agent_search", "", [memory("core/partition-drop"), memory("core/partition-ttl")]),
  ],
  totals: { reads: 4, memories: 9 },
};

/** What the two reads answer beyond a whole session; a null receipt is a failed read. */
interface Answers {
  timeline?: Record<string, unknown>;
  receipt?: Record<string, unknown> | null;
}

async function open(page: Page, { timeline, receipt = {} }: Answers = {}): Promise<void> {
  await installApi(page, { codeRepos: codeReposFixture() });
  await page.route("**/v1/code.session_timeline", (r) => r.fulfill({ json: { ...TIMELINE, ...timeline } }));
  await page.route("**/v1/session.receipt", (r) =>
    receipt
      ? r.fulfill({ json: { ...RECEIPT, ...receipt } })
      : r.fulfill({ status: 503, json: { detail: { code: "UNAVAILABLE", message: "The store did not answer." } } }),
  );
  await page.route("**/v1/memory.get", (r) => {
    const { memory_key, namespace } = posted(r);
    return r.fulfill({ json: memoryDetail(String(memory_key), { namespace }) });
  });
  await page.goto("/repositories?session=sess-e2e");
}

const row = (page: Page, name: RegExp) => page.locator("[data-row-open]").filter({ hasText: name });
const rows = (page: Page) => page.locator("#session-steps [data-row-open]");

/** What runs past its box or scrolls sideways in it, and what a row's head cuts to less than
 *  can be read. */
const misfits = (page: Page) =>
  page.locator("#main").evaluate((main) => {
    const said = (el: Element) => `${el.tagName} ${el.textContent?.slice(0, 60)}`;
    const wide = [main, ...main.querySelectorAll("*")].filter(
      (el) => el.clientWidth > 0 && el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).overflowX !== "hidden",
    );
    const squeezed = [...main.querySelectorAll("[data-row-open] .truncate")].filter(
      (el) => el.scrollWidth > el.clientWidth && el.clientWidth < 100,
    );
    return [...wide, ...squeezed].map(said);
  });

const NOTHING = { empty_reason: "no_such_session", client: "", own: false, first_ts: null, last_ts: null };
const STATES: Array<Answers & { name: string; says: string[]; steps: number }> = [
  {
    name: "a Codex session says what is missing",
    timeline: { client: "codex" },
    receipt: { client: "codex", cost: { ...COST, agent_model: null, total: null, partial: ["no_agent_turns"] } },
    says: [
      "Loom $0.04. Codex does not report what its own model cost.",
      "Memory calls that named no session are not listed.",
    ],
    steps: 10,
  },
  {
    name: "a session with nothing recorded says so",
    timeline: { ...NOTHING, actor: "", steps: [], total_steps: 0, unattributed: [] },
    receipt: { ...NOTHING, cost: null, reads: null, totals: null, coverage: null },
    says: ["No code lookups to show"],
    steps: 0,
  },
  {
    name: "a failed read of the memory steps leaves the code steps on screen",
    receipt: null,
    says: ["Couldn't load the memory steps: ", "Couldn't read what this session cost.", "6 code steps · "],
    steps: 6,
  },
];

// The dashboard has one theme, so each width takes one of the two system colour schemes.
for (const { width, ...use } of [
  { width: 1280, colorScheme: "light" as const },
  { width: 390, colorScheme: "dark" as const, hasTouch: true, isMobile: true },
]) {
  test.describe(`${width} px`, () => {
    test.use({ viewport: { width, height: 844 }, ...use });

    test("every kind of step and the cost fit, closed and open", async ({ page }) => {
      await open(page);
      await expect(page.getByText("10 steps · 9 memories served · ")).toBeVisible();
      await expect(
        page.getByText("Loom stayed silent 5 times: 4 on the same topic, 1 with no confident match."),
      ).toBeVisible();
      await expect(rows(page)).toHaveCount(10);
      expect(await misfits(page)).toEqual([]);

      await page.getByRole("button", { name: "Cost details" }).click();
      await expect(page.getByRole("rowheader", { name: "Loom background estimate" })).toBeVisible();
      for (const step of await rows(page).all()) await step.click();
      await expect(page.locator("#session-steps [data-row-open][aria-expanded='true']")).toHaveCount(10);
      expect(await misfits(page)).toEqual([]);
      expect(await violations(page)).toEqual([]);
    });

    test("a filter keeps the place and the focus, and a reload keeps the filter", async ({ page }) => {
      await open(page);
      await expect(rows(page)).toHaveCount(10);
      const shown = page.getByRole("group", { name: "Steps shown" });
      // Low enough that the shortest list still fills it, or the page would have to scroll back.
      await page.setViewportSize({ width, height: 560 });
      await page.locator("#main").evaluate((main) => main.scrollTo(0, 120));
      const { y } = await boxOf(shown);
      for (const [name, count] of [
        ["Memory 4", 4],
        ["Code 6", 6],
        ["All 10", 10],
        ["Memory 4", 4],
      ] as const) {
        const kind = shown.getByRole("button", { name });
        await kind.click();
        await expect(rows(page)).toHaveCount(count);
        await expect(kind).toBeFocused();
        expect((await boxOf(shown)).y).toBeCloseTo(y, 0);
      }
      await page.reload();
      await expect(shown.getByRole("button", { name: "Memory 4" })).toHaveAttribute("aria-pressed", "true");
      await expect(rows(page)).toHaveCount(4);
    });

    test("a step opens by mouse and by keyboard, and Escape returns from a memory to its key", async ({ page }) => {
      await open(page);
      const start = row(page, /At the start of the session/);
      await start.click();
      await expect(start).toHaveAttribute("aria-expanded", "true");
      await start.click();
      await expect(start).toHaveAttribute("aria-expanded", "false");
      await page.keyboard.press("ArrowDown");
      const search = row(page, /Code search/);
      await expect(search).toBeFocused();
      await page.keyboard.press("Enter");
      await expect(search).toHaveAttribute("aria-expanded", "true");
      await page.keyboard.press("ArrowUp");
      await page.keyboard.press("Enter");
      await expect(start).toHaveAttribute("aria-expanded", "true");

      const key = page.getByRole("button", { name: "Open memory deploy/token-ttl" });
      const drawer = page.getByRole("dialog");
      for (const press of [() => key.click(), () => key.press("Enter")]) {
        await press();
        await expect(drawer.getByText("We stay on Postgres for the event store.")).toBeVisible();
        await settled(drawer);
        await page.keyboard.press("Escape");
        await expect(drawer).toHaveCount(0);
        await expect(key).toBeFocused();
      }
    });

    for (const { name, says, steps, ...answers } of STATES) {
      test(name, async ({ page }) => {
        await open(page, answers);
        for (const text of says) await expect(page.getByText(text)).toBeVisible();
        await expect(rows(page)).toHaveCount(steps);
        expect(await misfits(page)).toEqual([]);
        expect(await violations(page)).toEqual([]);
      });
    }
  });
}
