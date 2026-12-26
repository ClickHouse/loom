/**
 * The Trackers list offers one "Edit audience" per tracker to a caller who administers one
 * of its private namespaces, whatever the source's other verbs say, and a check lists each
 * private namespace's audience, a failing one in the danger tone. A tracker on Loom's store
 * says what it reads and offers only the verbs that serve it, and any tracker previews one
 * item as agents read it.
 */
import { cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { TrackerSource, TrackerSourceNamespace } from "../lib/trackerSources";
import { useStore } from "../lib/state";
import { TrackersPanel } from "./TrackersPanel";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, checkTrackerSource: vi.fn(), setTrackerAudience: vi.fn(), trackerItem: vi.fn() };
});
vi.mock("../components/Toast", () => ({ toast: vi.fn() }));
import { checkTrackerSource, setTrackerAudience, trackerItem } from "../api";
import { TRACKER_PREVIEW_FIELDS } from "../lib/trackerSources";

function ns(over: Partial<TrackerSourceNamespace> = {}): TrackerSourceNamespace {
  return {
    namespace: "tracker-acme",
    kind: "tracker",
    visibility: "private",
    repos: ["Acme/widgets"],
    classification: "standard",
    join_policy: "open",
    registered: true,
    member_role: "viewer",
    pending_role: "",
    ...over,
  };
}

function src(namespaces: TrackerSourceNamespace[]): TrackerSource {
  return {
    name: "acme",
    host: "db.example.com",
    port: 8443,
    database: "loom_tracker",
    configured: true,
    origin: "registry",
    contract: { ok: true, summary: "ok", checked_at: "", optional_present: [], features: {} },
    breaker: { state: "CLOSED", consecutive_failures: 0 },
    freshness: { issues: 3, prs: 4, last_refresh_at: "" },
    namespaces,
  };
}

const PRIVATE = ns({
  namespace: "tracker-acme-private",
  classification: "restricted",
  member_role: "admin",
  audience_declared: false,
});

function panel(s: TrackerSource, roles: string[]) {
  useStore.setState({ whoami: { authenticated: true, subject: "ann", org: "dev", roles } });
  render(
    <main>
      <TrackersPanel org="dev" sources={[s]} selfService loading={false} onAdd={() => {}} onChanged={() => {}} />
    </main>,
  );
}

describe("Edit audience on the Trackers list", () => {
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null });
  });

  it("is one button for the admin of a private namespace who cannot manage the tracker, and opens the dialog", async () => {
    panel(src([ns(), PRIVATE, ns({ namespace: "tracker-acme-ops", classification: "restricted" })]), ["admin"]);
    expect(screen.queryByRole("button", { name: "Edit mapping" })).toBeDisabled();
    expect(screen.getAllByRole("button", { name: "Edit audience" })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Edit audience" }));
    const dialog = await screen.findByRole("dialog", { name: /Edit audience · acme/ });
    // one namespace to choose: named, no picker
    expect(within(dialog).queryByRole("radiogroup", { name: "Private namespace" })).toBeNull();
    expect(within(dialog).getByText("tracker-acme-private")).toBeInTheDocument();
    expect(setTrackerAudience).not.toHaveBeenCalled();
  });

  it.each([
    ["no private namespace", [ns({ member_role: "admin" })], ["admin"]],
    ["admin held without an admin-role token", [PRIVATE], ["writer"]],
    ["a private namespace it does not administer", [ns({ ...PRIVATE, member_role: "writer" })], ["admin"]],
  ])("is not offered with %s", (_, namespaces, roles) => {
    panel(src(namespaces), roles);
    expect(screen.queryByRole("button", { name: "Edit audience" })).toBeNull();
  });

  it("a check lists each private namespace's audience, a failing one in the danger tone", async () => {
    vi.mocked(checkTrackerSource).mockResolvedValueOnce({
      name: "acme",
      database: "loom_tracker",
      reachable: true,
      contract: { ok: true, summary: "ok", database: "loom_tracker" },
      audiences: [
        {
          namespace: "tracker-acme-ops",
          declared: true,
          ok: true,
          problem: "",
          containers: 2,
          values: 1,
          tables: { support_cases: "containers+values" },
          unmatched_containers: [],
          unmatched_count: 1,
          notes: ["values match nothing in slack_threads: it has no audience column"],
        },
        {
          namespace: "tracker-acme-private",
          declared: false,
          ok: false,
          problem:
            "private namespace tracker-acme-private declares no audience; it serves nothing until a namespace admin declares one",
          containers: 0,
          values: 0,
          tables: {},
          unmatched_containers: [],
          unmatched_count: 0,
          notes: [],
        },
      ],
    });
    panel(src([PRIVATE]), ["admin"]);
    fireEvent.click(screen.getByRole("button", { name: "Check now" }));
    const list = await screen.findByRole("list", { name: "Private namespaces' audiences" });
    const [ops, priv] = within(list).getAllByRole("listitem");
    expect(within(ops).getByText("2 containers, 1 value")).toBeInTheDocument();
    expect(within(ops).getByText("support_cases: by container and audience value")).toBeInTheDocument();
    // a viewer of the namespace gets the count, not the names
    expect(within(ops).getByText("1 declared container no row carries")).toBeInTheDocument();
    expect(within(ops).getByText(/values match nothing in slack_threads/)).toBeInTheDocument();
    expect(within(priv).getByText(/tracker-acme-private declares no audience/)).toHaveClass("text-danger");
  });

  it("a check says what item ids follow and counts the dangling edges, in the warning tone", async () => {
    vi.mocked(checkTrackerSource).mockResolvedValueOnce({
      name: "acme",
      database: "loom_tracker",
      reachable: true,
      contract: { ok: true, summary: "ok", database: "loom_tracker" },
      id_basis: "source_id",
      id_note: "ids follow source_id; moves need item_aliases",
      dangling_edges: { sampled: 9, dangling: 2, by_reason: { issue: 1, change: 1 }, note: "" },
    });
    panel(src([PRIVATE]), ["admin"]);
    fireEvent.click(screen.getByRole("button", { name: "Check now" }));
    const list = await screen.findByRole("list", { name: "Item ids" });
    expect(within(list).getByText("ids follow source_id; moves need item_aliases")).toBeInTheDocument();
    expect(within(list).getByText("dangling edges: 2 of 9 sampled (change 1, issue 1)")).toHaveClass("text-warn");
  });
});

const ADMIN = ns({ member_role: "admin" });

function loomRow(over: Partial<TrackerSource> = {}): TrackerSource {
  return {
    ...src([ADMIN]),
    host: "",
    port: 0,
    database: "",
    freshness: {},
    mode: "loom",
    mapping: null,
    store: "loom",
    store_spec: { read_namespaces: ["a", "b"] },
    ...over,
  };
}

describe("a tracker on Loom's store in the Trackers list", () => {
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null });
    vi.mocked(trackerItem).mockReset();
    vi.mocked(checkTrackerSource).mockReset();
  });

  it("says what it reads, is ready, and offers Check now, Store… and Retire only", () => {
    panel(loomRow(), ["admin"]);
    const row = screen.getByRole("listitem");
    expect(within(row).getByText(/Loom's store · reads a, b/)).toBeInTheDocument();
    expect(within(row).getByText("ready")).toBeInTheDocument();
    for (const name of ["Check now", "Store…", "Retire"])
      expect(within(row).getByRole("button", { name })).toBeEnabled();
    for (const name of ["Edit mapping", "Rotate credential"])
      expect(within(row).queryByRole("button", { name })).toBeNull();
    expect(within(row).queryByText("—")).toBeNull(); // no database line
    expect(within(row).queryByText("Nothing fills it yet")).toBeNull();
  });

  it("reads as Loom's store without the spec, names the database it keeps for switching back, and rotates its credential", () => {
    panel(loomRow({ store_spec: undefined, host: "db.example.com", database: "team_db" }), ["admin"]);
    const row = screen.getByRole("listitem");
    expect(
      within(row).getByText(/· Loom's store · keeps team_db on db.example.com for switching back/),
    ).toBeInTheDocument();
    expect(within(row).queryByText(/reads/)).toBeNull();
    expect(within(row).getByRole("button", { name: "Rotate credential" })).toBeEnabled();
    expect(within(row).queryByRole("button", { name: "Edit mapping" })).toBeNull();
  });

  it("an external tracker keeps Edit mapping, Rotate credential, Store… and its mode text", () => {
    panel({ ...src([ADMIN]), mode: "mapping", store: "external" }, ["admin"]);
    const row = screen.getByRole("listitem");
    for (const name of ["Edit mapping", "Rotate credential", "Store…"])
      expect(within(row).getByRole("button", { name })).toBeEnabled();
    expect(within(row).getByText(/your tables, mapped/)).toBeInTheDocument();
  });

  it("a check of it lists what it holds; an external check lists none", async () => {
    vi.mocked(checkTrackerSource).mockResolvedValueOnce({
      name: "acme",
      database: "",
      reachable: true,
      contract: { ok: true, summary: "ok", mode: "loom" },
      store: "loom",
      health: {
        items: { issue: 6, change: 4 },
        ids_follow_addresses: 2,
        columns: { state: 0.5 },
        links: { fixes: 3 },
        unreadable_namespaces: 1,
      },
    });
    panel(loomRow(), ["admin"]);
    fireEvent.click(screen.getByRole("button", { name: "Check now" }));
    const held = await screen.findByRole("list", { name: "What it holds" });
    expect(
      within(held)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([
      "Items: 6 issues, 4 change requests",
      "2 items have no stable id yet; their ids follow their addresses until the next sync",
      "state: 50% of items",
      "fixes: 3 links",
      "1 read namespace is outside your access",
    ]);
    cleanup();
    vi.mocked(checkTrackerSource).mockResolvedValueOnce({
      name: "acme",
      database: "loom_tracker",
      reachable: true,
      contract: { ok: true, summary: "ok" },
      store: "external",
      health: null,
    });
    panel(src([ADMIN]), ["admin"]);
    fireEvent.click(screen.getByRole("button", { name: "Check now" }));
    await screen.findByRole("list", { name: "Views, table by table" });
    expect(screen.queryByRole("list", { name: "What it holds" })).toBeNull();
  });

  it("previews exactly the preview fields of an item, in the namespace chosen, and the source it was synced from", async () => {
    vi.mocked(trackerItem).mockResolvedValueOnce({
      items: [
        {
          number: 7,
          kind: "issue",
          state: "open",
          is_merged: false,
          title: "Widget fails",
          author: "ann",
          opened_at: "2026-01-02T00:00:00Z",
          closed_at: "",
          url: "https://code.example.com/acme/widgets/issues/7",
          tracker: {} as never,
          line: "[qa] #7",
          evidence: { synced_from: { name: "widgets-sync" } },
        },
      ],
      unknown: [],
      tracker_unavailable: false,
    });
    panel(loomRow({ namespaces: [ADMIN, ns({ namespace: "tracker-acme-ops" })] }), ["admin"]);
    fireEvent.click(screen.getByRole("button", { name: "Preview item" }));
    const group = screen.getByRole("group", { name: "Preview an item of acme" });
    const choices = within(group).getAllByRole("radio");
    expect(choices.map((r) => r.getAttribute("aria-label"))).toEqual(["tracker-acme", "tracker-acme-ops"]);
    expect(choices[0]).toBeChecked();
    fireEvent.click(choices[1]);
    fireEvent.change(within(group).getByLabelText("Number"), { target: { value: "7" } });
    fireEvent.click(within(group).getByRole("button", { name: "Preview" }));
    expect(await within(group).findByText("Widget fails")).toBeInTheDocument();
    expect(trackerItem).toHaveBeenCalledWith({ org: "dev", namespace: "tracker-acme-ops" }, [7]);
    const terms = within(group)
      .getAllByRole("term")
      .map((t) => t.textContent);
    expect(terms).toEqual([...TRACKER_PREVIEW_FIELDS, "synced from"]);
    expect(within(group).getByText("widgets-sync")).toBeInTheDocument();
  });

  it("names the number it looked up when the tracker has no such item, whatever the field holds since", async () => {
    vi.mocked(trackerItem).mockResolvedValueOnce({ items: [], unknown: [41], tracker_unavailable: false });
    panel(src([ADMIN]), ["admin"]);
    fireEvent.click(screen.getByRole("button", { name: "Preview item" }));
    const group = screen.getByRole("group", { name: "Preview an item of acme" });
    const number = within(group).getByLabelText("Number");
    fireEvent.change(number, { target: { value: "41" } });
    fireEvent.click(within(group).getByRole("button", { name: "Preview" }));
    expect(await within(group).findByText("The tracker has no item 41.")).toBeInTheDocument();
    fireEvent.change(number, { target: { value: "42" } });
    expect(within(group).getByText("The tracker has no item 41.")).toBeInTheDocument();
  });

  it("with one namespace the preview's namespace choice is disabled", () => {
    panel(src([ADMIN]), ["admin"]);
    fireEvent.click(screen.getByRole("button", { name: "Preview item" }));
    const group = screen.getByRole("group", { name: "Preview an item of acme" });
    const [only] = within(group).getAllByRole("radio");
    expect(only).toBeDisabled();
    expect(only).toBeChecked();
  });
});
