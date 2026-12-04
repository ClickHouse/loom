import { afterEach, describe, expect, it, vi } from "vitest";
import { approveWorkerProfile, PREVIEW_CALL_MS, previewWorkerSource } from "./sourceWorkers";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const SETUP = {
  name: "notes",
  worker_id: "0f8b2c4e-1a2b-4c3d-8e9f-0123456789ab",
  profile_digest: "a".repeat(64),
  connection_id: "11111111-2222-4333-8444-555555555555",
  mode: "live" as const,
  team_access: false,
  selection: [{ type: "resource" as const, id: "doc-1" }],
};

describe("source worker client", () => {
  it("sends the approval's generation as exact text", async () => {
    const fetch = vi.fn(async () => Response.json({ status: "ok", approval_generation: "9007199254740993" }));
    vi.stubGlobal("fetch", fetch);
    await approveWorkerProfile(
      { org: "o", namespace: "n" },
      { worker_id: SETUP.worker_id, profile_digest: SETUP.profile_digest },
      { modes: ["live"], team_access: false },
      "9007199254740992",
    );
    const body = JSON.parse(String((fetch.mock.calls[0] as unknown as [string, RequestInit])[1].body));
    expect(body.expected_generation).toBe("9007199254740992");
  });

  it("bounds the preview by its own five minutes, not the 60 s default, and a cancel aborts it", async () => {
    vi.useFakeTimers();
    let sent: AbortSignal | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_path: string, init: RequestInit) =>
          new Promise((_resolve, reject) => {
            sent = init.signal ?? undefined;
            sent?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
          }),
      ),
    );
    const cancel = new AbortController();
    const running = previewWorkerSource({ org: "o", namespace: "n" }, SETUP, { signal: cancel.signal });
    running.catch(() => {});
    await vi.advanceTimersByTimeAsync(60_000);
    expect(sent?.aborted).toBe(false);
    cancel.abort();
    await expect(running).rejects.toThrow();
    expect(sent?.aborted).toBe(true);

    const timed = previewWorkerSource({ org: "o", namespace: "n" }, SETUP);
    timed.catch(() => {});
    await vi.advanceTimersByTimeAsync(PREVIEW_CALL_MS - 1);
    expect(sent?.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(sent?.aborted).toBe(true);
  });
});
