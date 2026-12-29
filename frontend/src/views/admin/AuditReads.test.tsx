/** The Audit log's Reads tab: who sees it, what each control sends, the pages of a query and
 *  of one request, and the states a read can end in. */
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import type { AuditReadsInput, AuditReadsOutput, MyNamespaceEntry, ReceiptRow, WhoAmI } from "../../api";
import * as words from "../../lib/auditWords";
import { ApiError } from "../../lib/errors";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import { utcDate } from "../../lib/format";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { Audit } from "./Audit";
import { AuditReads } from "./AuditReads";

vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    auditReads: vi.fn(),
    listAuditLog: vi.fn(async () => ({ rows: [] })),
    getExposureSummary: vi.fn(async () => ({ namespace_rows: 0, rows: [] })),
  };
});
vi.mock("../../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledgeSources")>()),
  listKnowledgeSources: vi.fn(async () => ({ sources: [] })),
}));
vi.mock("../../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../lib/sharedReads")>()),
  sharedHealth: vi.fn(async () => null),
}));

const reads = vi.mocked(api.auditReads);

const row = (ns: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: ns,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const person = (roles: string[]): WhoAmI => ({ authenticated: true, subject: "ann@example.com", org: "acme", roles });

const receipt = (n: number, extra: Partial<ReceiptRow> = {}): ReceiptRow => ({
  ts: new Date(Date.UTC(2026, 11, 20, 12) - n * 60_000).toISOString(),
  receipt_id: `r${n}`,
  store: "ordinary",
  request_id: `req-${n}`,
  operation: "memory.search",
  namespace: "team",
  kind: "memory",
  item_key: `k${n}`,
  leg: "indexed",
  ...extra,
});

/** A server holding `rows`: a page of `limit` from the cursor's offset, newest first, and
 *  `next` naming the same call with the next offset while rows remain. */
function serve(rows: ReceiptRow[]) {
  return async (input: AuditReadsInput): Promise<AuditReadsOutput> => {
    const start = input.cursor ? Number(input.cursor.slice(1)) : 0;
    const limit = input.limit ?? 50;
    const more = start + limit < rows.length;
    return {
      rows: rows.slice(start, start + limit),
      since: input.since ?? "",
      until: input.until ?? "",
      next: more ? { op: "audit.reads", arguments: { ...input, cursor: `c${start + limit}` } } : null,
    };
  };
}

const many = (n: number, extra: (i: number) => Partial<ReceiptRow> = () => ({})) =>
  Array.from({ length: n }, (_, i) => receipt(i, extra(i)));

const sent = (call = -1): AuditReadsInput => reads.mock.calls.at(call)?.[0] as AuditReadsInput;

const showTab = () => render(<AuditReads org="acme" period={7} onPeriod={() => {}} />);

async function pick(label: string, value: string) {
  await userEvent.click(screen.getByLabelText(label));
  const item = await waitFor(() => {
    const el = document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
    expect(el).not.toBeNull();
    return el as HTMLElement;
  });
  await userEvent.click(item);
}

const table = () => screen.getByRole("table", { name: words.READS_TABLE });
const headers = (t: HTMLElement) =>
  within(t)
    .getAllByRole("columnheader")
    .map((h) => h.textContent);

beforeEach(() => {
  useStore.setState({
    identity: { org: "acme", namespace: "ns1", agent: "loom-ui" },
    whoami: person(["org_admin"]),
    myNamespaces: [row("team", "admin"), row("ops", "admin"), row("ns1", "viewer")],
  });
});
afterEach(() => {
  cleanup();
  reads.mockReset();
  useStore.setState({ whoami: null, myNamespaces: null });
  window.history.replaceState(null, "", "/admin/activity");
});

describe("who sees the Reads tab", () => {
  it("is hidden from a viewer and shown to an admin of a namespace other than the current one", async () => {
    useStore.setState({ whoami: person(["USER"]), myNamespaces: [row("ns1", "viewer")] });
    const { unmount } = render(<Audit />);
    expect(screen.queryByRole("tab", { name: /Reads/ })).toBeNull();
    unmount();

    useStore.setState({ myNamespaces: [row("ns1", "viewer"), row("other", "admin")] });
    reads.mockImplementation(serve([]));
    render(<Audit />);
    await userEvent.click(screen.getByRole("tab", { name: /Reads/ }));
    await screen.findByText(words.NO_READS);
    expect(sent().namespace).toBeUndefined();
  });

  it("opens from the address", async () => {
    window.history.replaceState(null, "", "/admin/activity?tab=reads");
    reads.mockImplementation(serve([receipt(1)]));
    render(<Audit />);
    expect(await screen.findByRole("table", { name: words.READS_TABLE })).toBeTruthy();
  });

  it("follows the address on Back and Forward", async () => {
    window.history.replaceState(null, "", "/admin/activity?tab=reads");
    reads.mockImplementation(serve([receipt(1)]));
    render(<Audit />);
    await screen.findByRole("table", { name: words.READS_TABLE });
    act(() => {
      window.history.replaceState(null, "", "/admin/activity?tab=exposure");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(screen.getByRole("tab", { name: /Exposure/ })).toHaveAttribute("aria-selected", "true");
  });

  it("opens filtered by the run the address names, which the address then follows", async () => {
    window.history.replaceState(null, "", "/admin/activity?tab=reads&run_id=r%201");
    reads.mockImplementation(serve([receipt(1)]));
    render(<Audit />);
    await screen.findByRole("table", { name: words.READS_TABLE });
    expect(sent().run).toBe("r 1");
    expect(screen.getByLabelText(words.RUN_ID)).toHaveValue("r 1");
    expect(screen.queryByText(words.RUN_FILTER_IGNORED)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: words.CLEAR_FILTERS }));
    await waitFor(() => expect(sent().run).toBeUndefined());
    expect(new URLSearchParams(window.location.search).has("run_id")).toBe(false);
  });

  // Fails if a server a release behind, which reads no run and answers every run's receipts,
  // leaves them shown as the reads of the run the field names.
  it("says the run filter was not applied when the server ignored it", async () => {
    window.history.replaceState(null, "", "/admin/activity?tab=reads&run_id=r1");
    const all = serve([receipt(1)]);
    reads.mockImplementation(async (input) => ({ ...(await all(input)), ignored_args: ["run"] }));
    render(<Audit />);
    await screen.findByRole("table", { name: words.READS_TABLE });
    expect(screen.getByText(words.RUN_FILTER_IGNORED)).toBeInTheDocument();
  });

  it("drops a tab another page left in the address", async () => {
    window.history.replaceState(null, "", "/admin/activity?tab=queue");
    render(<Audit />);
    await waitFor(() => expect(new URLSearchParams(window.location.search).has("tab")).toBe(false));
    expect(screen.getByRole("tab", { name: /Events/ })).toHaveAttribute("aria-selected", "true");
  });
});

describe("what the tab sends", () => {
  it("sends no namespace on the first page, for an org admin and a namespace admin", async () => {
    for (const whoami of [person(["org_admin"]), person(["USER"])]) {
      useStore.setState({ whoami });
      reads.mockImplementation(serve([receipt(1)]));
      const { unmount } = showTab();
      await screen.findByRole("table", { name: words.READS_TABLE });
      const input = sent();
      expect(input.namespace).toBeUndefined();
      expect(input.org).toBe("acme");
      expect(input.limit).toBe(50);
      expect(Date.parse(input.until ?? "") - Date.parse(input.since ?? "")).toBe(7 * 86_400_000);
      unmount();
      reads.mockReset();
    }
  });

  it("sends each filter under its label, the item kind from a select", async () => {
    reads.mockImplementation(serve([receipt(1)]));
    showTab();
    await screen.findByRole("table", { name: words.READS_TABLE });
    await pick(words.NAMESPACE_FILTER, "ops");
    await userEvent.type(screen.getByLabelText(words.READER), "human:ann@example.com");
    await userEvent.type(screen.getByLabelText(words.PERSON), "bob@example.com");
    await userEvent.type(screen.getByLabelText(words.BOT), "helper");
    await userEvent.type(screen.getByLabelText(words.SOURCE), "src-1");
    await pick(words.ITEM_KIND, "document");
    await userEvent.type(screen.getByLabelText(words.ITEM_KEY), "https://example.com/a");
    await userEvent.type(screen.getByLabelText(words.REQUEST_ID), "req-9");
    await userEvent.type(screen.getByLabelText(words.RUN_ID), "run-3");
    await userEvent.click(screen.getByRole("button", { name: words.APPLY_FILTERS }));
    await waitFor(() => expect(sent().namespace).toBe("ops"));
    expect(sent()).toMatchObject({
      actor: ["human:ann@example.com"],
      person: "bob@example.com",
      bot: "helper",
      source_id: "src-1",
      item: { kind: "document", key: "https://example.com/a" },
      request_id: "req-9",
      run: "run-3",
    });
    expect(sent().cursor).toBeUndefined();
    expect(new URLSearchParams(window.location.search).get("run_id")).toBe("run-3");
  });

  it("offers every active row while list_mine could not read a scoped token's roles", async () => {
    // Each row's token_role is then null: unknown, not no role, so the server decides.
    const scoped: WhoAmI = { ...person([]), ns_roles: { team: "viewer", ops: "viewer" } };
    const asked: MyNamespaceEntry = { ...row("asked", "viewer"), status: "pending" };
    const rows = [row("team", "admin"), row("ops", "viewer"), asked];
    useStore.setState({ whoami: scoped, myNamespaces: Object.assign(rows, { token_roles_read: false }) });
    reads.mockImplementation(serve([receipt(1)]));
    showTab();
    await screen.findByRole("table", { name: words.READS_TABLE });
    await userEvent.click(screen.getByLabelText(words.NAMESPACE_FILTER));
    const offered = await waitFor(() => {
      const items = [...document.querySelectorAll<HTMLElement>("[cui-select-item]")].map((el) => el.dataset.value);
      expect(items).toContain("team");
      return items;
    });
    expect(offered.filter((ns) => rows.some((r) => r.namespace === ns))).toEqual(["ops", "team"]);
  });

  it("offers a `*` admin claim the namespaces it reaches, and not one its token names below admin", async () => {
    // The gate caps the claim at the grant held on a namespace the token also names
    // (`authz.claim_cap`).
    const star: WhoAmI = { ...person(["ADMIN"]), namespaces: ["*", "team"], reads_org: true };
    const rows = [row("team", "viewer"), row("ops", "viewer"), row("ns1", "writer")];
    useStore.setState({ whoami: star, myNamespaces: Object.assign(rows, { token_roles_read: true }) });
    reads.mockImplementation(serve([receipt(1)]));
    showTab();
    await screen.findByRole("table", { name: words.READS_TABLE });
    await userEvent.click(screen.getByLabelText(words.NAMESPACE_FILTER));
    const offered = await waitFor(() => {
      const items = [...document.querySelectorAll<HTMLElement>("[cui-select-item]")].map((el) => el.dataset.value);
      expect(items).toContain("ops");
      return items;
    });
    expect(offered.filter((ns) => rows.some((r) => r.namespace === ns))).toEqual(["ns1", "ops"]);
  });

  // An org admin's own reach covers no repository, and no restricted namespace the token
  // holds no direct grant on: the server refuses a query that picks either.
  it("offers an org admin's own token the namespaces it administers, not a repository it only reads", async () => {
    const own: WhoAmI = { ...person(["org_admin"]), reads_org: true };
    const rows: MyNamespaceEntry[] = [
      row("team", "viewer"),
      { ...row("code-shop", "viewer"), kind: "code" },
      { ...row("code-kept", "admin"), kind: "code" },
      { ...row("sealed", "jwt"), token_role: null },
    ];
    useStore.setState({ whoami: own, myNamespaces: Object.assign(rows, { token_roles_read: true }) });
    reads.mockImplementation(serve([receipt(1)]));
    showTab();
    await screen.findByRole("table", { name: words.READS_TABLE });
    await userEvent.click(screen.getByLabelText(words.NAMESPACE_FILTER));
    const offered = await waitFor(() => {
      const items = [...document.querySelectorAll<HTMLElement>("[cui-select-item]")].map((el) => el.dataset.value);
      expect(items).toContain("team");
      return items;
    });
    expect(offered.filter((ns) => rows.some((r) => r.namespace === ns))).toEqual(["code-kept", "team"]);
  });

  it("holds Apply while a kind is picked with no key, since the API filters by an item", async () => {
    reads.mockImplementation(serve([receipt(1)]));
    showTab();
    await screen.findByRole("table", { name: words.READS_TABLE });
    const calls = reads.mock.calls.length;
    await pick(words.ITEM_KIND, "document");
    const apply = screen.getByRole("button", { name: words.APPLY_FILTERS });
    expect(apply).toBeDisabled();
    expect(screen.getByLabelText(words.ITEM_KEY)).toHaveAccessibleDescription(words.ITEM_KEY_NEEDED);
    await userEvent.type(screen.getByLabelText(words.ITEM_KEY), "  {Enter}");
    expect(reads.mock.calls.length).toBe(calls);
    expect(screen.getByRole("button", { name: words.CLEAR_FILTERS })).toBeDisabled();
    await userEvent.type(screen.getByLabelText(words.ITEM_KEY), "k1");
    expect(apply).toBeEnabled();
    await userEvent.click(apply);
    await waitFor(() => expect(sent().item).toEqual({ kind: "document", key: "k1" }));
  });
});

describe("accessibility", () => {
  it("has no axe violation with rows on screen", async () => {
    reads.mockImplementation(serve(many(60, () => ({ bot: "helper", audience: ["user:cy@example.com"] }))));
    const { container } = showTab();
    await screen.findByRole("table", { name: words.READS_TABLE });
    expect(await axeViolations(container)).toEqual([]);
  });
});

describe("pages", () => {
  it("follows next with Next and the stack back with Previous", async () => {
    reads.mockImplementation(serve(many(120)));
    showTab();
    expect(await screen.findByText(/Receipts 1–50 and more/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: words.NEXT }));
    expect(await screen.findByText(/Receipts 51–100 and more/)).toBeTruthy();
    expect(sent().cursor).toBe("c50");
    await userEvent.click(screen.getByRole("button", { name: words.NEXT }));
    expect(await screen.findByText("Receipts 101–120")).toBeTruthy();
    expect(screen.getByRole("button", { name: words.NEXT })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: words.PREVIOUS }));
    expect(await screen.findByText(/Receipts 51–100/)).toBeTruthy();
    expect(sent().cursor).toBe("c50");
    await userEvent.click(screen.getByRole("button", { name: words.PREVIOUS }));
    expect(await screen.findByText(/Receipts 1–50/)).toBeTruthy();
    expect(sent().cursor).toBeUndefined();
    expect(screen.getByRole("button", { name: words.PREVIOUS })).toBeDisabled();
  });

  it("decides the columns on a query's first page and again when a filter changes", async () => {
    // The first page holds no bot; the second does.
    reads.mockImplementation(serve(many(60, (i) => (i >= 50 ? { bot: "helper" } : {}))));
    showTab();
    await screen.findByRole("table", { name: words.READS_TABLE });
    expect(headers(table())).not.toContain(words.RECEIPT_COLUMNS.bot);
    await userEvent.click(screen.getByRole("button", { name: words.NEXT }));
    await screen.findByText("Receipts 51–60");
    expect(headers(table())).not.toContain(words.RECEIPT_COLUMNS.bot);

    reads.mockImplementation(serve(many(3, () => ({ bot: "helper" }))));
    await userEvent.type(screen.getByLabelText(words.BOT), "helper");
    await userEvent.click(screen.getByRole("button", { name: words.APPLY_FILTERS }));
    await screen.findByText("Receipts 1–3");
    expect(headers(table())).toContain(words.RECEIPT_COLUMNS.bot);
  });
});

describe("the request drawer", () => {
  it("reads the request alone, over the window, and opens from the keyboard", async () => {
    const all = many(3, (i) => ({ bot: i === 0 ? "helper" : "", person: "bob@example.com" }));
    reads.mockImplementation(serve(all));
    showTab();
    await screen.findByRole("table", { name: words.READS_TABLE });
    await userEvent.type(screen.getByLabelText(words.PERSON), "bob@example.com");
    await userEvent.type(screen.getByLabelText(words.BOT), "helper");
    await userEvent.click(screen.getByRole("button", { name: words.APPLY_FILTERS }));
    await waitFor(() => expect(sent().bot).toBe("helper"));
    const tabInput = sent();

    // The request's receipts include one the filters hid.
    reads.mockImplementation(serve([receipt(0, { bot: "helper" }), receipt(7, { request_id: "req-0" })]));
    const open = within(table()).getAllByRole("button", { name: words.OPEN_REQUEST })[0];
    open.focus();
    await userEvent.keyboard("{Enter}");
    const dialog = await screen.findByRole("dialog", { name: words.REQUEST_RECEIPTS });
    expect(sent()).toEqual({
      org: "acme",
      request_id: "req-0",
      since: tabInput.since,
      until: tabInput.until,
      limit: 50,
    });
    expect(await within(dialog).findByText("k7")).toBeTruthy();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(document.activeElement).toBe(open);
  });

  it("pages a request's receipts on its own stack and leaves the table's page as it was", async () => {
    reads.mockImplementation(serve(many(120)));
    showTab();
    await screen.findByText(/Receipts 1–50/);
    await userEvent.click(screen.getByRole("button", { name: words.NEXT }));
    await screen.findByText(/Receipts 51–100/);

    // The request read 120 items; the table's second page starts at its receipt req-50.
    reads.mockImplementation(serve(many(120)));
    await userEvent.click(within(table()).getAllByRole("button", { name: words.OPEN_REQUEST })[0]);
    const dialog = await screen.findByRole("dialog", { name: words.REQUEST_RECEIPTS });
    expect(await within(dialog).findByText(/Receipts 1–50 and more/)).toBeTruthy();
    await userEvent.click(within(dialog).getByRole("button", { name: words.NEXT }));
    await within(dialog).findByText(/Receipts 51–100/);
    expect(sent()).toMatchObject({ request_id: "req-50", cursor: "c50" });
    await userEvent.click(within(dialog).getByRole("button", { name: words.NEXT }));
    expect(await within(dialog).findByText("Receipts 101–120")).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: words.NEXT })).toBeDisabled();

    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    reads.mockImplementation(serve(many(120)));
    expect(await screen.findByText(/Receipts 51–100/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: words.PREVIOUS }));
    expect(await screen.findByText(/Receipts 1–50/)).toBeTruthy();
    expect(sent().request_id).toBeUndefined();
  });
});

describe("states", () => {
  it("explains how read receipts can be missing in an empty window", async () => {
    let answer: (out: AuditReadsOutput) => void = () => {};
    reads.mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    showTab();
    expect(await screen.findByText(words.LOADING_READS)).toBeTruthy();
    answer({ rows: [], since: "2026-12-13T12:00:00Z", until: "2026-12-20T12:00:00Z", next: null });
    expect(await screen.findByText("No read receipts in this window")).toBeVisible();
    expect(screen.getByText(/Receipts can arrive late, expire or be missing/)).toBeVisible();
  });

  it("an expired continuation starts again from the first page", async () => {
    const server = serve(many(80));
    reads.mockImplementation(server);
    showTab();
    await screen.findByText(/Receipts 1–50/);
    reads.mockImplementation(async (input) => {
      if (input.cursor)
        throw new ApiError({ status: 422, code: "VALIDATION_FAILED", detail: { reason: "page_expired" } });
      return server(input);
    });
    await userEvent.click(screen.getByRole("button", { name: words.NEXT }));
    expect(await screen.findByText(words.PAGE_EXPIRED)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: words.FIRST_PAGE }));
    expect(await screen.findByText(/Receipts 1–50/)).toBeTruthy();
    expect(sent().cursor).toBeUndefined();
  });

  it("says a caller who administers no namespace has no reads", async () => {
    reads.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "no" }));
    showTab();
    expect(await screen.findByText(words.NO_ADMIN)).toBeTruthy();
  });

  it("says a refusal of a picked namespace is about that namespace alone", async () => {
    reads.mockImplementation(async (input) => {
      if (input.namespace) throw new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "no" });
      return serve([receipt(1)])(input);
    });
    showTab();
    await screen.findByRole("table", { name: words.READS_TABLE });
    await pick(words.NAMESPACE_FILTER, "ops");
    await userEvent.click(screen.getByRole("button", { name: words.APPLY_FILTERS }));
    expect(await screen.findByText(words.NOT_NAMESPACE_ADMIN)).toBeTruthy();
    expect(screen.queryByText(words.NO_ADMIN)).toBeNull();
  });

  it("shows the upgrade line for the fleet gate and for a server without the op, and nothing else", async () => {
    const gate = new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } });
    const absent = new ApiError({ status: 404, code: "UNKNOWN_OP" });
    for (const err of [gate, absent]) {
      reads.mockRejectedValue(err);
      const { unmount } = showTab();
      expect(await screen.findByText(ROLLOUT_LINE)).toBeTruthy();
      unmount();
    }
    reads.mockRejectedValue(
      new ApiError({ status: 503, code: "OVERLOADED", requestId: "rid-42", detail: { reason: "queue_full" } }),
    );
    showTab();
    expect(await screen.findByText(/rid-42/)).toBeTruthy();
    expect(screen.queryByText(ROLLOUT_LINE)).toBeNull();
  });

  it("names the start of a window the server moved up to the oldest receipt kept", async () => {
    // A server that keeps 60 days of receipts, asked for 90.
    const kept = (until: string) => new Date(Date.parse(until) - 60 * 86_400_000).toISOString();
    reads.mockImplementation(async (input) => ({
      rows: [receipt(1)],
      since: kept(input.until ?? ""),
      until: input.until ?? "",
      next: null,
    }));
    render(<AuditReads org="acme" period={90} onPeriod={() => {}} />);
    await screen.findByRole("table", { name: words.READS_TABLE });
    const from = utcDate(kept(sent().until ?? ""));
    expect(screen.getByText(`Receipts are kept for 60 days; showing from ${from}`)).toBeTruthy();
  });
});
