// The chat stream's `loom.citations` event as the dashboard reads it: each citation with
// the display fields of the item it matched, what the answer's searches covered, and what
// its reads covered, as the server sent it or none.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  answerRunOf,
  coverageOf,
  streamAssistantChat,
  submitAnswerFeedback,
  type AnswerScope,
  type Citation,
} from "./assistantChat";
import type { ReadCoverage } from "./knowledge";

/** A chat answer's stream: one server-sent event per item, then `[DONE]`. */
function stream(events: unknown[]): Response {
  const text = [...events.map((e) => JSON.stringify(e)), "[DONE]"].map((d) => `data: ${d}\n\n`).join("");
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(text));
      controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

/** The citations and scope `onCitations` received for a stream holding `event`. */
async function citationsOf(event: Record<string, unknown>): Promise<{ citations: Citation[]; scope: AnswerScope }> {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => stream([{ object: "loom.citations", id: "msg-1", choices: [], support: "none", ...event }])),
  );
  const got: { citations: Citation[]; scope: AnswerScope }[] = [];
  await streamAssistantChat(
    "team",
    [{ role: "user", content: "q" }],
    { onText: () => undefined, onCitations: (citations, _s, _n, _r, scope) => got.push({ citations, scope }) },
    new AbortController().signal,
  );
  expect(got).toHaveLength(1);
  return got[0];
}

beforeEach(() => localStorage.setItem("loom_token_v1", "session-token"));
afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe("the citations event", () => {
  it("reads each citation's display fields and the answer's scope", async () => {
    const { citations, scope } = await citationsOf({
      citations: [
        {
          kind: "doc",
          text: "[doc:kb://a.md]",
          verified: true,
          ref: "kb://a.md",
          title: "Refund policy",
          link: "https://wiki.example.com/p/1",
          date: "2026-03-14T10:00:00Z",
          date_kind: "modified",
          namespace: "team",
        },
      ],
      searched: ["Wiki", "all sources"],
      coverage: {
        complete: false,
        legs: [
          { leg: "memory", state: "searched", hits: 2 },
          { leg: "knowledge", state: "skipped", reason: "fanout_limit" },
        ],
        summary: "",
      },
    });
    expect(citations).toEqual([
      {
        kind: "doc",
        text: "[doc:kb://a.md]",
        verified: true,
        reason: "",
        ref: "kb://a.md",
        anchor: "",
        title: "Refund policy",
        link: "https://wiki.example.com/p/1",
        date: "2026-03-14T10:00:00Z",
        dateKind: "modified",
        namespace: "team",
      },
    ]);
    expect(scope).toEqual({
      searched: ["Wiki", "all sources"],
      coverage: [
        { leg: "memory", state: "searched", reason: "" },
        { leg: "knowledge", state: "skipped", reason: "fanout_limit" },
      ],
      wrappedUp: false,
      notChecked: [],
    });
  });

  it("reads a field of the wrong type as none, drops what is no entry, and keeps at most 50 legs", async () => {
    const legs = Array.from({ length: 60 }, (_, i) => ({ leg: `live:s${i}`, state: "unavailable" }));
    const { citations, scope } = await citationsOf({
      citations: [{ kind: "doc", text: "[doc:a]", verified: true, ref: "a", title: 7, date_kind: "published" }],
      searched: ["Wiki", 3],
      coverage: { complete: false, legs: [{ leg: 1, state: "skipped" }, { leg: "x" }, ...legs], summary: "" },
    });
    expect(citations[0]).toMatchObject({ title: "", dateKind: "" });
    expect(scope.searched).toEqual(["Wiki"]);
    expect(scope.coverage).toHaveLength(50);
    expect(scope.coverage[0]).toEqual({ leg: "live:s0", state: "unavailable", reason: "" });
  });

  it("gives an event from a server before the scope an empty one", async () => {
    const { scope } = await citationsOf({ citations: [] });
    expect(scope).toEqual({ searched: [], coverage: [], wrappedUp: false, notChecked: [] });
  });

  it("reads whether the answer wrapped up and the calls it did not check, each with a label", async () => {
    const { scope } = await citationsOf({
      citations: [],
      wrapped_up: true,
      not_checked: [{ op: "memory.search", label: "Searching memories" }, { op: "knowledge.search" }, "Searching"],
    });
    expect(scope.wrappedUp).toBe(true);
    expect(scope.notChecked).toEqual([{ op: "memory.search", label: "Searching memories" }]);
  });
});

const BEHIND = "Source wiki is behind: its newest changes may be missing.";

/** What `onCitations` heard of the coverage of an answer whose last event carries `coverage`. */
async function heard(coverage: unknown): Promise<ReadCoverage | null | undefined> {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      stream([
        { choices: [{ delta: { content: "It opens at dawn." } }] },
        { object: "loom.citations", citations: [], support: "none", unknown_names: [], coverage },
      ]),
    ),
  );
  let seen: ReadCoverage | null | undefined;
  await streamAssistantChat(
    "team",
    [{ role: "user", content: "When does it open?" }],
    { onText: () => undefined, onCitations: (_c, _s, _u, _r, _scope, coverage) => (seen = coverage) },
    new AbortController().signal,
  );
  return seen;
}

describe("an answer's coverage", () => {
  // Fails when the block's sentence or completeness is changed on its way to the page.
  it("is read from the citations event as the server sent it", async () => {
    expect(await heard({ complete: false, summary: BEHIND, legs: [], sources: [] })).toEqual({
      complete: false,
      summary: BEHIND,
    });
    expect(await heard({ complete: true, summary: "Every source read is current." })).toEqual({
      complete: true,
      summary: "Every source read is current.",
    });
  });

  // Fails when a server that sends none, or a block this dashboard cannot read, is taken
  // for a complete answer or an incomplete one.
  it("is null when the event holds none it can read", async () => {
    expect(await heard(undefined)).toBeNull();
    expect(await heard(null)).toBeNull();
    expect(coverageOf({ complete: "no", summary: BEHIND })).toBeNull();
    expect(coverageOf({ complete: false })).toBeNull();
    expect(coverageOf([])).toBeNull();
  });
});

const RUN = `assistant-${"0".repeat(32)}`;

describe("submitAnswerFeedback", () => {
  // Fails when the label goes to another op or path, or when the body loses or renames a
  // field: the server serves an unknown field and names it in `ignored_args`, so a misspelt
  // note would read as stored.
  it("posts the run, the label and the note to the op", async () => {
    const answer = { run_id: RUN, label: "wrong", labeler_kind: "person", recorded_at: "2026-01-01T00:00:00" };
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(answer));
    vi.stubGlobal("fetch", fetchMock);
    const got = await submitAnswerFeedback({ org: "acme", run_id: RUN, label: "wrong", note: "the cutoff moved" });
    expect(got).toEqual(answer);
    const [[url, init]] = fetchMock.mock.calls;
    expect(url.split("/v1/")[1]).toBe("assistant.feedback.submit");
    expect(init?.method).toBe("POST");
    const { consumer: _every, ...body } = JSON.parse(String(init?.body));
    expect(body).toEqual({ org: "acme", run_id: RUN, label: "wrong", note: "the cutoff moved" });
  });
});

describe("answerRunOf", () => {
  it("reads the run id and whether the run takes a label from the answer's last event", () => {
    const last = { object: "loom.citations", id: RUN, feedback_recorded: true, feedback_note_chars: 2000 };
    expect(answerRunOf(last)).toEqual({ run_id: RUN, feedback_recorded: true, feedback_note_chars: 2000 });
  });

  // A server that predates labels sends neither field: absent, never read as false or 0.
  it("leaves out a field the event does not carry, or carries in another shape", () => {
    expect(answerRunOf({ id: RUN })).toEqual({ run_id: RUN });
    expect(answerRunOf({ id: RUN, feedback_recorded: "yes", feedback_note_chars: -1 })).toEqual({ run_id: RUN });
    expect(answerRunOf({ id: "" })).toBeNull();
    expect(answerRunOf({ feedback_recorded: true })).toBeNull();
  });
});
