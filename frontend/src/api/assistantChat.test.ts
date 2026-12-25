import { afterEach, describe, expect, it, vi } from "vitest";
import { type Citation, streamAssistantChat, submitAnswerFeedback } from "./assistantChat";

const RUN = `assistant-${"0".repeat(32)}`;

afterEach(() => {
  vi.unstubAllGlobals();
});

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

describe("streamAssistantChat", () => {
  const event = (data: object) => `data: ${JSON.stringify(data)}\n\n`;
  const QUOTE = "Invoices go out on the first weekday of the month.";

  it("voids the text on a correction turn and reads each citation's quote", async () => {
    const stream = [
      event({ id: "msg-1", choices: [{ delta: { content: "Invoices go out daily." } }] }),
      event({ object: "loom.text_retry", id: "msg-1", choices: [] }),
      event({ id: "msg-1", choices: [{ delta: { content: "On the first weekday." } }] }),
      event({
        object: "loom.citations",
        id: "msg-1",
        citations: [
          { kind: "doc", text: `[doc:billing.md | "${QUOTE}"]`, verified: true, ref: "billing.md", quote: QUOTE },
          { kind: "memory", text: "[memory:billing/day@v2]", verified: true, ref: "billing/day", quote: "" },
        ],
        support: "supported",
      }),
      "data: [DONE]\n\n",
    ].join("");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } })),
    );
    const seen: string[] = [];
    let cited: Citation[] = [];
    await streamAssistantChat(
      "team",
      [{ role: "user", content: "When do invoices go out?" }],
      {
        onText: (t) => seen.push(t),
        onTextRetry: () => seen.push("<retry>"),
        onCitations: (c) => {
          cited = c;
        },
      },
      new AbortController().signal,
    );
    expect(seen).toEqual(["Invoices go out daily.", "<retry>", "On the first weekday."]);
    expect(cited.map((c) => c.quote)).toEqual([QUOTE, undefined]);
  });
});
