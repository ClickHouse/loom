import { afterEach, describe, expect, it, vi } from "vitest";
import { memoryRead, receiptOf } from "../test/session";
import { sessionReceipt } from "./session";

// The receipt client: what it sends, and that its pages are one receipt.

const ASKED = { org: "acme", session_id: "sess-1", since_hours: 720 };
const page = (from: number, n: number, next_cursor: string) =>
  receiptOf(
    Array.from({ length: n }, (_, i) => memoryRead({ request_id: `req-${from + i}` })),
    { next_cursor },
  );

function stubPages(...answers: Response[]) {
  const fetchMock = vi.fn(
    async (_url: string, _init?: RequestInit) => answers.shift() ?? new Response("", { status: 500 }),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

afterEach(() => vi.unstubAllGlobals());

describe("a session's receipt", () => {
  it("1,001 reads over two pages are one receipt", async () => {
    const fetchMock = stubPages(json(page(0, 1000, "c2")), json(page(1000, 1, "")));
    const receipt = await sessionReceipt(ASKED);
    expect(receipt.reads?.map((r) => r.request_id)).toEqual(Array.from({ length: 1001 }, (_, i) => `req-${i}`));
    expect(receipt.next_cursor).toBe("");
    const sent = fetchMock.mock.calls.map(([url, init]) => {
      const { consumer: _, ...body } = JSON.parse(String(init?.body)) as Record<string, unknown>;
      return [new URL(String(url), "http://loom").pathname, body];
    });
    expect(sent).toEqual([
      ["/v1/session.receipt", { ...ASKED, limit: 1000, cursor: "" }],
      ["/v1/session.receipt", { ...ASKED, limit: 1000, cursor: "c2" }],
    ]);
  });

  it("a failed page fails the half", async () => {
    stubPages(json(page(0, 1000, "c2")), json({ error: { code: "INTERNAL", message: "boom" } }, 400));
    await expect(sessionReceipt(ASKED)).rejects.toThrow();
    // A page that answers without its reads leaves a list with a hole: none is shown or counted.
    stubPages(json(page(0, 1000, "c2")), json({ ...page(0, 0, ""), reads: null }));
    expect(await sessionReceipt(ASKED)).toMatchObject({ reads: null, totals: null });
  });

  it("stops at five pages", async () => {
    const fetchMock = stubPages(...Array.from({ length: 6 }, (_, i) => json(page(i, 1, `c${i}`))));
    expect((await sessionReceipt(ASKED)).reads).toHaveLength(5);
    expect(fetchMock).toHaveBeenCalledTimes(5);
  });
});
