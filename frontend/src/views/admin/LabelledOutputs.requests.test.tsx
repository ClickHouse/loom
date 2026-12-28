import { act, cleanup, render, screen, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../../api";
import type { LabelledNamespace, PublicationRequestRow } from "../../api/labels";
import { type AdminBadges, useStore } from "../../lib/state";
import { renderAsRoles } from "../../test/renderAsRoles";
import { LabelledOutputsPanel, NO_REQUESTS, NO_ROLE, NOTHING_WAITS } from "./LabelledOutputs";
// Loaded with the file: a line's Publish imports it on first press, and a test's time bound is
// not for that first load.
import "../../components/PublishDialog";

// Labelled outputs' Requests: the publication requests naming the caller, each published
// through the row's own preview or declined, the segment the page lands on when they are all
// the Review queue's badge counts, and the only one a caller with no declassify role and no
// target is offered. The client is the real one over a stubbed network.

const REQUEST: PublicationRequestRow = {
  request_id: "req-1",
  memory_id: "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192",
  title: "launch_plan",
  target: "eng",
  requester: "ada@example.com",
  opened_at: "2026-11-03T14:00:00Z",
  items: ["knowledge:acl-0123456789abcdef01234567/https://docs.example.com/plan#a"],
  keeps: ["finance"],
};

const holder = (over: Partial<WhoAmI> = {}): WhoAmI => ({
  authenticated: true,
  subject: "grace@example.com",
  org: "acme",
  roles: ["USER"],
  publication_requests: 1,
  ...over,
});
const member = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const ok = (body: object) => new Response(JSON.stringify(body), { status: 200 });
const empty = {
  namespaces: [],
  rows: [],
  counts: [],
  declared: [],
  external: [],
  disclosures: [],
  requests: [],
  next_cursor: null,
};

function stubNetwork(names: LabelledNamespace[], requests: PublicationRequestRow[], declined = true) {
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
    if (url.endsWith("/v1/governance.labelled_list")) {
      if (body.view === "namespaces") return ok({ ...empty, view: body.view, namespaces: names });
      if (body.view === "requests") return ok({ ...empty, view: body.view, requests });
      return ok({ ...empty, view: body.view });
    }
    if (url.endsWith("/v1/memory.publish_decline")) return ok({ declined });
    if (url.endsWith("/v1/namespace.worklist")) return ok({ entries: [] });
    if (url.endsWith("/v1/memory.update_by_id"))
      return ok({
        updated: false,
        disclosure_preview: {
          items: REQUEST.items,
          item_count: 1,
          target_readers: 3,
          newly_reading: 2,
          readers_over: null,
          preview_sha256: "e".repeat(64),
        },
      });
    return ok({});
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
const calls = (fetchMock: ReturnType<typeof stubNetwork>, op: string) =>
  fetchMock.mock.calls
    .filter(([url]) => String(url).endsWith(`/v1/${op}`))
    .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);

function seed(who: WhoAmI, mine: MyNamespaceEntry[], badges: AdminBadges | null = null) {
  act(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "eng", agent: "loom-ui" },
      whoami: who,
      myNamespaces: mine,
      adminBadges: badges,
      view: "admin:review_queue",
    });
  });
}

describe("Labelled outputs' Requests", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=labelled");
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null, adminBadges: null, requestsListed: null });
  });

  // Fails when a holder with no declassify role is shown Rows, its empty state or the Waiting
  // list, or a line lacks its row, target, person or what publishing keeps.
  it("offers a writer of the target Requests alone and lists each request", async () => {
    const fetchMock = stubNetwork([], [REQUEST]);
    seed(holder(), [member("eng", "writer")]);
    render(<LabelledOutputsPanel />);
    const list = await screen.findByRole("list", { name: "Publication requests" });
    expect(within(list).getByText("launch_plan")).toBeVisible();
    expect(within(list).getByText("eng")).toBeVisible();
    expect(within(list).getByText("asked by ada@example.com")).toBeVisible();
    expect(within(list).getByText(/publishing keeps finance/)).toBeVisible();
    const segments = screen.getByRole("group", { name: "Labelled outputs" });
    expect(
      within(segments)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Requests"]);
    expect(screen.queryByText(NO_ROLE)).toBeNull();
    expect(screen.queryByText(NOTHING_WAITS)).toBeNull();
    expect(calls(fetchMock, "namespace.worklist")).toEqual([]);
    expect(calls(fetchMock, "governance.labelled_list").map((b) => b.view)).toEqual(["namespaces", "requests"]);
  });

  // Fails when Decline sends another request than the line's, or the list is not read again.
  it("declines a request and reads the list again", async () => {
    const fetchMock = stubNetwork([], [REQUEST]);
    seed(holder(), [member("eng", "writer")]);
    render(<LabelledOutputsPanel />);
    await screen.findByRole("list", { name: "Publication requests" });
    await userEvent.click(screen.getByRole("button", { name: "Decline" }));
    await vi.waitFor(() =>
      expect(calls(fetchMock, "memory.publish_decline")).toEqual([
        expect.objectContaining({ org: "acme", request_id: "req-1" }),
      ]),
    );
    await vi.waitFor(() =>
      expect(calls(fetchMock, "governance.labelled_list").filter((b) => b.view === "requests")).toHaveLength(2),
    );
  });

  // Fails when the Review queue badge keeps whoami's count once the list says otherwise, or
  // still counts a request after its decline.
  it("counts the listed requests on the badge", async () => {
    const listed = [REQUEST, { ...REQUEST, request_id: "req-2" }];
    const fetchMock = stubNetwork([], listed);
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      if (url.endsWith("/v1/memory.publish_decline")) {
        listed.splice(0, 1);
        return ok({ declined: true });
      }
      if (url.endsWith("/v1/governance.labelled_list"))
        return ok({ ...empty, view: body.view, requests: body.view === "requests" ? [...listed] : [] });
      return ok({});
    });
    seed(holder({ publication_requests: 5 }), [member("eng", "writer")], {
      overCap: false,
      newAgents: 0,
      publicationRequests: 5,
    });
    render(<LabelledOutputsPanel />);
    await screen.findByRole("list", { name: "Publication requests" });
    await vi.waitFor(() => expect(useStore.getState().requestsListed).toBe(2));
    expect(useStore.getState().adminBadges?.publicationRequests).toBe(2);
    await userEvent.click(screen.getAllByRole("button", { name: "Decline" })[0]);
    await vi.waitFor(() => expect(useStore.getState().adminBadges?.publicationRequests).toBe(1));
    expect(useStore.getState().requestsListed).toBe(1);
    // A whoami read anew counts them afresh.
    act(() => useStore.getState().setWhoami(holder({ publication_requests: 1 })));
    expect(useStore.getState().requestsListed).toBeNull();
  });

  // Fails when Publish opens a preview of another row or target than the request's.
  it("opens the row's preview for its target from a line", async () => {
    const fetchMock = stubNetwork([], [REQUEST]);
    seed(holder(), [member("eng", "writer")]);
    render(<LabelledOutputsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Publish to eng…" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish to eng" });
    expect(await within(dialog).findByText(/up to 2 of them will read it/)).toBeVisible();
    expect(calls(fetchMock, "memory.update_by_id")[0]).toMatchObject({
      memory_id: REQUEST.memory_id,
      disclosure: { target: "eng" },
      dry_run: true,
    });
  });

  // Fails when the page opens on Rows while the requests are all its badge counts, or on
  // Requests while labelled outputs wait too.
  it("lands on Requests when they are all the badge counts", async () => {
    stubNetwork([{ namespace: "legal", role: "declassify", pending: 0 }], [REQUEST]);
    seed(holder({ declassifies: true }), [member("eng", "writer")], { overCap: false, newAgents: 0, labelled: 0 });
    render(<LabelledOutputsPanel />);
    expect(await screen.findByRole("list", { name: "Publication requests" })).toBeVisible();
    cleanup();

    stubNetwork([{ namespace: "legal", role: "declassify", pending: 2 }], [REQUEST]);
    seed(holder({ declassifies: true }), [member("eng", "writer")], { overCap: false, newAgents: 0, labelled: 2 });
    render(<LabelledOutputsPanel />);
    expect(await screen.findByText("Label namespace")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Publication requests" })).toBeNull();
  });

  // Fails when a link that asks for the Requests (a request's worklist entry) lands on Rows
  // while labelled outputs wait too, or when a pick of another list keeps the address on them.
  it("opens on Requests when the address asks for them", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=labelled&labelled_view=requests");
    stubNetwork([{ namespace: "legal", role: "declassify", pending: 2 }], [REQUEST]);
    seed(holder({ declassifies: true }), [member("eng", "writer")], { overCap: false, newAgents: 0, labelled: 2 });
    render(<LabelledOutputsPanel />);
    expect(await screen.findByRole("list", { name: "Publication requests" })).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Rows" }));
    expect(await screen.findByText("Label namespace")).toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get("labelled_view")).toBeNull();
  });

  // Fails when no request is shown as a list, or as something to do.
  it("says when no one asks", async () => {
    stubNetwork([], []);
    seed(holder({ publication_requests: 0 }), [member("eng", "writer")]);
    render(<LabelledOutputsPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Requests" }));
    expect(await screen.findByText(NO_REQUESTS)).toBeVisible();
  });

  // Each role whose whoami counts requests naming it lands on them.
  it("lists the requests to every role they name", async () => {
    stubNetwork([], [REQUEST]);
    const panel = () => {
      const s = useStore.getState();
      useStore.setState({
        identity: { org: "acme", namespace: "team", agent: "loom-ui" },
        whoami: s.whoami && { ...s.whoami, publication_requests: 1 },
        adminBadges: null,
      });
      return <LabelledOutputsPanel />;
    };
    await renderAsRoles(panel, ["viewer", "writer", "admin"], async () => {
      expect(await screen.findByRole("list", { name: "Publication requests" })).toBeVisible();
    });
  });
});
