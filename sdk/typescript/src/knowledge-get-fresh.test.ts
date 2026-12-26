import { describe, expect, it } from "vitest";
import { LoomClient } from "./client.js";
import { NotAppliedError } from "./errors.js";
import { Transport } from "./transport.js";

function client(answer: unknown) {
  const sent: Array<Record<string, unknown>> = [];
  const fetch = async (_url: string, init: RequestInit) => {
    sent.push(JSON.parse(init.body as string));
    return new Response(JSON.stringify(answer), { status: 200 });
  };
  const c = new LoomClient(new Transport({ baseUrl: "http://x", fetch, retry: { maxAttempts: 1 } }));
  return { c, sent };
}

const ITEM = { found: true, source_uri: "a.md", namespace: "n", deferred: false, content: "A" };

describe("knowledge.get with fresh", () => {
  it("sends fresh beside the items and returns each item's fresh read", async () => {
    const live = { read_at: "2026-03-01T12:00:00Z", changed: true, state: "present" };
    const { c, sent } = client({ found: true, source_uri: "", items: [{ ...ITEM, fresh: live }] });
    const out = await c.knowledge.get({ org: "o", namespace: "n", items: [{ source_uri: "a.md" }], fresh: true });
    expect(sent).toEqual([{ org: "o", namespace: "n", items: [{ source_uri: "a.md" }], fresh: true }]);
    expect(out.items?.[0].fresh?.changed).toBe(true);
  });

  it("throws NotAppliedError when a server a release behind ignores fresh", async () => {
    const { c } = client({ found: true, source_uri: "", items: [ITEM], ignored_args: ["fresh"] });
    const err = await c.knowledge
      .get({ org: "o", namespace: "n", items: [{ source_uri: "a.md" }], fresh: true })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect((err as NotAppliedError).fields).toEqual(["fresh"]);
  });
});
