import { afterEach, describe, expect, it, vi } from "vitest";
import { listConflicts, nextConflictCursor } from "./conflicts";

const SCOPE = { org: "acme", namespace: "team" };

/** The body of each `conflicts.list` call made while `calls` runs, in order, without the
 *  `consumer` every dashboard call names. */
async function sent(calls: () => Promise<unknown>): Promise<Record<string, unknown>[]> {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ rows: [] }));
  vi.stubGlobal("fetch", fetchMock);
  await calls();
  return fetchMock.mock.calls.map(([, init]) => {
    const { consumer: _every, ...body } = JSON.parse(String(init?.body));
    return body;
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("conflict pages", () => {
  // Rows the entity pass re-emits share a version: a page cut inside it goes on after its
  // last row only with the row cursor. Fails when the next page is asked with the version
  // alone.
  it("asks the next page with the version as text and the row cursor the page answered", async () => {
    const page = { rows: [], next_before_version: 1780000000000000000, next_version_cursor: "1780000000000000050" };
    const cursor = nextConflictCursor({ ...page, next_row_cursor: "WyJ0ZWFtIl0=" });
    expect(cursor).toEqual({ before_version: "1780000000000000050", row_cursor: "WyJ0ZWFtIl0=" });
    expect(await sent(() => listConflicts(SCOPE, { limit: 20, ...cursor }))).toEqual([
      { ...SCOPE, limit: 20, before_version: "1780000000000000050", row_cursor: "WyJ0ZWFtIl0=" },
    ]);
  });

  it("pages by version alone after a server that answers no row cursor, and stops after the last page", () => {
    expect(nextConflictCursor({ rows: [], next_before_version: 30 })).toEqual({ before_version: 30 });
    expect(nextConflictCursor({ rows: [], next_before_version: null, next_row_cursor: null })).toBeNull();
  });
});
