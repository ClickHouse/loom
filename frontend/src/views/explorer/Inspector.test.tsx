import { act, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { axeViolations } from "../../test/axe";
import { entityTypes, listFacts, searchMemory } from "../../api";
import { NotAppliedError } from "../../lib/notApplied";
import { Inspector } from "./Inspector";
import { fromClosure, fromTraverse } from "./model";
import { expandNotice } from "./notices";

// The inspector carries one polite live region for the last expand's result. It is
// present (empty) before there is anything to say, it reads the line under the node it is
// about, it names the node when another is selected, and the pane passes axe with it
// showing.

const facts: { rows: unknown[] } = { rows: [] };
vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    listFacts: vi.fn(async () => facts),
    searchMemory: vi.fn(async () => ({ results: [], embedding_model: "test" })),
    entityTypes: vi.fn(async () => ({
      types: [
        { kind: "entity_type", name: "service", parent_type: "" },
        { kind: "entity_type", name: "microservice", parent_type: "service" },
      ],
      counts: null,
      countsApplied: true,
    })),
  };
});

const identity = { org: "dev", namespace: "bench", agent: "*" };
const model = fromTraverse({
  seed: "logical",
  seed_community_id: null,
  truncated: false,
  nodes: [
    {
      entity: "mergetree",
      hop: 1,
      cumulative_weight: 0,
      via_co_occur: 12,
      via_relation: "",
      via_direction: "",
      community_id: null,
      path: ["logical", "mergetree"],
    },
    {
      entity: "keeper",
      hop: 1,
      cumulative_weight: 0,
      via_co_occur: 4,
      via_relation: "",
      via_direction: "",
      community_id: null,
      path: ["logical", "keeper"],
    },
  ],
});

// A walk over `owns` from acme: bob owns acme, stored as `acme owned_by bob`.
const owned = fromTraverse({
  seed: "acme",
  seed_community_id: null,
  truncated: false,
  nodes: [
    {
      entity: "bob",
      hop: 1,
      cumulative_weight: 0,
      via_co_occur: 5,
      via_relation: "owns",
      via_direction: "in",
      via_inverse: true,
      read_from: "owned_by",
      community_id: null,
      path: ["acme", "bob"],
    },
  ],
});

function inspector(props: Partial<Parameters<typeof Inspector>[0]> = {}) {
  return (
    <Inspector
      identity={identity}
      model={model}
      selection={{ kind: "node", entity: "mergetree" }}
      taxonomy={null}
      hasCommunities={false}
      communityLabel={() => "unclustered"}
      asOf=""
      typed={false}
      hops={2}
      provenance={new Set()}
      memoryTypes={new Set()}
      tags={new Set()}
      pinned={new Set()}
      collapsed={new Set()}
      hasChildren={() => false}
      expanding={null}
      onWalk={() => undefined}
      onPath={() => undefined}
      onSelect={() => undefined}
      onExpand={() => undefined}
      onPin={() => undefined}
      onCollapse={() => undefined}
      onOpenMemory={() => undefined}
      {...props}
    />
  );
}

function mount(props: Partial<Parameters<typeof Inspector>[0]> = {}) {
  return render(inspector(props));
}

/** The notice region: the pane's loaders are status regions too, but not polite live ones. */
function noticeRegion() {
  const region = screen.getAllByRole("status").find((el) => el.getAttribute("aria-live") === "polite");
  if (!region) throw new Error("no notice region");
  return region;
}

describe("Inspector notice region", () => {
  it("exists, empty, before any expand", () => {
    mount();
    const region = noticeRegion();
    expect(region).toHaveAttribute("aria-live", "polite");
    expect(region).toHaveTextContent("");
  });

  it("reads a result that changed nothing under the selected node, and passes axe", async () => {
    const { container } = mount({ notice: expandNotice({ entity: "mergetree", added: 0, known: 3, capped: false }) });
    expect(noticeRegion()).toHaveTextContent("Expanded: 0 new within one hop · 3 already shown");
    expect(noticeRegion().textContent).not.toContain("mergetree");
    expect(screen.getByRole("complementary", { name: "Inspector" })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names the node when the selection is elsewhere or empty", async () => {
    const notice = expandNotice({ entity: "keeper", added: 7, known: 0, capped: false });
    const { container, unmount } = mount({ notice });
    expect(noticeRegion()).toHaveTextContent("keeper — Expanded: +7");
    expect(await axeViolations(container)).toEqual([]);
    unmount();
    const empty = mount({ notice, selection: null });
    expect(noticeRegion()).toHaveTextContent("keeper — Expanded: +7");
    expect(screen.getByRole("heading", { name: "Reading the graph" })).toBeInTheDocument();
    expect(await axeViolations(empty.container)).toEqual([]);
  });

  it("a failed expand is read in the danger tone", () => {
    mount({ notice: { entity: "mergetree", line: "Expand failed: offline", toast: "x", tone: "error" } });
    const region = noticeRegion();
    expect(region).toHaveTextContent("Expand failed: offline");
    expect(region.className).toContain("text-danger");
  });
});

describe("Inspector links", () => {
  it("draws its in-text actions as Click UI links at the pane's 12 px", async () => {
    const onSelect = vi.fn();
    mount({ selection: { kind: "node", entity: "mergetree" }, onSelect });
    const reached = screen.getAllByRole("button", { name: "co-mentioned 12× with logical" });
    for (const b of reached) expect(b.className).toMatch(/\blink_size_sm/);
    reached[0].click();
    expect(onSelect).toHaveBeenCalled();
  });
});

// A list of more than 20 shows the first 20 and "Show all N": an edge reads
// its rows in both directions, up to 24.
describe("Inspector lists", () => {
  it("an edge's rows over 20 show the first 20 and Show all N", async () => {
    // Each direction answers its own rows, as the server does, so no row is drawn twice under
    // one key.
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    vi.mocked(listFacts).mockImplementation(async (_id, opts = {}) => ({
      rows: Array.from({ length: 12 }, (_, i) => ({
        subject: opts.subject ?? "logical",
        relation: "mentions",
        object: `${opts.object ?? "mergetree"}-${i}`,
        co_occur: 1,
        provenance: "",
        last_seen: "",
        stale: false,
        source_keys: [],
        sources: [],
      })),
      truncated: false,
    }));
    const view = mount({ selection: { kind: "edge", parent: "logical", child: "mergetree" } });
    // Both directions: 24 rows.
    await waitFor(() => expect(screen.getByRole("button", { name: "Show all 24" })).toBeInTheDocument());
    const list = () => screen.getAllByRole("listitem").filter((li) => li.textContent?.includes("mentions"));
    expect(list()).toHaveLength(20);
    await userEvent.click(screen.getByRole("button", { name: "Show all 24" }));
    expect(list()).toHaveLength(24);
    // The button went with the cap: focus is in the first row it hid.
    await waitFor(() => expect(list()[20].contains(document.activeElement)).toBe(true));
    // Another edge starts capped again.
    view.rerender(inspector({ selection: { kind: "edge", parent: "logical", child: "keeper" } }));
    await waitFor(() => expect(screen.getByText(/keeper-0/)).toBeInTheDocument());
    expect(list()).toHaveLength(20);
    expect(screen.getByRole("button", { name: "Show all 24" })).toBeInTheDocument();
    expect(error.mock.calls.filter((c) => String(c[0]).includes("same key"))).toEqual([]);
    error.mockRestore();
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });
});

// A fact stored both ways, `bob owns acme` and `acme owned_by bob`, is one fact: each read
// of the edge's ends finds one of its rows, and the server serves both as `bob owns acme`.
describe("Inspector facts read from an inverse", () => {
  const row = (fields: Record<string, unknown>) => ({
    subject: "bob",
    relation: "owns",
    object: "acme",
    co_occur: 2,
    provenance: "extracted",
    last_seen: "2026-11-01T00:00:00Z",
    stale: false,
    source_keys: [],
    sources: [],
    ...fields,
  });

  it("lists an edge's fact once, summed, and marks what it is read from", async () => {
    vi.mocked(listFacts).mockImplementation(async (_id, opts = {}) =>
      opts.subject === "bob"
        ? ({ rows: [row({})], truncated: false } as never)
        : ({
            rows: [row({ co_occur: 3, via_inverse: true, read_from: "owned_by", relation_stored: "own_by" })],
            truncated: false,
          } as never),
    );
    mount({ selection: { kind: "edge", parent: "acme", child: "bob" }, model: owned });
    await waitFor(() => expect(screen.getAllByText("read from owned by")).toHaveLength(1));
    const listed = screen.getAllByRole("listitem").filter((li) => li.textContent?.includes("owns"));
    expect(listed).toHaveLength(1);
    expect(listed[0]).toHaveTextContent("5×");
    // The stored verb is the API's alone.
    expect(document.body).not.toHaveTextContent("own_by");
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });

  it("names the inverse an edge of the walk is read from", async () => {
    mount({ selection: { kind: "edge", parent: "acme", child: "bob" }, model: owned, typed: true });
    const detail = await screen.findByLabelText("Edge detail");
    expect(detail).toHaveTextContent("owns (read from owned by)");
  });

  it("names the inverse the edge that reached a node is read from", () => {
    mount({ selection: { kind: "node", entity: "bob" }, model: owned, typed: true });
    expect(screen.getByLabelText("Node detail")).toHaveTextContent("owns (read from owned by) with acme");
  });
});

// A source row of a deleted memory is named in words: the struck key alone reads the same
// for a superseded row.
describe("Inspector sources", () => {
  const fact = (sources: { memory_key: string; status: string }[], stale: boolean) => ({
    subject: "mergetree",
    relation: "uses",
    object: "keeper",
    co_occur: 1,
    provenance: "",
    last_seen: "",
    stale,
    source_keys: sources.map((s) => s.memory_key),
    sources,
  });
  const serve = (rows: unknown[]) =>
    vi.mocked(listFacts).mockImplementation(async () => ({ rows, truncated: false }) as never);

  it("leaves blank sources and search hits readable without opening a wildcard memory", async () => {
    vi.mocked(listFacts).mockResolvedValueOnce({
      rows: [
        fact(
          [
            { memory_key: "", status: "active" },
            { memory_key: "notes/kept", status: "active" },
          ],
          false,
        ),
      ],
      truncated: false,
    });
    const row = { memory_type: "semantic", distance: 0, similarity: 1, rank_score: 1, confidence: 1 };
    vi.mocked(searchMemory).mockResolvedValueOnce({
      embedding_model: "test",
      results: [
        { ...row, memory_key: "", content_excerpt: "Keep receipts" },
        {
          ...row,
          memory_key: "team/terms",
          agent: "ops",
          user_id: "-",
          session_id: "-",
          content_excerpt: "Read the terms",
        },
      ],
    });
    const onOpenMemory = vi.fn();
    const { container } = mount({ onOpenMemory });
    const user = userEvent.setup();
    const excerpt = await screen.findByText("Keep receipts");
    expect(excerpt.closest("button")).toBeNull();
    expect(screen.getAllByText("No key to open")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Open in Memories (no memory key)" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Open (active)" })).toBeNull();
    await user.click(excerpt);
    expect(onOpenMemory).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Open notes/kept (active)" }));
    await user.click(screen.getByText("Read the terms"));
    expect(onOpenMemory.mock.calls).toEqual([
      ["notes/kept"],
      ["team/terms", { identity: { ...identity, agent: "ops", user_id: "-", session_id: "-" } }],
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows a passage preview without opening it as a memory, even when it has a writer", async () => {
    const passage = "chunk:handoff:evening:0";
    vi.mocked(listFacts).mockResolvedValueOnce({
      rows: [fact([{ memory_key: passage, status: "active" }], false)],
      truncated: false,
    });
    const row = {
      memory_type: "episodic",
      distance: 0,
      similarity: 1,
      rank_score: 1,
      confidence: 1,
      agent: "dispatch",
      user_id: "u",
      session_id: "handoff:evening",
    };
    vi.mocked(searchMemory).mockResolvedValueOnce({
      embedding_model: "test",
      results: [
        {
          ...row,
          source: "chunk",
          namespace: "field",
          memory_key: passage,
          content_excerpt: "The truck has left the gate",
        },
        { ...row, source: "fact", memory_key: "yard/truck", content_excerpt: "Check the next truck" },
      ],
    });
    const onOpenMemory = vi.fn();
    const { container } = mount({ onOpenMemory });
    const user = userEvent.setup();
    const excerpt = await screen.findByText("The truck has left the gate");
    expect(excerpt.closest("button")).toBeNull();
    expect(screen.getByText("Passage preview")).toBeVisible();
    expect(screen.getByText("field")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Open " + passage + " (active)" })).toBeNull();
    expect(screen.getByRole("button", { name: "Open in Memories (passage preview only)" })).toBeDisabled();
    await user.click(excerpt);
    expect(onOpenMemory).not.toHaveBeenCalled();
    await user.click(screen.getByText("Check the next truck"));
    expect(onOpenMemory.mock.calls).toEqual([
      ["yard/truck", { identity: { ...identity, agent: "dispatch", user_id: "u", session_id: "handoff:evening" } }],
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it.each([
    ["summary", "Session summary"],
    ["entity_summary", "Entity summary"],
    ["observation", "Observation preview"],
    ["record", "Record preview"],
    ["computed", "Calculated result"],
    ["derived", "Calculated result"],
  ])("keeps the %s excerpt separate from a saved memory with the same key", async (source, label) => {
    const row = {
      memory_key: "summary:s1",
      memory_type: "semantic",
      distance: 0,
      similarity: 1,
      rank_score: 1,
      confidence: 1,
    };
    vi.mocked(searchMemory).mockResolvedValueOnce({
      embedding_model: "test",
      results: [
        { ...row, source, content_excerpt: "Combined results" },
        { ...row, source: "fact", agent: "notes", user_id: "-", session_id: "-", content_excerpt: "Meeting plan" },
      ],
    });
    const onOpenMemory = vi.fn();
    mount({ onOpenMemory });
    const user = userEvent.setup();
    const excerpt = await screen.findByText("Combined results");
    expect(excerpt.closest("button")).toBeNull();
    expect(screen.getByText(label)).toBeVisible();
    expect(screen.getByRole("button", { name: /Open in Memories/ })).toBeDisabled();
    await user.click(excerpt);
    expect(onOpenMemory).not.toHaveBeenCalled();
    await user.click(screen.getByText("Meeting plan"));
    expect(onOpenMemory).toHaveBeenCalledExactlyOnceWith("summary:s1", {
      identity: { ...identity, agent: "notes", user_id: "-", session_id: "-" },
    });
  });

  it.each([
    { agent: "", user_id: "", session_id: "" },
    { agent: "*", user_id: "-", session_id: "-" },
    { agent: "ops", user_id: "owner", session_id: "" },
    { agent: "_shared", user_id: "-", session_id: "-" },
  ])("keeps an unverified writer in preview for $agent and $user_id", async (writer) => {
    const row = {
      memory_key: "shared",
      memory_type: "semantic",
      distance: 0,
      similarity: 1,
      rank_score: 1,
      confidence: 1,
    };
    vi.mocked(searchMemory).mockResolvedValueOnce({
      embedding_model: "test",
      results: [
        { ...row, ...writer, content_excerpt: "Writer missing" },
        { ...row, agent: "", user_id: "-", session_id: "-", content_excerpt: "Known unnamed writer" },
      ],
    });
    const onOpenMemory = vi.fn();
    mount({ onOpenMemory });
    const user = userEvent.setup();
    const excerpt = await screen.findByText("Writer missing");
    expect(excerpt.closest("button")).toBeNull();
    expect(
      screen.getByText(writer.agent === "_shared" ? "Shared memory preview" : /Couldn’t verify the writer/),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: /Open in Memories/ })).toBeDisabled();
    await user.click(excerpt);
    expect(onOpenMemory).not.toHaveBeenCalled();
    await user.click(screen.getByText("Known unnamed writer"));
    expect(onOpenMemory).toHaveBeenCalledExactlyOnceWith("shared", {
      identity: { ...identity, agent: "", user_id: "-", session_id: "-" },
    });
  });

  it("opens a team-wide result under the recorded namespace identity", async () => {
    const writer = { agent: "-", user_id: "-", session_id: "-" };
    vi.mocked(searchMemory).mockResolvedValueOnce({
      embedding_model: "test",
      results: [
        {
          ...writer,
          memory_key: "tips/queues",
          memory_type: "semantic",
          distance: 0,
          similarity: 1,
          rank_score: 1,
          confidence: 1,
          content_excerpt: "Check the queue before a rollout",
        },
      ],
    });
    const onOpenMemory = vi.fn();
    mount({ onOpenMemory });
    const user = userEvent.setup();
    const excerpt = await screen.findByText("Check the queue before a rollout");
    await user.click(excerpt);
    await user.click(screen.getByRole("button", { name: /Open in Memories/ }));
    const target = { identity: { ...identity, ...writer } };
    expect(onOpenMemory.mock.calls).toEqual([
      ["tips/queues", target],
      ["tips/queues", target],
    ]);
  });

  it("opens each Graph search result with its writer, including the first result", async () => {
    const row = {
      memory_type: "semantic",
      memory_key: "shared",
      distance: 0,
      similarity: 1,
      rank_score: 1,
      confidence: 1,
    };
    vi.mocked(searchMemory).mockResolvedValueOnce({
      embedding_model: "test",
      results: [
        { ...row, agent: "ops", user_id: "owner", session_id: "week", content_excerpt: "Call the carrier" },
        {
          ...row,
          namespace: "planning",
          agent: "",
          user_id: "-",
          session_id: "-",
          content_excerpt: "Check the calendar",
        },
      ],
    });
    const onOpenMemory = vi.fn();
    mount({ onOpenMemory });
    const user = userEvent.setup();
    const second = await screen.findByText("Check the calendar");
    await user.click(screen.getByRole("button", { name: "Open in Memories: shared" }));
    await user.click(second);
    expect(onOpenMemory.mock.calls).toEqual([
      ["shared", { identity: { ...identity, agent: "ops", user_id: "owner", session_id: "week" } }],
      ["shared", { identity: { ...identity, namespace: "planning", agent: "", user_id: "-", session_id: "-" } }],
    ]);
  });

  it("labels a deleted source beside its key, and no other source", async () => {
    serve([
      fact(
        [
          { memory_key: "notes/gone", status: "deleted" },
          { memory_key: "notes/kept", status: "active" },
        ],
        false,
      ),
    ]);
    const { container } = mount();
    const gone = await screen.findByRole("button", { name: "Open notes/gone (deleted)" });
    expect(gone.nextElementSibling).toHaveTextContent(/^deleted$/);
    expect(screen.getByRole("button", { name: "Open notes/kept (active)" }).nextElementSibling).toBeNull();
    expect(screen.getAllByText("deleted")).toHaveLength(1);
    expect(await axeViolations(container)).toEqual([]);
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });

  it("counts the deleted sources of a stale fact, and says nothing of them when there are none", async () => {
    serve([
      fact(
        [
          { memory_key: "notes/gone", status: "deleted" },
          { memory_key: "notes/old", status: "superseded" },
        ],
        true,
      ),
    ]);
    const view = mount();
    expect(await screen.findByText(/stale — 2 source rows, none active · 1 deleted/)).toBeInTheDocument();
    serve([fact([{ memory_key: "notes/old", status: "superseded" }], true)]);
    view.rerender(inspector({ selection: { kind: "node", entity: "keeper" } }));
    const line = await screen.findByText(/stale — 1 source row, none active/);
    expect(line).not.toHaveTextContent("deleted");
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });

  it("marks a fact another name of its entity states newer as not current, with the reason", async () => {
    serve([
      {
        ...fact([{ memory_key: "notes/acme", status: "active" }], false),
        current: false,
        not_current_reason: "globex is newer for works_at",
      },
    ]);
    mount();
    expect(await screen.findByText(/not current — globex is newer for works_at/)).toBeInTheDocument();
    // Its sources stay listed.
    expect(screen.getByRole("button", { name: "Open notes/acme (active)" })).toBeInTheDocument();
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });
});

describe("Inspector hints", () => {
  it("says how each typed fact was found, in the words its badge uses", async () => {
    mount();
    const about = await screen.findByRole("button", { name: "About Typed facts" });
    act(() => about.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "with how each was found (extracted, inferred or from a facet), when it was last seen and the source rows behind it.",
    );
  });

  it("says what a bracketed type is on a selected edge's rows, naming the end the edge is stored on", async () => {
    // The walk reached mergetree from another spelling of the seed: the hint names that
    // spelling, as the pane's header does.
    const spelled = fromTraverse({
      seed: "logical",
      seed_community_id: null,
      truncated: false,
      nodes: [
        {
          entity: "mergetree",
          hop: 1,
          cumulative_weight: 0,
          via_co_occur: 12,
          via_relation: "",
          via_direction: "",
          community_id: null,
          path: ["logic", "mergetree"],
        },
      ],
    });
    mount({ model: spelled, selection: { kind: "edge", parent: "logical", child: "mergetree" } });
    const about = await screen.findByRole("button", { name: "About Rows behind this edge" });
    act(() => about.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "The facts between logic and mergetree, in both directions. An entity with an accepted entity type has it after its name, in brackets.",
    );
  });
});

describe("Inspector failed reads", () => {
  it("says the facts and the memories failed to load, never that there are none, and Retry reads again", async () => {
    vi.mocked(listFacts).mockRejectedValueOnce(new Error("down"));
    vi.mocked(searchMemory).mockRejectedValueOnce(new Error("down"));
    mount();
    expect(await screen.findByText("Couldn't load the facts")).toBeInTheDocument();
    expect(screen.getByText("Couldn't load the memories")).toBeInTheDocument();
    expect(screen.queryByText(/No typed fact names this entity/)).toBeNull();
    const before = vi.mocked(listFacts).mock.calls.length;
    screen.getAllByRole("button", { name: "Retry" })[0].click();
    await waitFor(() => expect(vi.mocked(listFacts).mock.calls.length).toBeGreaterThan(before));
    await waitFor(() => expect(screen.queryByText("Couldn't load the facts")).toBeNull());
  });

  it("reads the selection again in another namespace, keeping nothing from the last one", async () => {
    const before = vi.mocked(listFacts).mock.calls.length;
    const view = mount();
    // This mount's own read, settled, before the switch.
    await waitFor(() => expect(vi.mocked(listFacts).mock.calls.length).toBeGreaterThan(before));
    expect(vi.mocked(listFacts).mock.calls.at(-1)?.[0]).toMatchObject({ namespace: "bench" });
    expect(await screen.findByText(/No typed fact names this entity/)).toBeInTheDocument();
    const read = vi.mocked(listFacts).mock.calls.length;
    view.rerender(inspector({ identity: { ...identity, namespace: "other" } }));
    // The last namespace's answer goes; the panel reads the new one.
    await waitFor(() => expect(screen.queryByText(/No typed fact names this entity/)).toBeNull());
    await waitFor(() => expect(vi.mocked(listFacts).mock.calls.length).toBeGreaterThan(read));
    expect(vi.mocked(listFacts).mock.calls.at(-1)?.[0]).toMatchObject({ namespace: "other" });
  });

  it("reads again when a new model lands while the selection's read is out", async () => {
    vi.mocked(listFacts).mockImplementationOnce(
      (_id, opts) =>
        new Promise((_, reject) =>
          opts?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))),
        ),
    );
    const before = vi.mocked(listFacts).mock.calls.length;
    const view = mount();
    await waitFor(() => expect(vi.mocked(listFacts).mock.calls.length).toBe(before + 1));
    view.rerender(inspector({ model: { ...model, nodes: new Map(model.nodes) } }));
    expect(await screen.findByText(/No typed fact names this entity/)).toBeInTheDocument();
    expect(screen.queryByText("Loading facts")).toBeNull();
  });

  it("keeps a failed read's error when an Expand or a re-walk hands it a new model for the same selection", async () => {
    vi.mocked(listFacts).mockRejectedValueOnce(new Error("down"));
    const view = mount();
    expect(await screen.findByText("Couldn't load the facts")).toBeInTheDocument();
    view.rerender(inspector({ model: { ...model, nodes: new Map(model.nodes) } }));
    // Past the panel's 250 ms beat before a read, so a read it started would have begun.
    await new Promise((r) => setTimeout(r, 300));
    expect(screen.getByText("Couldn't load the facts")).toBeInTheDocument();
    expect(screen.queryByText("Loading facts")).toBeNull();
  });
});

// An entity's accepted type (facts.list's subject_type and object_type) is named after the
// entity in each fact and after the selected entity's name; an untyped end, or a server a
// release behind that sends no type, shows none.
describe("Inspector entity types", () => {
  const typed = (subject_type?: string, object_type?: string) => ({
    subject: "mergetree",
    relation: "uses",
    object: "keeper",
    co_occur: 1,
    provenance: "",
    last_seen: "",
    stale: false,
    source_keys: [],
    sources: [],
    ...(subject_type === undefined ? {} : { subject_type }),
    ...(object_type === undefined ? {} : { object_type }),
  });
  const serve = (rows: unknown[]) =>
    vi.mocked(listFacts).mockImplementation(async () => ({ rows, truncated: false }) as never);
  /** The selected entity's name in the pane's heading. */
  const heading = (entity: string) => screen.getByText(entity, { selector: ".font-semibold" });

  it("names the other end's type in the fact and the selected entity's after its name", async () => {
    serve([typed("table_engine", "service")]);
    const { container } = mount();
    const keeper = await screen.findByRole("button", { name: "keeper" });
    expect(keeper.nextElementSibling).toHaveTextContent(/^\(service\)$/);
    expect(heading("mergetree")).toHaveTextContent(/^mergetree \(table_engine\)$/);
    expect(screen.getByLabelText("Node detail")).not.toHaveTextContent("table_engine");
    expect(await axeViolations(container)).toEqual([]);
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });

  it("names both ends' types in a selected edge's rows", async () => {
    vi.mocked(listFacts).mockImplementation(async (_id, opts = {}) =>
      opts.subject === "logical"
        ? ({ rows: [{ ...typed("concept", "table_engine"), subject: "logical", object: "mergetree" }] } as never)
        : ({ rows: [] } as never),
    );
    mount({ selection: { kind: "edge", parent: "logical", child: "mergetree" } });
    const logical = await screen.findByRole("button", { name: "logical" });
    expect(logical.nextElementSibling).toHaveTextContent(/^\(concept\)$/);
    const row = logical.closest("li") as HTMLElement;
    expect(row).toHaveTextContent("(table_engine)");
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });

  it("names no type for an untyped end or a server that sends none", async () => {
    serve([typed("", "")]);
    const view = mount();
    const keeper = await screen.findByRole("button", { name: "keeper" });
    expect(keeper.closest("li")).not.toHaveTextContent("(");
    expect(heading("mergetree")).toHaveTextContent(/^mergetree$/);
    serve([typed()]);
    view.rerender(inspector({ selection: { kind: "node", entity: "keeper" } }));
    const mergetree = await screen.findByRole("button", { name: "mergetree" });
    expect(mergetree.closest("li")).not.toHaveTextContent("(");
    expect(heading("keeper")).toHaveTextContent(/^keeper$/);
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });
});

// The node section's "Other end's type": the accepted types, read on the first open; a
// type reads the node as subject and as object, each with the other end's type, merged.
describe("Inspector other end's type", () => {
  const fact = (subject: string, object: string, type: { subject_type?: string; object_type?: string }) => ({
    subject,
    relation: "uses",
    object,
    co_occur: 1,
    provenance: "",
    last_seen: "",
    stale: false,
    source_keys: [],
    sources: [],
    ...type,
  });
  // Click UI's Select items carry no option role; they are addressed by value.
  const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);

  async function pick(value: string) {
    await userEvent.click(screen.getByRole("button", { name: "Other end's type" }));
    await waitFor(() => expect(item(value)).not.toBeNull());
    await userEvent.click(item(value) as HTMLElement);
  }

  it("reads the types on the first open and the node's facts on each side with the type, merged", async () => {
    vi.mocked(listFacts).mockImplementation(async (_id, opts = {}) => {
      if (opts.object_type) return { rows: [fact("mergetree", "keeper", { object_type: "service" })] } as never;
      if (opts.subject_type) return { rows: [fact("zookeeper", "mergetree", { subject_type: "service" })] } as never;
      return facts as never;
    });
    const before = vi.mocked(entityTypes).mock.calls.length;
    const { container } = mount();
    await screen.findByText(/No typed fact names this entity/);
    expect(entityTypes).toHaveBeenCalledTimes(before);
    await pick("microservice");
    expect(item("microservice")).toBeNull();
    expect(entityTypes).toHaveBeenCalledTimes(before + 1);
    // The select shows no count, so it asks for none.
    expect(vi.mocked(entityTypes).mock.lastCall?.[1]).toMatchObject({ counts: false });
    expect(await screen.findByRole("button", { name: "keeper" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "zookeeper" })).toBeInTheDocument();
    const reads = vi.mocked(listFacts).mock.calls.map(([, opts]) => opts);
    expect(reads).toContainEqual(expect.objectContaining({ subject: "mergetree", object_type: "microservice" }));
    expect(reads).toContainEqual(expect.objectContaining({ object: "mergetree", subject_type: "microservice" }));
    expect(await axeViolations(container)).toEqual([]);
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });

  it("names an option by its parent type and says when nothing links to the type", async () => {
    mount();
    await screen.findByText(/No typed fact names this entity/);
    await userEvent.click(screen.getByRole("button", { name: "Other end's type" }));
    await waitFor(() => expect(item("microservice")).toHaveTextContent("microservice, a kind of service"));
    await userEvent.click(item("service") as HTMLElement);
    expect(
      await screen.findByText("No typed fact links this entity to an entity of type service."),
    ).toBeInTheDocument();
  });

  it("shows the not-applied line in place of the list and keeps the type", async () => {
    vi.mocked(listFacts).mockImplementation(async (_id, opts = {}) => {
      if (opts.object_type || opts.subject_type)
        throw new NotAppliedError("facts.list", ["object_type"], { labels: { object_type: "entity type" } });
      return facts as never;
    });
    mount();
    await screen.findByText(/No typed fact names this entity/);
    await pick("service");
    expect(
      await screen.findByText("Not applied by this server: entity type. Try again after the upgrade."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Other end's type" })).toHaveTextContent("service");
    vi.mocked(listFacts).mockImplementation(async () => facts as never);
  });
});

// A closure node's Inspector lists the chain of facts behind it, in order, each as the
// closure serves it (subject -relation-> object), whichever direction the closure followed.
describe("Inspector of a closure node", () => {
  const edge = (a: string, b: string, direction: "out" | "in", read: object = {}) => ({
    entity_a: a,
    entity_b: b,
    relation: "depend_on",
    direction,
    co_occur: 1,
    valid_from: null,
    valid_to: null,
    ...read,
  });

  function closureOf(direction: "out" | "in", read: object = {}) {
    const model = fromClosure(
      {
        seed: "checkout",
        seed_community_id: null,
        truncated: false,
        nodes: [
          {
            entity: "pricing",
            hop: 2,
            cumulative_weight: 0.5,
            via_co_occur: 1,
            via_relation: "depend_on",
            via_direction: direction,
            community_id: null,
            path: ["checkout", "cart", "pricing"],
            chain: [edge("checkout", "cart", direction), edge("cart", "pricing", direction, read)],
          },
        ],
      },
      "depends_on",
      direction,
    );
    return mount({ model, selection: { kind: "node", entity: "pricing" } });
  }

  it("shows the chain as an ordered list of facts", async () => {
    const { container } = closureOf("out");
    const list = screen.getByRole("list", { name: "Chain of facts to pricing" });
    expect(list.tagName).toBe("OL");
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["checkout -depends_on-> cart", "cart -depends_on-> pricing"]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("states each fact of an in closure subject first", () => {
    closureOf("in");
    const list = screen.getByRole("list", { name: "Chain of facts to pricing" });
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["cart -depends_on-> checkout", "pricing -depends_on-> cart"]);
  });

  it("marks a fact the closure read from the relation's inverse", () => {
    // `cart needed_by pricing` is stored; the closure serves it as `pricing depends_on cart`.
    closureOf("in", { via_inverse: true, read_from: "needed_by" });
    const list = screen.getByRole("list", { name: "Chain of facts to pricing" });
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["cart -depends_on-> checkout", "pricing -depends_on (read from needed_by)-> cart"]);
  });
});
