import { afterEach, describe, expect, it, vi } from "vitest";
import { foldReports, getReport, listReports, type ReportFilters, submitReport, updateReport } from "./reports";

// The server serves a field it does not know and names it in `ignored_args`, so a misspelt
// filter would read as an answer: each body is compared whole.

const SCOPE = { org: "acme", namespace: "team" };

/** The op and body of each call made while `calls` runs, in order, without the `consumer`
 *  every dashboard call names. */
async function sent(calls: () => Promise<unknown>): Promise<Array<[string, Record<string, unknown>]>> {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
  vi.stubGlobal("fetch", fetchMock);
  await calls();
  return fetchMock.mock.calls.map(([url, init]) => {
    const { consumer: _every, ...body } = JSON.parse(String(init?.body));
    return [url.split("/v1/")[1], body];
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the report clients", () => {
  // Fails when `assigned_to_me` or `filed_by_me` is sent as false or not sent when asked
  // for, when an item filter is sent empty, or when the list names a person or a target
  // kind: the server folds the token onto the person.
  it("lists with the filters asked for and names no person", async () => {
    expect(
      await sent(async () => {
        await listReports(SCOPE, { states: ["open", "taken"], kinds: [], limit: 200 });
        await listReports(SCOPE, {
          states: [],
          kinds: ["missing"],
          targetKey: "refund-window",
          assignedToMe: true,
          limit: 200,
        });
        await listReports(SCOPE, {
          states: [],
          kinds: [],
          targetKey: "",
          assignedToMe: false,
          filedByMe: false,
          limit: 50,
        });
        await listReports(SCOPE, { states: [], kinds: [], filedByMe: true, limit: 200 });
      }),
    ).toEqual([
      ["knowledge.reports.list", { ...SCOPE, states: ["open", "taken"], kinds: [], limit: 200 }],
      [
        "knowledge.reports.list",
        {
          ...SCOPE,
          states: [],
          kinds: ["missing"],
          limit: 200,
          target_key: "refund-window",
          assigned_to_me: true,
        },
      ],
      ["knowledge.reports.list", { ...SCOPE, states: [], kinds: [], limit: 50 }],
      ["knowledge.reports.list", { ...SCOPE, states: [], kinds: [], limit: 200, filed_by_me: true }],
    ]);
  });

  // Fails when the fold is sent a filter the list is not, or drops one: its counts would
  // then be of other reports than the list it opens.
  it("foldReports and listReports send the same filters", async () => {
    const asked: ReportFilters[] = [
      { states: ["open", "taken"], kinds: [], limit: 200 },
      {
        states: [],
        kinds: ["missing", "outdated"],
        targetKind: "memory",
        targetKey: "refund-window",
        targetVersion: "1765432109876543211",
        assignedToMe: true,
        filedByMe: true,
        limit: 200,
      },
      { states: [], kinds: [], filedByMe: false, limit: 200 },
    ];
    const lists = await sent(async () => {
      for (const filters of asked) await listReports(SCOPE, filters);
    });
    const folds = await sent(async () => {
      for (const filters of asked) await foldReports(SCOPE, filters);
    });
    expect(folds).toEqual(lists.map(([op, body]) => [op, { ...body, group_by: ["target"] }]));
    expect(lists.map(([, body]) => body)).toEqual([
      { ...SCOPE, states: ["open", "taken"], kinds: [], limit: 200 },
      {
        ...SCOPE,
        states: [],
        kinds: ["missing", "outdated"],
        limit: 200,
        target_kind: "memory",
        target_key: "refund-window",
        // The text as served: a number would round it.
        target_version: "1765432109876543211",
        assigned_to_me: true,
        filed_by_me: true,
      },
      { ...SCOPE, states: [], kinds: [], limit: 200 },
    ]);
  });

  // Fails when a server that answers the flat list in the fold's place leaves `targets`
  // undefined, or when what it ignored is not passed on.
  it("answers a fold with its rows, and none when the answer holds none", async () => {
    const row = {
      target_kind: "document",
      target_key: "handbook/refunds.md",
      target_version_text: "4",
      report_count: 2,
      reporter_count: 1,
      run_count: 0,
      last_reported_at: "2026-11-03T10:00:00Z",
    };
    const answers = [
      { targets: [row], truncated: true },
      { reports: [{ report_id: "rep-1" }], ignored_args: ["group_by"] },
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(answers.shift())),
    );
    const filters = { states: [], kinds: [], limit: 200 };
    expect(await foldReports(SCOPE, filters)).toEqual({ targets: [row], truncated: true, ignored_args: undefined });
    expect(await foldReports(SCOPE, filters)).toEqual({
      targets: [],
      truncated: undefined,
      ignored_args: ["group_by"],
    });
  });

  // Fails when the read is sent under another name than the report's id.
  it("reads one report by its id", async () => {
    expect(await sent(() => getReport(SCOPE, "rep-1"))).toEqual([
      ["knowledge.reports.get", { ...SCOPE, report_id: "rep-1" }],
    ]);
  });

  // Fails when a resolve's note is dropped or sent under another name than `reason`, or a
  // resolve with no note sends the key.
  it("a resolve carries its note as the reason, and no key without one", async () => {
    expect(
      await sent(async () => {
        await updateReport(SCOPE, "rep-1", {
          action: "resolve",
          resolution_revision: "1765000600000000457",
          reason: "Fixed by the new policy page.",
          expected_version: 4,
        });
        await updateReport(SCOPE, "rep-1", {
          action: "resolve",
          resolution_kind: "shared",
          resolution_key: "policy/refunds",
          expected_version: 4,
        });
      }),
    ).toEqual([
      [
        "knowledge.reports.update",
        {
          ...SCOPE,
          report_id: "rep-1",
          action: "resolve",
          resolution_revision: "1765000600000000457",
          reason: "Fixed by the new policy page.",
          expected_version: 4,
        },
      ],
      [
        "knowledge.reports.update",
        {
          ...SCOPE,
          report_id: "rep-1",
          action: "resolve",
          resolution_kind: "shared",
          resolution_key: "policy/refunds",
          expected_version: 4,
        },
      ],
    ]);
  });

  // Fails when a field of the report is dropped or renamed on its way to the server.
  it("files a report with the fields it is given", async () => {
    expect(
      await sent(() =>
        submitReport(SCOPE, {
          kind: "outdated",
          target_kind: "memory",
          target_key: "refund-window",
          agent: "support",
          target_version: "1765000000000000123",
          problem: "The window is 14 days.",
        }),
      ),
    ).toEqual([
      [
        "knowledge.reports.submit",
        {
          ...SCOPE,
          kind: "outdated",
          target_kind: "memory",
          target_key: "refund-window",
          agent: "support",
          target_version: "1765000000000000123",
          problem: "The window is 14 days.",
        },
      ],
    ]);
  });

  // Fails when the key stays in the client: a second send would then file as a new call.
  it("sends a report's idempotency key as the header, and the run it names in the body", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    await submitReport(SCOPE, { kind: "incorrect", problem: "Wrong.", run_id: "run-7" }, { idempotencyKey: "key-1" });
    const init = fetchMock.mock.calls[0][1];
    expect(new Headers(init?.headers).get("Idempotency-Key")).toBe("key-1");
    expect(JSON.parse(String(init?.body))).toMatchObject({ kind: "incorrect", problem: "Wrong.", run_id: "run-7" });
  });
});
