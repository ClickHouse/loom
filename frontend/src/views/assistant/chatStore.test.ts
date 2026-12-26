import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { useDock } from "../../lib/assistantDock";
import {
  NO_READ_WORDS,
  ask,
  choose,
  endAnnouncement,
  latestStep,
  nextStepWords,
  readSteps,
  refusalReason,
  resetChat,
  retry,
  turnFailure,
  useChat,
  type Turn,
} from "./chatStore";
import { stepsOf } from "../../api/assistantChat";

describe("an answer's completion", () => {
  beforeEach(() => {
    resetChat(null);
    localStorage.setItem("loom_token_v1", "session-token");
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  /** One answer streamed with `events` before `[DONE]`; its turn once it ended. */
  async function answered(...events: object[]) {
    const body = [
      { id: "msg-1", choices: [{ delta: { content: "On Fridays." } }] },
      { object: "loom.citations", id: "msg-1", choices: [], citations: [], support: "none" },
      ...events,
    ]
      .map((e) => `data: ${JSON.stringify(e)}\n\n`)
      .join("");
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(`${body}data: [DONE]\n\n`, { status: 200, headers: { "Content-Type": "text/event-stream" } }),
      ),
    );
    ask("When?", "team");
    await vi.waitFor(() => expect(useChat.getState().answering).toBe(false));
    return useChat.getState().turns.at(-1);
  }

  const done = (completion: object) => ({ object: "loom.done", id: "msg-1", completion });

  it("lands on its turn once the checks passed", async () => {
    const turn = await answered(done({ cost_usd: 0.0123, cost_status: "estimated", duration_ms: 4100, queue_ms: 3 }));
    expect(turn?.state).toBe("done");
    expect(turn?.completion).toEqual({ costUsd: 0.0123, costStatus: "estimated", durationMs: 4100 });
  });

  it("reads a cost with an unknown or missing status as unknown, never $0", async () => {
    for (const completion of [
      { cost_usd: 0, cost_status: "unknown", duration_ms: 900 },
      { cost_usd: 0.5, cost_status: "guessed", duration_ms: 900 },
      { cost_usd: null, cost_status: "reported", duration_ms: 900 },
    ])
      expect((await answered(done(completion)))?.completion).toEqual({
        costUsd: null,
        costStatus: "unknown",
        durationMs: 900,
      });
  });

  it("leaves none from a server that sends none, or one without its time", async () => {
    expect((await answered())?.completion).toBeUndefined();
    expect((await answered(done({ cost_usd: 0.01, cost_status: "reported" })))?.completion).toBeUndefined();
  });
});

describe("a clarification", () => {
  const CHOICES = {
    question: "Which environment do you mean?",
    choices: [
      { label: "Production", value: "How many deploys failed in production last week?" },
      { label: "Staging", value: "How many deploys failed in staging last week?" },
    ],
    recommended: 0,
  };
  const TEXT = "Which environment do you mean?\n\n1. Production (recommended)\n2. Staging";
  let bodies: Array<{ messages: { role: string; content: string }[]; loom?: object }> = [];

  beforeEach(() => {
    resetChat(null);
    bodies = [];
    useDock.setState({ open: true, draft: "" });
    localStorage.setItem("loom_token_v1", "session-token");
    // The first answer asks which environment is meant; each one after answers.
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init: RequestInit) => {
        bodies.push(JSON.parse(String(init.body)));
        const asked = bodies.length === 1;
        const body = [
          { id: "msg-1", choices: [{ delta: { content: asked ? TEXT : "Two failed." } }] },
          {
            object: "loom.citations",
            id: "msg-1",
            choices: [],
            citations: [],
            support: asked ? "none" : "supported",
            ...(asked ? { clarification: CHOICES } : {}),
          },
        ]
          .map((e) => `data: ${JSON.stringify(e)}\n\n`)
          .join("");
        return new Response(`${body}data: [DONE]\n\n`, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }),
    );
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  const ended = () => vi.waitFor(() => expect(useChat.getState().answering).toBe(false));

  it("lands on its turn, with the numbered text kept as the answer the history sends", async () => {
    ask("How many deploys failed last week?", "team");
    await ended();
    const turn = useChat.getState().turns.at(-1);
    expect(turn?.clarification).toEqual(CHOICES);
    expect(turn?.answer).toBe(TEXT);
    // Ended in the open panel as the newest turn: its recommended choice takes the focus.
    expect(useChat.getState().choosing).toBe(turn?.id);
  });

  it("sends a typed question with clarify true and a choice with clarify false", async () => {
    ask("How many deploys failed last week?", "team");
    await ended();
    const turnId = useChat.getState().turns[0].id;
    choose(turnId, CHOICES.choices[1].value, "team");
    await ended();
    expect(bodies.map((b) => b.loom)).toEqual([{ clarify: true }, { clarify: false }]);
    // The choice asks as a new turn, and the history holds the choices the answer offered.
    const turns = useChat.getState().turns;
    expect(turns.map((t) => t.question)).toEqual([
      "How many deploys failed last week?",
      "How many deploys failed in staging last week?",
    ]);
    expect(turns[1].chosen).toBe(true);
    expect(bodies[1].messages.at(-2)).toEqual({ role: "assistant", content: TEXT, speaker: "assistant" });
    // The older turn's choices are spent: choosing again asks nothing.
    choose(turnId, CHOICES.choices[0].value, "team");
    expect(useChat.getState().answering).toBe(false);
    expect(bodies).toHaveLength(2);
  });

  it("moves no focus for a clarification that ended with the panel closed", async () => {
    useDock.setState({ open: false });
    ask("How many deploys failed last week?", "team");
    await ended();
    expect(useChat.getState().turns.at(-1)?.clarification).toEqual(CHOICES);
    expect(useChat.getState().choosing).toBeNull();
  });

  it("asks a turn a choice asked again with clarify false, so it stays answered", async () => {
    ask("How many deploys failed last week?", "team");
    await ended();
    choose(useChat.getState().turns[0].id, CHOICES.choices[1].value, "team");
    await ended();
    retry(useChat.getState().turns[1].id, "team");
    await ended();
    expect(bodies.map((b) => b.loom)).toEqual([{ clarify: true }, { clarify: false }, { clarify: false }]);
    // Asked again in its place, still a chosen turn.
    const turns = useChat.getState().turns;
    expect(turns.map((t) => t.question)).toEqual([
      "How many deploys failed last week?",
      "How many deploys failed in staging last week?",
    ]);
    expect(turns[1].chosen).toBe(true);
  });
});

describe("an answer's steps", () => {
  const wire = [
    {
      op: "knowledge.search",
      ok: true,
      origin: "model_tool",
      duration_ms: 12,
      phase: "searching",
      label: "Searching Wiki",
    },
    { op: "memory.search", text: "Searched memories", ok: true },
    { op: "", ok: true, origin: "host", duration_ms: 0, phase: "answering", label: "Writing the answer" },
  ];
  const turn = (steps: Turn["steps"]): Turn => ({
    id: "t",
    question: "q",
    answer: "",
    state: "answering",
    steps,
    at: 0,
  });

  it("reads each step's label, leaving out a step with none", () => {
    expect(stepsOf({ steps: wire })).toEqual({
      steps: [
        {
          op: "knowledge.search",
          ok: true,
          origin: "model_tool",
          durationMs: 12,
          phase: "searching",
          label: "Searching Wiki",
        },
        { op: "", ok: true, origin: "host", durationMs: 0, phase: "answering", label: "Writing the answer" },
      ],
      cut: false,
      listed: true,
    });
  });

  it("reads a SQL query's statement, and drops one that is not text", () => {
    const query = { op: "insights.query", ok: true, origin: "model_tool", duration_ms: 9, phase: "counting" };
    const statement = "-- doc_set a: {}\nSELECT count() FROM docs_a";
    const read = stepsOf({
      steps: [
        { ...query, label: "Running a SQL query", statement },
        { ...query, label: "Running a SQL query", statement: { sql: "SELECT 1" } },
        { ...query, label: "Running a SQL query", statement: "" },
      ],
    }).steps;
    expect(read.map((s) => s.statement)).toEqual([statement, undefined, undefined]);
    expect(read.slice(1).every((s) => !("statement" in s))).toBe(true);
  });

  it("says the latest label as the working line, and lists the reads without the server's own steps", () => {
    const { steps } = stepsOf({ steps: wire });
    expect(latestStep(turn(steps))).toBe("Writing the answer");
    expect(latestStep(turn([]))).toBeNull();
    expect(readSteps(turn(steps)).map((s) => s.label)).toEqual(["Searching Wiki"]);
  });
});

describe("endAnnouncement", () => {
  it("says the end with the label, or alone with none", () => {
    expect(endAnnouncement({ label: "Couldn't confirm: it gives no sources", allFound: false, saidDone: false })).toBe(
      "The answer is complete. Couldn't confirm: it gives no sources.",
    );
    expect(endAnnouncement({ label: "", allFound: false, saidDone: false })).toBe("The answer is complete.");
  });

  it("says a fully confirmed label with the end when the end was not said yet", () => {
    expect(endAnnouncement({ label: "Checked against what Loom holds", allFound: true, saidDone: false })).toBe(
      "The answer is complete. Checked against what Loom holds.",
    );
  });

  it("after the end was said, says only a label not fully confirmed", () => {
    expect(endAnnouncement({ label: "Couldn't confirm: it gives no sources", allFound: false, saidDone: true })).toBe(
      "Couldn't confirm: it gives no sources.",
    );
    expect(endAnnouncement({ label: "Checked against what Loom holds", allFound: true, saidDone: true })).toBe("");
    expect(endAnnouncement({ label: "", allFound: false, saidDone: true })).toBe("");
  });
});

const failed = (status: number, detail: Record<string, unknown>, requestId = "") =>
  new ApiError({
    status,
    code: String(detail.code ?? ""),
    message: String(detail.message ?? ""),
    detail,
    requestId,
  });

describe("turnFailure", () => {
  it("is Loom's next step with the request id", () => {
    const tool = failed(
      0,
      {
        code: "ASSISTANT_UPSTREAM_FAILED",
        reason: "tool_failed",
        message: "an assistant tool failed or was refused",
        next_step: "A search or the model failed; try again in a minute.",
        retryable: true,
      },
      "r-1",
    );
    expect(turnFailure(tool, false)).toBe("A search or the model failed; try again in a minute. Request id r-1.");
    const subject = failed(
      403,
      {
        code: "AUTH_INSUFFICIENT",
        reason: "subject_refused",
        message: "the person this request acts for is refused",
        next_step: "You don't have access to these sources.",
      },
      "r-2",
    );
    expect(turnFailure(subject, true)).toBe("You don't have access to these sources. Request id r-2.");
  });

  it("is the next step alone when the response carried no request id", () => {
    const detail = {
      code: "ANSWER_ALREADY_STARTED",
      reason: "running",
      next_step: "This question is already being answered; use that answer.",
    };
    expect(turnFailure(failed(409, detail, "r-4"), true)).toBe(
      "This question is already being answered; use that answer. Request id r-4.",
    );
    expect(turnFailure(failed(409, detail), true)).toBe("This question is already being answered; use that answer.");
  });

  it("tells a person without read on the namespace to ask its admins, as a turn line", () => {
    const noRead = failed(
      403,
      {
        code: "AUTH_INSUFFICIENT",
        reason: "no_read",
        message: "the caller cannot read 'team' in 'acme'",
        next_step: "The assistant is misconfigured; the team has been told.",
      },
      "r-3",
    );
    expect(nextStepWords(noRead)).toBe(`${NO_READ_WORDS} Request id r-3.`);
    expect(turnFailure(noRead, true)).toBe(
      "You can't read this namespace; ask one of its admins for access. Request id r-3.",
    );
    expect(refusalReason(noRead)).toBeNull();
  });

  it("says a refused credential ended the session, not that the setup is wrong", () => {
    const expired = failed(
      401,
      {
        code: "AUTH_INVALID",
        message: "token expired",
        next_step: "The assistant is misconfigured; the team has been told.",
      },
      "r-6",
    );
    expired.sessionEnded = true;
    expect(nextStepWords(expired)).toBeNull();
    expect(turnFailure(expired, true)).toBe("Your session ended — sign in again.");
  });

  it("keeps the dashboard's words where Loom sent no next step", () => {
    const older = failed(503, { code: "ASSISTANT_UPSTREAM_FAILED", message: "the model failed" });
    expect(nextStepWords(older)).toBeNull();
    expect(turnFailure(older, true)).toBe(humanizeError(older, { read: true }));
    const ended = new ApiError({ status: 0, code: "STREAM_ENDED", message: "cut", requestId: "r-5" });
    expect(turnFailure(ended, false)).toBe("The answer stopped before it finished. Your question is kept.");
  });
});
