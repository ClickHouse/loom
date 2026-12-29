import { expect, test } from "@playwright/test";
import { ARCHIVE_SOURCE, installApi, routeArchiveImports, warmUp } from "./fixtures";

// Each route in `ROUTES` has a budget. One parametrized test over them with the default
// fixtures at 4x CPU: the page paints (a heading in the shell's <main>), its largest
// contentful paint and its long tasks stay under budget, and its reads stay one per
// question. The budgets are set for CI's slower runners — they catch a doubling, not a
// drift (the drift shows in the ui.vitals rows).

test.beforeAll(({ browser }, testInfo) => warmUp(browser, testInfo));

const LCP_BUDGET_MS = 2000;
const LONG_TASK_BUDGET_MS = 1500;
// Every route makes 13 reads besides its own: the shell's health, whoami, the caller's
// namespaces and, for an org or platform admin, the org's namespaces (`namespace.list`),
// the header's grants, task counts and, for an org or platform admin in its own org, the
// org's request alerts (`admin/requests.alerts`), and the sidebar's badges (the review
// counts, two calls since one names at most 20 kinds, the budget, the new clients, whether
// the namespace holds a watched edge, and the Runs badge). The most a route outside
// `ROUTE_CALL_BUDGET` reads is 17 times, four of them its own: Usage and Health read that
// many, and so does Guardrails (the org's and the namespace's extraction rules, the model-call
// switch and the public grants switch). The budget is that ceiling, so one more read on it
// fails here.
const CALL_BUDGET = 17;
// An empty Documents page reads 18 times: it also reads the kinds of file the server takes
// (`knowledge.formats`), which its text names. Its Sources panel open on the Live tab reads
// once more, the live sources. The worker accounts wait for the Sources tab, but the
// panel's list does not: that read draws the header's toggle that closes the panel, with
// its count and marks, and the toggle hides until the list is read.
const ROUTE_CALL_BUDGET: Record<string, number> = {
  "/documents": 18,
  "/library?sources=open&sources_tab=live": 19,
};

// A read a route makes exactly once on load: none means the page did not read what it
// shows, and a second is a duplicate read.
const ONE_READ: Record<string, string> = {
  "/copy-rules": "memory.copy_rule.list",
  "/library?sources=open&sources_tab=live": "live.source.list",
};

// An op a route calls only when its reader asks: a preview is asked for from a rule's
// menu, the past runs are read when their section is opened, and the live sources when
// their tab is shown.
const NOT_ON_LOAD: Record<string, string> = {
  "/copy-rules": "memory.copy_rule.run",
  "/documents": "live.source.list",
};

const ROUTES: Array<[string, string]> = [
  ["Memories", "/memories"],
  ["Clean up", "/clean-up"],
  ["Recall", "/recall"],
  ["Copy rules", "/copy-rules"],
  ["Settings", "/settings"],
  ["Connected accounts", "/settings/connected-accounts"],
  ["Repositories", "/repositories"],
  ["Flow", "/flow"],
  ["Documents", "/documents"],
  ["Library live sources", "/library?sources=open&sources_tab=live"],
  ["Skills", "/skills"],
  ["Conversations", "/conversations"],
  ["Graph", "/graph"],
  ["Namespaces in your org", "/spaces"],
  ["Profile", "/profile"],
  ["Runs", "/runs"],
  ["Runs history", "/runs?runs_tab=history"],
  ["Tasks", "/tasks"],
  ["Review queue", "/admin/review_queue"],
  ["Health", "/admin/health"],
  ["Guardrails", "/admin/guardrails"],
  ["Policies", "/admin/policies"],
  ["Regression suites", "/admin/suites"],
  ["Audit log", "/admin/activity"],
  ["Usage", "/admin/usage"],
  ["Usage: Clients", "/admin/usage?tab=clients"],
  ["Users", "/admin/users"],
];

for (const [name, path] of ROUTES) {
  test(`${name}: paints within budget at 4x CPU with one read per question`, async ({ page }) => {
    await page.addInitScript(() => {
      window.__lcp = 0;
      window.__lt = [];
      try {
        new PerformanceObserver((l) => {
          for (const e of l.getEntries()) window.__lcp = e.startTime;
        }).observe({ type: "largest-contentful-paint", buffered: true });
        new PerformanceObserver((l) => {
          for (const e of l.getEntries()) window.__lt.push(e.duration);
        }).observe({ type: "longtask", buffered: true });
      } catch {
        /* not supported */
      }
    });
    // The Runs route renders rows, projected by the request's fields — a field the page reads but did not ask for fails here.
    const api = await installApi(page, path === "/runs?runs_tab=history" ? { runRows: 12 } : {});
    // A route that crashes still paints its heading (the error boundary's), so the budget listens for the crash itself.
    const crashes: string[] = [];
    page.on("pageerror", (e) => crashes.push(String(e.message).slice(0, 160)));
    page.on("console", (m) => {
      if (m.type() === "error" && /crashed/i.test(m.text())) crashes.push(m.text().slice(0, 160));
    });
    const calls: string[] = [];
    page.on("request", (r) => {
      const u = new URL(r.url());
      if (u.pathname.startsWith("/v1/") && u.pathname !== "/v1/ui.vitals") calls.push(u.pathname.replace("/v1/", ""));
    });
    const cdp = await page.context().newCDPSession(page);
    await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 });
    await page.goto(path, { waitUntil: "domcontentloaded" });
    // The shell's own <main id="main">: the boot screens' sr-only <h1> sits in a bare <main>.
    await expect(page.locator("#main :is(h1, h2)").first()).toBeVisible();
    await page.waitForTimeout(1500);
    const { lcp, lt } = await page.evaluate(() => ({
      lcp: window.__lcp,
      lt: window.__lt.reduce((a, b) => a + b, 0),
    }));
    await cdp.detach();
    test
      .info()
      .annotations.push(
        { type: "lcp_ms", description: String(Math.round(lcp)) },
        { type: "long_task_ms", description: String(Math.round(lt)) },
        { type: "api_calls", description: String(calls.length) },
      );
    expect(crashes, `${name}: the view crashed (${crashes.join(" | ")})`).toEqual([]);
    expect(lcp, `${name}: LCP ${Math.round(lcp)} ms over ${LCP_BUDGET_MS}`).toBeLessThanOrEqual(LCP_BUDGET_MS);
    expect(lt, `${name}: ${Math.round(lt)} ms of long tasks over ${LONG_TASK_BUDGET_MS}`).toBeLessThanOrEqual(
      LONG_TASK_BUDGET_MS,
    );
    const budget = ROUTE_CALL_BUDGET[path] ?? CALL_BUDGET;
    expect(calls.length, `${name}: ${calls.length} reads (${calls.join(", ")}) over ${budget}`).toBeLessThanOrEqual(
      budget,
    );
    const once = ONE_READ[path];
    if (once)
      expect(
        calls.filter((c) => c === once),
        `${name}: ${once} is read once on load (${calls.join(", ")})`,
      ).toHaveLength(1);
    const later = NOT_ON_LOAD[path];
    if (later) {
      expect(calls, `${name}: ${later} is not called on load`).not.toContain(later);
      expect(
        api.audit.filter((body) => body.event_type === later),
        `${name}: the records of ${later} are not read on load`,
      ).toEqual([]);
    }
  });
}

// The Documents page with its Sources open reads once more than the page: the 1 is the
// accounts of the source workers its Sources list names (`knowledge.source.worker_accounts`).
const SOURCES_CALL_BUDGET = ROUTE_CALL_BUDGET["/documents"] + 1;

// A chat source's history import jobs come with its details' one inspect read: the
// Sources list reads nothing for them, and the details read the source once.
test("Documents: a source's history import jobs add no read to the list, and come with its details' one read", async ({
  page,
}) => {
  await installApi(page);
  const sent = await routeArchiveImports(page, ["running", "done_undo_previewed"]);
  const calls: string[] = [];
  page.on("request", (r) => {
    const u = new URL(r.url());
    if (u.pathname.startsWith("/v1/") && u.pathname !== "/v1/ui.vitals") calls.push(u.pathname.replace("/v1/", ""));
  });
  await page.goto("/library?sources=open");
  const row = page.getByRole("button", { name: ARCHIVE_SOURCE, exact: true });
  await expect(row).toBeVisible();
  await page.waitForTimeout(1500);
  expect(calls.length, `${calls.length} reads (${calls.join(", ")}) over ${SOURCES_CALL_BUDGET}`).toBeLessThanOrEqual(
    SOURCES_CALL_BUDGET,
  );
  expect(calls).not.toContain("knowledge.source.inspect");
  const listed = calls.length;
  await row.click();
  await expect(page.getByRole("group", { name: `History import of ${ARCHIVE_SOURCE}` })).toBeVisible();
  await page.waitForTimeout(1000);
  expect(calls.slice(listed).filter((c) => c.startsWith("knowledge.source."))).toEqual(["knowledge.source.inspect"]);
  expect(sent).toEqual([]);
});
