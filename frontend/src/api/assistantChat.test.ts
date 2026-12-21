// The chat stream's `loom.citations` event as the dashboard reads it: each citation with
// the display fields of the item it matched, and what the answer's searches covered.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type AnswerScope, type Citation, streamAssistantChat } from "./assistantChat";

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
    expect(scope).toEqual({ searched: [], coverage: [] });
  });
});
