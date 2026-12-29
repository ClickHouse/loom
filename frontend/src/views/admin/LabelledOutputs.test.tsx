import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../../api";
import type { DeclaredRow, LabelledNamespace, LabelledRow } from "../../api/labels";
import { useStore } from "../../lib/state";
import { must } from "../../test/must";
import { LabelledOutputsPanel, NO_ROLE, NO_TARGET, NOTHING_WAITS, targetEntries } from "./LabelledOutputs";

// The Review queue's Labelled outputs tab: the one namespaces read on open, the pickers it
// fills, the labelled outputs that wait for the caller's review, each segment's list and
// the declassify each row opens. The client is the real one over a stubbed network, so each
// test reads the requests as the server gets them.

const person: WhoAmI = { authenticated: true, subject: "o@example.com", org: "acme", roles: ["USER"] };
const member = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const ROW: LabelledRow = {
  kind: "memory",
  id: "m-1",
  target: "eng",
  title: "Quarterly plan",
  label_namespaces: ["legal"],
  unreadable_namespaces: 0,
  lapsed: [],
  run: "r1",
  writer: "sa:bot",
  written_at: "2026-11-03T14:00:00Z",
  derived_from: [{ kind: "memory", namespace: "legal", id: "contract_terms", title: "contract_terms" }],
  derived_from_unreadable: 1,
};
const HIDDEN: LabelledRow = {
  ...ROW,
  id: "m-2",
  title: null,
  unreadable_namespaces: 2,
  derived_from: [],
  derived_from_unreadable: 0,
};

const WRITTEN: DeclaredRow = {
  kind: "document",
  id: "d".repeat(64),
  title: "Release notes",
  writer: "sa:bot",
  written_at: "2026-11-03T14:00:00Z",
  run: "",
  excluded_namespaces: ["hr"],
  excluded_unreadable: 0,
  declassifiable: ["legal"],
};

interface Network {
  names: LabelledNamespace[];
  rows?: LabelledRow[];
  declared?: DeclaredRow[];
  // Declared complete's second page, which its first names when set.
  later?: DeclaredRow[];
  waiting?: object[];
  // The notes a Disclosures page carries.
  degraded?: string[];
}

const ok = (body: object) => new Response(JSON.stringify(body), { status: 200 });
const empty = { namespaces: [], rows: [], counts: [], declared: [], external: [], next_cursor: null };

function stubNetwork(net: Network) {
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
    if (url.endsWith("/v1/governance.labelled_list")) {
      if (body.view === "namespaces") return ok({ ...empty, view: body.view, namespaces: net.names });
      if (body.view === "rows") return ok({ ...empty, view: body.view, rows: net.rows ?? [] });
      if (body.view === "declared_complete")
        return body.cursor === undefined
          ? ok({ ...empty, view: body.view, declared: net.declared ?? [], next_cursor: net.later ? "c2" : null })
          : ok({ ...empty, view: body.view, declared: net.later ?? [] });
      if (body.view === "external_content")
        return ok({ ...empty, view: body.view, external: [{ writer: "sa:feed", day: "2026-11-03", writes: 1000 }] });
      if (body.view === "disclosures")
        return ok({ ...empty, view: body.view, disclosures: [], degraded: net.degraded ?? [] });
      return ok({ ...empty, view: body.view });
    }
    if (url.endsWith("/v1/namespace.worklist")) return ok({ entries: net.waiting ?? [] });
    if (url.endsWith("/v1/governance.declassify"))
      return ok({ dry_run: true, count: 1, titles: [], unreadable: [], dropped_namespaces: [], preview_sha256: "a" });
    return ok({});
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
const calls = (fetchMock: ReturnType<typeof stubNetwork>, op: string) =>
  fetchMock.mock.calls
    .filter(([url]) => String(url).endsWith(`/v1/${op}`))
    .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);

function seed(who: WhoAmI, mine: MyNamespaceEntry[]) {
  act(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: who,
      myNamespaces: mine,
      view: "admin:review_queue",
    });
  });
}

// Click UI's Select items carry no option role; they are addressed by value.
async function pick(select: string, value: string) {
  await userEvent.click(screen.getByRole("button", { name: select }));
  await userEvent.click(must(document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`), value));
}

describe("The Review queue's Labelled outputs tab", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=labelled");
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null });
  });

  // Fails if the namespaces are read more than once or for another namespace than the
  // rail's, if a Rows line lacks its title, its cited items or the count of those the
  // caller cannot read, or if a row the caller does not read in full shows a title.
  it("reads the namespaces once and lists a label namespace's rows", async () => {
    const fetchMock = stubNetwork({
      names: [{ namespace: "legal", role: "declassify", pending: 2 }],
      rows: [ROW, HIDDEN],
    });
    seed(person, [member("team", "viewer")]);
    render(<LabelledOutputsPanel />);
    const list = await screen.findByRole("list", { name: "Labelled rows" });
    expect(calls(fetchMock, "governance.labelled_list").filter((b) => b.view === "namespaces")).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team", view: "namespaces" }),
    ]);
    expect(calls(fetchMock, "governance.labelled_list").find((b) => b.view === "rows")).toMatchObject({
      namespace: "legal",
    });
    expect(within(list).getByText("Quarterly plan")).toBeInTheDocument();
    expect(within(list).getByRole("link", { name: "contract_terms" })).toBeInTheDocument();
    expect(within(list).getByText("1 cited item you cannot read")).toBeInTheDocument();
    expect(within(list).getByText("2 label namespaces you cannot read")).toBeInTheDocument();
    expect(within(list).getAllByRole("button", { name: "Declassify" })).toHaveLength(2);
    // A caller whose whoami says it reviews nothing asks for no waiting items.
    expect(calls(fetchMock, "namespace.worklist")).toEqual([]);
  });

  // Fails if switching segments keeps the label picker, or if External content offers a
  // declassify on a row that carries no label.
  it("swaps the picker for the target segments, with no declassify on external content", async () => {
    const fetchMock = stubNetwork({
      names: [
        { namespace: "legal", role: "declassify", pending: null },
        { namespace: "eng", role: "target_declassify", pending: null },
      ],
      rows: [ROW],
    });
    seed(person, [member("team", "viewer")]);
    render(<LabelledOutputsPanel />);
    await screen.findByRole("list", { name: "Labelled rows" });
    expect(screen.getByText("Label namespace")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "External content" }));
    expect(await screen.findByText("Target namespace")).toBeInTheDocument();
    expect(screen.queryByText("Label namespace")).toBeNull();
    const groups = await screen.findByRole("list", { name: "External content" });
    expect(within(groups).getByRole("button", { name: "sa:feed · 2026-11-03 · 1,000 writes" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Declassify" })).toBeNull();
    const external = calls(fetchMock, "governance.labelled_list").find((b) => b.view === "external_content");
    expect(external).toMatchObject({ namespace: "eng" });
    // The window the worklist counts a run in, not the server's shorter default.
    const days = (Date.now() - Date.parse(String(external?.since))) / 86_400_000;
    expect(days).toBeGreaterThan(89.9);
    expect(days).toBeLessThan(90.1);
    // Back on Rows the label namespace's list reads again.
    await userEvent.click(screen.getByRole("button", { name: "Rows" }));
    expect(await screen.findByText("Label namespace")).toBeInTheDocument();
  });

  // Fails if a Disclosures page that left out its items' sources says nothing of it.
  it("shows the notes of a Disclosures page", async () => {
    stubNetwork({
      names: [{ namespace: "eng", role: "target_declassify", pending: null }],
      degraded: ["governance.labelled_list: disclosure_sources_unread"],
    });
    seed(person, [member("team", "viewer")]);
    render(<LabelledOutputsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Disclosures" }));
    const notes = must(
      (await screen.findByText("Part of this answer is missing:")).closest<HTMLElement>('[role="status"]'),
      "notes",
    );
    expect(within(notes).getByText("governance.labelled_list: disclosure_sources_unread")).toBeInTheDocument();
  });

  // Fails if a row's run does not open the Audit log's reads of that run, if a row of no run
  // links, or if a caller the Audit log shows no Reads tab gets a link it cannot follow.
  it("links a run's rows to the reads of that run for a caller who sees reads", async () => {
    stubNetwork({
      names: [{ namespace: "legal", role: "declassify", pending: null }],
      rows: [
        { ...ROW, run: "r 1" },
        { ...HIDDEN, run: "" },
      ],
    });
    seed(person, [member("team", "viewer")]);
    const { unmount } = render(<LabelledOutputsPanel />);
    await screen.findByRole("list", { name: "Labelled rows" });
    expect(screen.queryByRole("link", { name: "Reads of this run" })).toBeNull();
    unmount();

    seed(person, [member("team", "admin")]);
    render(<LabelledOutputsPanel />);
    const list = await screen.findByRole("list", { name: "Labelled rows" });
    const [link, ...more] = within(list).getAllByRole("link", { name: "Reads of this run" });
    expect(more).toEqual([]);
    const href = new URL(must(link.getAttribute("href"), "href"), window.location.origin);
    expect(href.pathname).toBe("/admin/activity");
    expect(Object.fromEntries(href.searchParams)).toMatchObject({ tab: "reads", run_id: "r 1" });
    await userEvent.click(link);
    expect(new URLSearchParams(window.location.search).get("run_id")).toBe("r 1");
    expect(useStore.getState().view).toBe("admin:activity");
  });

  // Fails if a Declared complete row's Declassify drops namespaces its label does not hold
  // (the ones its write left out), or if the writes of no run cannot be marked reviewed.
  it("declassifies a Declared complete row's label and reviews the writes of no run", async () => {
    const fetchMock = stubNetwork({
      names: [{ namespace: "eng", role: "target_admin", pending: 1 }],
      declared: [WRITTEN, { ...WRITTEN, id: "m-9", kind: "memory", run: "r2", declassifiable: [] }],
    });
    seed(person, [member("team", "viewer")]);
    render(<LabelledOutputsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Declared complete" }));
    const list = await screen.findByRole("list", { name: "Declared writes" });
    await userEvent.click(within(list).getByRole("button", { name: "Declassify" }));
    await waitFor(() => expect(calls(fetchMock, "governance.declassify")).toHaveLength(1));
    expect(calls(fetchMock, "governance.declassify")[0]).toMatchObject({
      namespace: "eng",
      items: [{ kind: "document", id: "d".repeat(64) }],
      drop_namespaces: ["legal"],
    });
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    const [noRun] = within(list).getAllByRole("button", { name: "Mark reviewed" });
    await userEvent.click(noRun);
    await waitFor(() => expect(calls(fetchMock, "governance.declassify")).toHaveLength(2));
    expect(calls(fetchMock, "governance.declassify")[1]).toMatchObject({ namespace: "eng", run: "", reviewed: true });
  });

  // Fails if Load more sends another `since` than the list's first page, which the server
  // refuses: the cursor is bound to the window it was issued for.
  it("pages a Declared complete list in the window of its first page", async () => {
    const fetchMock = stubNetwork({
      names: [{ namespace: "eng", role: "target_admin", pending: null }],
      declared: [WRITTEN],
      later: [{ ...WRITTEN, id: "m-2", kind: "memory", title: "Older notes" }],
    });
    seed(person, [member("team", "viewer")]);
    render(<LabelledOutputsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Declared complete" }));
    const list = await screen.findByRole("list", { name: "Declared writes" });
    // A minute passes before the next page is asked for.
    const later = Date.now() + 60_000;
    vi.spyOn(Date, "now").mockReturnValue(later);
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await within(list).findByText("Older notes")).toBeInTheDocument();
    const [first, next] = calls(fetchMock, "governance.labelled_list").filter((b) => b.view === "declared_complete");
    expect(first).toMatchObject({ since: expect.any(String) });
    expect(first).not.toHaveProperty("cursor");
    expect(next).toMatchObject({ namespace: "eng", cursor: "c2", since: first.since });
  });

  // Fails if a namespace the caller administers is not offered as a target, or one the
  // answer names is offered twice.
  it("offers the namespaces the caller administers as targets", async () => {
    expect(
      targetEntries(
        [
          { namespace: "legal", role: "declassify", pending: null },
          { namespace: "eng", role: "target_declassify", pending: 1 },
        ],
        ["ops", "eng"],
      ),
    ).toEqual([
      { namespace: "eng", role: "target_declassify", pending: 1 },
      { namespace: "ops", role: "target_admin", pending: null },
    ]);
    stubNetwork({ names: [] });
    seed(person, [member("ops", "admin")]);
    render(<LabelledOutputsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Declared complete" }));
    await pick("Target namespace", "ops");
    expect(await screen.findByText("No Declared complete writes into ops in the last 90 days.")).toBeInTheDocument();
  });

  // Fails if a caller with no role is not told where one is granted.
  it("says where a declassify role is granted", async () => {
    stubNetwork({ names: [] });
    seed(person, [member("team", "viewer")]);
    render(<LabelledOutputsPanel />);
    expect(await screen.findByText(NO_ROLE)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Declared complete" }));
    expect(screen.getByText(NO_TARGET)).toBeInTheDocument();
  });

  // Fails if the waiting items are not the worklist's, or a line opens another selection
  // than its run's rows or its run's Declared complete writes.
  it("lists what waits for review, each line opening its run's dry run", async () => {
    const fetchMock = stubNetwork({
      names: [{ namespace: "team", role: "declassify", pending: 2 }],
      waiting: [
        {
          kind: "labelled_output",
          target_kind: "labelled_rows",
          target_key: "eng",
          agent: "-",
          ref: "r1",
          revision: null,
          state: "waiting",
          label: "r1",
          waiting_since: "2026-11-03T14:00:00Z",
        },
        {
          kind: "labelled_output",
          target_kind: "declared_complete",
          target_key: "eng",
          agent: "-",
          ref: "r2",
          revision: null,
          state: "waiting",
          label: "r2",
          waiting_since: "2026-11-04T14:00:00Z",
        },
      ],
    });
    seed({ ...person, declassifies: true }, [member("team", "viewer")]);
    render(<LabelledOutputsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "run r1" }));
    await waitFor(() => expect(calls(fetchMock, "governance.declassify")).toHaveLength(1));
    expect(calls(fetchMock, "namespace.worklist")).toEqual([
      expect.objectContaining({ namespace: "team", kinds: ["labelled_output"], limit: 50 }),
    ]);
    expect(calls(fetchMock, "governance.declassify")[0]).toMatchObject({
      namespace: "eng",
      run: "r1",
      drop_namespaces: ["team"],
      dry_run: true,
    });
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.click(screen.getByRole("button", { name: "run r2" }));
    await waitFor(() => expect(calls(fetchMock, "governance.declassify")).toHaveLength(2));
    expect(calls(fetchMock, "governance.declassify")[1]).toMatchObject({ namespace: "eng", run: "r2", reviewed: true });
  });

  it("says when nothing waits for the caller's review", async () => {
    stubNetwork({ names: [{ namespace: "team", role: "declassify", pending: 0 }] });
    seed({ ...person, declassifies: true }, [member("team", "viewer")]);
    render(<LabelledOutputsPanel />);
    expect(await screen.findByText(NOTHING_WAITS)).toBeInTheDocument();
  });
});
