import { describe, expect, it } from "vitest";
import { auditReads, auditReadsPage } from "./audit-reads.js";
import type { LoomClient } from "./client.js";
import type { AuditReadsOutput } from "./generated/ops.js";

function page(ids: string[], next: Record<string, unknown> | null): AuditReadsOutput {
  return {
    rows: ids.map((id) => ({ receipt_id: id }) as AuditReadsOutput["rows"][number]),
    since: "2026-12-01T00:00:00+00:00",
    until: "2026-12-02T00:00:00+00:00",
    next: next ? { op: "audit.reads", arguments: next } : null,
  };
}

/** A client that records each `audit.reads` input and answers the next page. */
function served(pages: AuditReadsOutput[]): { client: LoomClient; sent: unknown[] } {
  const sent: unknown[] = [];
  const client = {
    call: async (name: string, input: unknown) => {
      expect(name).toBe("audit.reads");
      sent.push(input);
      return pages[sent.length - 1];
    },
  } as unknown as LoomClient;
  return { client, sent };
}

describe("auditReads", () => {
  it("follows next across three pages and stops at a page without it", async () => {
    const second = { org: "acme", bot: "desk", limit: 2, cursor: "c2", since: "s", until: "u" };
    const third = { ...second, cursor: "c3" };
    const { client, sent } = served([page(["r1", "r2"], second), page(["r3", "r4"], third), page(["r5"], null)]);
    const seen: string[] = [];
    for await (const row of auditReads(client, { org: "acme", bot: "desk", limit: 2 })) seen.push(row.receipt_id);
    expect(seen).toEqual(["r1", "r2", "r3", "r4", "r5"]);
    expect(sent).toEqual([{ org: "acme", bot: "desk", limit: 2 }, second, third]);
  });

  it("sends no namespace unless given, and the actors as a list", async () => {
    const { client, sent } = served([page([], null)]);
    await auditReadsPage(client, { org: "acme", actor: ["a", "b"] });
    expect(sent).toEqual([{ org: "acme", actor: ["a", "b"] }]);
  });
});
