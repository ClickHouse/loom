import type { Page } from "@playwright/test";
import { isRecord, NAMESPACE } from "./fixtures";

// The run-coordination answers the dashboard reads, played over `installApi`: call
// `installCoordination` after it. Playwright runs the most recently registered matching
// route first, so these answer before the generic switch without editing it.

export interface CoordinationScenario {
  /** `run.get` by run id: what each answer carries over a found run (a `run` row of its
   *  own included). An id not named answers `found: false`, as for a run that is not there. */
  runDetails?: Record<string, Record<string, unknown>>;
  /** The question tasks (`questionTask`) of each namespace's question inboxes. `task.list`,
   *  `task.get`, `task.counts`, `inbox.list`, `question.answer` and `task.cancel` answer from
   *  them, as the server does: a list applies `statuses`, `newest_first`, `for_me` and
   *  `limit`; an answer or a dismissal closes the question. Another inbox's call falls back to
   *  `installApi`. Mutable: a test may push a question after the page loaded. */
  questions?: QuestionSeed[];
  /** `decision.precedents`' answer. */
  precedents?: Record<string, unknown>[];
  /** `task.counts`' per-inbox rows for the selected namespace, beside the questions. */
  taskCounts?: Record<string, unknown>[];
  /** The viewer's actor, which `for_me` and `task.counts` match `addressed_to` against. */
  viewer?: string;
}

export interface QuestionSeed {
  namespace: string;
  task: Record<string, unknown>;
}

/** The request bodies each op was sent, by op name, for assertions. */
export type CoordinationCalls = Record<string, Record<string, unknown>[]>;

/** The run.get answer that holds no run (RunGetOutput in server/tasks/api/models_run.py). */
const NO_RUN = {
  found: false,
  run: null,
  recalled: -1,
  recalled_keys: [],
  memories_written: [],
  observations: 0,
  turns: 0,
  unpriced_turns: 0,
  cost_usd: 0,
  elapsed_seconds: 0,
  over_budget: [],
};

export async function installCoordination(page: Page, scenario: CoordinationScenario): Promise<CoordinationCalls> {
  const calls: CoordinationCalls = {};
  const record = (op: string, body: Record<string, unknown>) => {
    (calls[op] ??= []).push(body);
  };
  const bodyOf = (raw: unknown): Record<string, unknown> => (isRecord(raw) ? raw : {});
  const { runDetails, questions } = scenario;
  if (questions) await routeQuestions(page, scenario, questions, record);
  if (runDetails) {
    await page.route("**/v1/run.get", async (route) => {
      const body = bodyOf(route.request().postDataJSON());
      record("run.get", body);
      const extras = runDetails[String(body.run_id ?? "")];
      await route.fulfill({ json: extras ? { ...NO_RUN, found: true, recalled: 0, ...extras } : NO_RUN });
    });
  }
  return calls;
}

const isQuestionInbox = (inbox: unknown) => typeof inbox === "string" && inbox.startsWith("questions-");

/** A question task (TaskRow of kind `question`) with its brief, open unless `extra` says. */
export function questionTask(
  id: string,
  inbox: string,
  createdAt: string,
  extra: Record<string, unknown> = {},
  brief: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    task_id: id,
    org: "dev",
    namespace: inbox.replace(/^questions-/, ""),
    inbox,
    kind: "question",
    priority: 2,
    status: "blocked",
    reason: "",
    blocked_on: "human",
    not_before: null,
    resume_at: null,
    deadline: null,
    defer_count: 0,
    title: `Question ${id}`,
    from_agent: "importer",
    from_subject: "sa:importer",
    owner: "",
    lease_until: null,
    parent_task_id: null,
    disclosure: "internal",
    created_at: createdAt,
    updated_at: createdAt,
    version: 1,
    origin: "",
    attempt: 0,
    fence: 0,
    last_actor: "",
    outcome: {},
    q_addressed_to: String(brief.addressed_to ?? ""),
    q_run_id: "",
    q_run_namespace: "",
    brief: {
      v: 1,
      question: `Which retry policy should ${id} use?`,
      context: "",
      options: [
        { id: "a", label: "Three tries", why: "Fails fast" },
        { id: "b", label: "Five tries", why: "Rides out a slow replica" },
      ],
      recommended: "a",
      recommended_reason: "The replica recovers within a minute.",
      links: { files: [], pr_number: 0, urls: [] },
      run_id: "",
      run_namespace: "",
      addressed_to: "",
      asked_via: "mcp",
      ...brief,
    },
    ...extra,
  };
}

/** A question inbox, registered by the namespace's first question. */
function questionInbox(inbox: string, namespace: string): Record<string, unknown> {
  return {
    org: "dev",
    inbox,
    owner_agent: "loom",
    owner_namespace: namespace,
    description: "",
    posters: [],
    accept_disclosure: ["internal"],
    default_lease_seconds: 1800,
    max_attempts: 3,
    max_defers: 5,
    triage_escalate_after_seconds: 14400,
    webhook_url: "",
    created_by: "",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    version: 1,
  };
}

/** The routes a question inbox answers from `questions` (CoordinationScenario.questions). */
async function routeQuestions(
  page: Page,
  scenario: CoordinationScenario,
  questions: QuestionSeed[],
  record: (op: string, body: Record<string, unknown>) => void,
): Promise<void> {
  const viewer = scenario.viewer ?? "human:e2e@example.com";
  const bodyOf = (raw: unknown): Record<string, unknown> => (isRecord(raw) ? raw : {});
  const forViewer = (t: Record<string, unknown>) => {
    const to = String(t.q_addressed_to ?? "");
    return to === "" || to === viewer;
  };
  const inNamespace = (ns: unknown) => questions.filter((q) => q.namespace === ns).map((q) => q.task);
  const byId = (id: unknown) => questions.find((q) => q.task.task_id === id)?.task;
  const close = (t: Record<string, unknown>, extra: Record<string, unknown>) => Object.assign(t, extra);

  await page.route("**/v1/task.list", async (route) => {
    const body = bodyOf(route.request().postDataJSON());
    if (!isQuestionInbox(body.inbox)) return route.fallback();
    record("task.list", body);
    const statuses = Array.isArray(body.statuses) ? body.statuses.map(String) : [];
    let rows = inNamespace(body.namespace).filter((t) => t.inbox === body.inbox);
    if (statuses.length > 0) rows = rows.filter((t) => statuses.includes(String(t.status)));
    if (body.for_me === true) rows = rows.filter(forViewer);
    rows = [...rows].sort((a, b) =>
      body.newest_first === true
        ? String(b.created_at).localeCompare(String(a.created_at))
        : String(a.created_at).localeCompare(String(b.created_at)),
    );
    const limit = Number(body.limit ?? 200);
    await route.fulfill({ json: { tasks: rows.slice(0, limit), truncated: rows.length > limit } });
  });
  // A namespace with questions holds its question inboxes alone.
  await page.route("**/v1/inbox.list", async (route) => {
    const body = bodyOf(route.request().postDataJSON());
    const names = [...new Set(inNamespace(body.namespace).map((t) => String(t.inbox)))];
    if (names.length === 0) return route.fallback();
    await route.fulfill({ json: { inboxes: names.map((inbox) => questionInbox(inbox, String(body.namespace))) } });
  });
  await page.route("**/v1/task.counts", async (route) => {
    const body = bodyOf(route.request().postDataJSON());
    record("task.counts", body);
    const base = { counts: body.namespace === NAMESPACE ? (scenario.taskCounts ?? []) : [] };
    const asked = Array.isArray(body.question_namespaces) ? body.question_namespaces.map(String) : [];
    const rows: Record<string, unknown>[] = [];
    for (const ns of asked)
      for (const t of inNamespace(ns).filter((q) => q.status === "blocked")) {
        const forMe = forViewer(t);
        const row = rows.find((r) => r.namespace === ns && r.inbox === t.inbox && r.for_me === forMe);
        if (row) {
          row.n = Number(row.n) + 1;
          if (String(t.created_at) < String(row.oldest)) row.oldest = t.created_at;
        } else rows.push({ namespace: ns, inbox: t.inbox, for_me: forMe, n: 1, oldest: t.created_at });
      }
    await route.fulfill({ json: { ...base, questions: rows, question_namespaces_read: asked } });
  });
  await page.route("**/v1/task.get", async (route) => {
    const body = bodyOf(route.request().postDataJSON());
    const t = byId(body.task_id);
    if (!t) return route.fallback();
    record("task.get", body);
    await route.fulfill({ json: { found: true, task: t } });
  });
  await page.route("**/v1/task.history", async (route) => {
    const body = bodyOf(route.request().postDataJSON());
    if (!byId(body.task_id)) return route.fallback();
    await route.fulfill({ json: { found: true, events: [] } });
  });
  await page.route("**/v1/question.answer", async (route) => {
    const body = bodyOf(route.request().postDataJSON());
    record("question.answer", body);
    const t = byId(body.question_id);
    if (!t) return route.fulfill({ status: 404, json: { detail: { code: "RESOURCE_NOT_FOUND", message: "" } } });
    const brief = bodyOf(t.brief);
    const choice = body.choice === "recommended" ? String(brief.recommended) : String(body.choice);
    const options = Array.isArray(brief.options) ? brief.options.filter(isRecord) : [];
    const label = String(options.find((o) => o.id === choice)?.label ?? "Other");
    close(t, { status: "done", outcome: { choice, answered_via: "dashboard" } });
    await route.fulfill({
      json: {
        question_id: t.task_id,
        status: "answered",
        answer: { choice, label, text: "", note: "", answered_by: viewer, answered_via: "dashboard" },
        next: "",
      },
    });
  });
  await page.route("**/v1/task.cancel", async (route) => {
    const body = bodyOf(route.request().postDataJSON());
    const t = byId(body.task_id);
    if (!t) return route.fallback();
    record("task.cancel", body);
    close(t, { status: "cancelled", reason: String(body.reason ?? "") });
    await route.fulfill({ json: { task: t, seq: 2 } });
  });
  await page.route("**/v1/decision.precedents", async (route) => {
    record("decision.precedents", bodyOf(route.request().postDataJSON()));
    await route.fulfill({ json: { precedents: scenario.precedents ?? [] } });
  });
  await page.route("**/v1/decision.chain", async (route) => {
    await route.fulfill({ json: { seed_decision: null, chain: [] } });
  });
}

/** A closed run (RunRow) with every field the replay reads. */
function runRow(runId: string, now: number): Record<string, unknown> {
  const at = (minutesAgo: number) => new Date(now - minutesAgo * 60_000).toISOString();
  return {
    run_id: runId,
    agent: "claude-code",
    user_id: "-",
    session_id: "s-detail",
    goal: "Rename Invoice.total to amount",
    user_request: "",
    expected_outcome: "",
    environment: "claude-code",
    model: "claude-sonnet-5",
    consumer: "",
    status: "completed",
    started_at: at(90),
    completed_at: at(5),
    duration_ms: 85 * 60_000,
    final_response: "",
    confidence: 0,
    memories_used: [],
    memories_written: [],
    metadata: {},
    budget_usd: 0,
    budget_seconds: 0,
    grade: "",
    grade_source: "",
    grade_reason: "",
    graded_at: "",
    namespace: NAMESPACE,
  };
}

/** The run detail of one closed coding run: a summary, two checks, a requirement no passing
 *  check covers, one commit linked to a merged PR and one pending while PR history is off,
 *  intents that have expired, a decision asked in the session and a question an earlier
 *  decision settled. */
export function runDetailSeed(now: number, runId = "cc-detail"): Record<string, unknown> {
  const at = (minutesAgo: number) => new Date(now - minutesAgo * 60_000).toISOString();
  const repo = "0123456789";
  return {
    run: runRow(runId, now),
    own: true,
    state: {
      state: "completed",
      reason: "completed",
      state_since: at(5),
      repo: "acme/api",
      repo_id: repo,
      branch: "feat/invoice-rename",
      head_sha: "",
      base_commit: "",
      task_id: "",
      turn_open: false,
      waiting: "",
      waiting_since: "",
      live_signal_at: at(89),
      last_activity_at: at(5),
      doing: "",
      last_action: "",
      presence: "off",
      client: "claude-code",
      actor: "human:e2e@example.com",
    },
    summary: { done: "Renamed Invoice.total to amount across billing.", dropped: ["Rounding each line"] },
    requirements: [
      { id: "R1", text: "Totals keep two decimals", covered: true },
      { id: "R2", text: "Refunds keep the tax line", covered: false },
    ],
    checks: [
      { name: "pytest", latest: "pass", streak: 2, failures: 1, last_ran_at: at(10), requirements: ["R1"] },
      { name: "ruff", latest: "fail", streak: 1, failures: 1, last_ran_at: at(12) },
    ],
    check_runs: [
      {
        check_id: "c-2",
        name: "pytest",
        command: "pytest tests/billing",
        result: "pass",
        summary: "124 passed",
        requirement: "R1",
        source: "hook",
        subagent: "",
        ran_at: at(10),
        duration_ms: 4200,
        actor: "human:e2e@example.com",
      },
      {
        check_id: "c-1",
        name: "ruff",
        command: "ruff check billing",
        result: "fail",
        summary: "2 errors",
        requirement: "",
        source: "hook",
        subagent: "",
        ran_at: at(12),
        duration_ms: 300,
        actor: "human:e2e@example.com",
      },
    ],
    code: {
      prs: [
        {
          repo_id: repo,
          pr_number: 812,
          source: "explicit",
          merged: true,
          merged_at: at(30),
          merge_sha: "f".repeat(40),
        },
      ],
      commits: [
        {
          sha: "a".repeat(40),
          repo_id: repo,
          branch: "feat/invoice-rename",
          subject: "Rename the total",
          committed_at: at(60),
          pr_number: 812,
          state: "linked",
          source: "branch",
          merged: true,
          merged_at: at(30),
        },
        {
          sha: "b".repeat(40),
          repo_id: repo,
          branch: "feat/invoice-rename",
          subject: "Keep the old name readable",
          committed_at: at(20),
          pr_number: 0,
          state: "pending",
          source: "",
          merged: false,
          merged_at: "",
        },
      ],
      pending: [{ sha: "b".repeat(40), repo_id: repo, cause: "pr_history_off" }],
    },
    intents: [],
    intents_expired: true,
    decisions: [
      {
        memory_key: "decision/invoice-name",
        namespace: NAMESPACE,
        category: "",
        scenario: "What to call the invoice total",
        reasoning: "",
        outcome: "Call it amount",
        alternatives: ["Keep total"],
        decision_maker: "human:e2e@example.com",
        run_id: runId,
        made_at: at(70),
        answered_via: "in_session",
        addressed_to: "human:e2e@example.com",
      },
    ],
    questions: [
      {
        question_id: "q-settled",
        title: "Round per line or per total?",
        status: "settled_by_precedent",
        inbox: `questions-${NAMESPACE}`,
        inbox_namespace: NAMESPACE,
        addressed_to: "",
        asked_at: at(40),
        deadline: "",
        answer: {
          choice: "total",
          label: "Round the total",
          text: "",
          note: "",
          answered_by: "human:e2e@example.com",
          answered_via: "dashboard",
          answered_at: at(400),
          decision_key: "decision/rounding",
          decision_namespace: NAMESPACE,
          decision_record_id: "r-1",
        },
      },
    ],
  };
}
