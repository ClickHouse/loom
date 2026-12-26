// The dashboard and the chat app show the same abstention lines for the same answer: the
// chat app's abstention answer (chat_app/tests/fixtures/answers/abstention.json) is read
// through the dashboard's stream reader, and its Sources block lists exactly the lines of
// the shared `parity` case. The chat app's half is chat_app/tests/test_surface_parity_abstention.py.
// Both files are absent from a frontend-only checkout, which skips this.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type AnswerScope, type Support, streamAssistantChat } from "../../api/assistantChat";
import { cleanup, render, screen } from "../../test/rtl";
import { repositoryText } from "../../test/opNames";
import { Sources } from "./Sources";

type Lines = { searched: string | null; not_searched: string[] };

const answerText = await repositoryText("chat_app", "tests/fixtures/answers/abstention.json");
const casesText = await repositoryText("tests/fixtures", "abstention_lines.json");

/** The recorded answer as a server-sent stream: each event's data, `[DONE]` as it came. */
function stream(events: unknown[]): Response {
  const text = events.map((e) => `data: ${e === "[DONE]" ? e : JSON.stringify(e)}\n\n`).join("");
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(text));
      controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

beforeEach(() => localStorage.setItem("loom_token_v1", "session-token"));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe("the chat app's abstention answer in the dashboard", () => {
  it.skipIf(answerText === null || casesText === null)("lists exactly the parity case's lines", async () => {
    if (answerText === null || casesText === null) return;
    const parity = (JSON.parse(casesText) as { cases: { id: string; lines: Lines }[] }).cases.find(
      (c) => c.id === "parity",
    );
    if (!parity) throw new Error("the shared cases have no parity case");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => stream(JSON.parse(answerText) as unknown[])),
    );
    const got: { support: Support; scope: AnswerScope }[] = [];
    await streamAssistantChat(
      "acme-handbook",
      [{ role: "user", content: "q" }],
      { onText: () => undefined, onCitations: (_c, support, _n, _r, scope) => got.push({ support, scope }) },
      new AbortController().signal,
    );
    expect(got).toHaveLength(1);
    const [{ support, scope }] = got;
    render(<Sources citations={[]} support={support} scope={scope} answer={1} />);
    const lines = [...screen.getByTestId("assistant-abstention").children].map((p) => p.textContent);
    expect(lines).toEqual([parity.lines.searched, ...parity.lines.not_searched]);
  });
});
