import { afterEach, describe, expect, it, vi } from "vitest";
import { completionOf, submitAnswerFeedback } from "./assistantChat";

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

describe("completionOf", () => {
  it("reads the run id and whether the run takes a label from the answer's last event", () => {
    const last = { object: "loom.citations", id: RUN, feedback_recorded: true, feedback_note_chars: 2000 };
    expect(completionOf(last)).toEqual({ run_id: RUN, feedback_recorded: true, feedback_note_chars: 2000 });
  });

  // A server that predates labels sends neither field: absent, never read as false or 0.
  it("leaves out a field the event does not carry, or carries in another shape", () => {
    expect(completionOf({ id: RUN })).toEqual({ run_id: RUN });
    expect(completionOf({ id: RUN, feedback_recorded: "yes", feedback_note_chars: -1 })).toEqual({ run_id: RUN });
    expect(completionOf({ id: "" })).toBeNull();
    expect(completionOf({ feedback_recorded: true })).toBeNull();
  });
});
