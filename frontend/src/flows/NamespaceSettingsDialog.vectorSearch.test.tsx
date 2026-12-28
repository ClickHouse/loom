/** The settings dialog shows the method of a namespace's documents (the whole-namespace
 *  scope of the documents class) among four, its state in words, the coded copy's
 *  progress and every class's default, all from the status the server answers. A pick
 *  sends a dry run and shows what the change would cost; only Confirm sends the change,
 *  and Cancel sends nothing. A method the server refuses is a disabled entry with its
 *  sentence under the control. Under the state of a ready graph, one line says what it is
 *  built of, when it was built and last verified, its parts and its dead rows; under that
 *  of a scope read through clusters, one line says what its clusters hold. A documents
 *  scope set to the graph index chooses what answers while its graph cannot serve: the
 *  choice sends its own dry run with that fallback's cost, and its Confirm sends the
 *  fallback alone. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { fallbackCostLine, figure } from "./NamespaceVectorSearchControl";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import type {
  MyNamespaceEntry,
  NamespaceInfo,
  VectorClassStatus,
  VectorDryRun,
  VectorFallbackCost,
  VectorGraphFallback,
  VectorIvfStatus,
  VectorScopeStatus,
  VectorSearchMethod,
  VectorSearchStatus,
} from "../api";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const WAIT = { timeout: 5000 };
const CONTROL = "Vector search method";
const COMPRESSED = "Compressed scan";
const GRAPH = "Graph index (HNSW)";
const CLUSTERS = "Clusters (IVF)";
const FALLBACK = "When the graph cannot serve";

const info: NamespaceInfo = {
  namespace: "docs",
  owner_email: "owner@example.com",
  description: "the handbook",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  visibility: "private",
  requires_approval: false,
  created_at: "",
  updated_at: "",
};

const CLASSES = ["documents", "memory", "code", "conversations", "entities", "tracker", "other"] as const;

/** The documents whole-namespace scope, on the compressed scan. */
const SCAN: VectorScopeStatus = {
  scope: "",
  configured: "codes_first",
  serving: "codes_first",
  phase: "ready",
  source: "override",
  reason: "",
  detail: "",
  progress: null,
  recall: null,
  rows: 1_200_000,
  refused: {},
  warnings: [],
};

/** A status whose documents class holds `scope` (none: a namespace with no documents). */
function answer(scope: VectorScopeStatus | null, over: Partial<VectorClassStatus> = {}): VectorSearchStatus {
  const classes: VectorClassStatus[] = CLASSES.map((c) => ({
    vector_class: c,
    default: c === "documents" ? "hnsw" : "codes_first",
    exact_tables: [],
    embedding_model: "text-embedding-3-small",
    embedding_dim: 1536,
    vector_copy: null,
    scopes: c === "documents" && scope ? [scope] : [],
  }));
  classes[0] = { ...classes[0], ...over };
  return {
    classes,
    can_change_defaults: false,
    org_budget: { memory_share: 0.1, parts_share: null },
  };
}

const BUILDING: VectorScopeStatus = {
  ...SCAN,
  configured: "hnsw",
  phase: "building",
  progress: 25,
  reason: "building",
  detail: "The graph is being built; compressed scan serves until it passes its recall check.",
};
const READY: VectorScopeStatus = {
  ...SCAN,
  configured: "hnsw",
  serving: "hnsw",
  recall: 0.97,
  storage_bytes: 8_160_437_862,
  memory_bytes: 805_306_368,
  memory_counted_by: "block_capacity",
};

/** The documents whole-namespace scope read through clusters, serving its third generation. */
const IVF_BLOCK: VectorIvfStatus = {
  clusters_capped_by: "",
  probes: 64,
  codes_multiplier: 50,
  checked_recall_strict: 0.975,
  band: 0,
  band_held_by: "",
};
const IVF: VectorScopeStatus = {
  ...SCAN,
  configured: "ivf",
  serving: "ivf",
  recall: 0.981,
  generation: 3,
  clusters: 240,
  fresh_rows: 1_200,
  ivf: IVF_BLOCK,
};
const ivfLine = () => within(block()).queryByTestId("vector-search-ivf");

// The server's times carry their zone; these are minutes before the call.
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

/** `READY` with what the status answers about the build. Each case calls it: a list time
 *  floors to the minute, so times fixed when the file loads would read a minute older
 *  once the cases before have run for one. */
function built(): VectorScopeStatus {
  return { ...READY, parts: 12, dead_share: 0.025, built_at: ago(3 * 24 * 60), verified_at: ago(2) };
}
const BUILT_LINE =
  "text-embedding-3-small, 1,536 dimensions · built 3d ago · last verified 2m ago · 12 parts · 2.5% of rows are dead";

/** What a dry run of `method` answers. */
function dryRun(method: VectorSearchMethod): VectorDryRun {
  const graph = method === "hnsw";
  return {
    method,
    partitions: graph ? 1 : 0,
    parts: graph ? 1 : 0,
    table_parts: graph ? 1_840 : 0,
    part_budget: 2_500,
    memory_bytes: graph ? 1_503_238_553 : 0,
    storage_bytes: graph ? 21_474_836_480 : 0,
    build_seconds: graph ? 4_200 : 0,
    rebuild_seconds: graph ? 4_200 : 0,
    cold_load_seconds: graph ? 8 : 0,
    dead_row_rebuild_seconds: graph ? 7 * 86_400 : null,
    p95_ms: null,
    cpu_ms_per_search: null,
    org_share: 0.42,
    deployment_share: null,
    clusters: null,
    warnings: graph
      ? [
          {
            code: "part_budget",
            setting: "vector_index_part_budget",
            text: "The table would hold 1,840 of its 2,500 active parts.",
          },
        ]
      : [],
  };
}

/** What a dry run that names a fallback answers of its cost. */
const COST: VectorFallbackCost = {
  share: 0.12,
  searches_per_second: 0.5,
  cpu_seconds_per_search: 0.25,
  cpu_seconds_per_second: 0.015,
  source: "measured",
};
const COST_LINE =
  "When the graph cannot serve, the exact scan: 12% of 0.5 searches a second, 0.25 CPU seconds each, " +
  "0.015 CPU seconds a second (measured).";

// The dialog runs on the real clients over a fake `fetch`, so a test reads the body the
// server would receive. `status` is what the status op answers: null answers as a server
// without the op; a set answers what the server would hold after it, and a dry run the
// documents class alone with its figures. `ignored` is what the server did not apply, and
// `cost` what a dry run that names a fallback answers of its cost.
let status: VectorSearchStatus | null;
let ignored: string[] = [];
let cost: VectorFallbackCost | null = COST;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  const respond = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });
  if (path === "/v1/namespace.get") return respond({ found: true, ...info });
  // The dialog's extraction rules, refused: that panel shows nothing.
  if (path === "/v1/extraction_policy.get")
    return respond({ detail: { code: "AUTH_INSUFFICIENT", message: "refused" } }, 403);
  if (path === "/v1/knowledge.vector_search_status")
    return status ? respond(status) : respond({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
  // The dialog's SQL read access line, from a server without the operation: no line.
  if (path === "/v1/insights.sql_access")
    return respond({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
  if (path !== "/v1/knowledge.vector_search_set") throw new Error(`unexpected call: ${path}`);
  const { method, fallback, dry_run } = JSON.parse(init.body) as {
    method?: VectorSearchMethod;
    fallback?: VectorGraphFallback;
    dry_run: boolean;
  };
  const held = status as VectorSearchStatus;
  const before = held.classes[0].scopes[0];
  if (dry_run) {
    // A fallback alone is weighed as the configured method, with the fallback's cost.
    const weighed = dryRun(method ?? before.configured);
    return respond({
      ...held,
      classes: [held.classes[0]],
      dry_run: fallback ? { ...weighed, fallback_cost: cost } : weighed,
      changed: false,
      ignored_args: ignored,
    });
  }
  if (method === undefined) {
    status = answer({ ...before, fallback });
    return respond({ ...status, dry_run: null, changed: true });
  }
  const after: VectorScopeStatus =
    method === "hnsw" ? { ...BUILDING, progress: 0 } : { ...SCAN, configured: method, serving: method };
  status = answer(after);
  return respond({ ...status, dry_run: dryRun(method), changed: true });
});

// What each call of `op` sent, without the name the dashboard signs every call with.
const sent = (op: string) =>
  fetchMock.mock.calls
    .filter(([path]) => path === `/v1/${op}`)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });

// A read or a set is several promise turns: a task later, every one of them has run.
const settle = () =>
  act(async () => {
    if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(0);
    else await new Promise((resolve) => setTimeout(resolve, 0));
  });

async function open(answers: VectorSearchStatus | null, role: MyNamespaceEntry["role"] = "admin") {
  status = answers;
  useStore.setState({
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles: ["USER"] },
    myNamespaces: [
      {
        namespace: info.namespace,
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
  });
  render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace={info.namespace} />);
  await settle();
  // An admin's settings open on General: the method is on its own tab. A viewer's pane
  // stacks it under General.
  if (role === "admin") {
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Vector search" }));
    await settle();
  }
}

// Click UI's Select opens its options in a popover dialog, the last one open.
async function options(): Promise<HTMLElement> {
  await userEvent.click(screen.getByLabelText(CONTROL));
  return (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
}
async function pick(option: string) {
  await userEvent.click(await within(await options()).findByText(option, undefined, WAIT));
  await settle();
}

const block = () => screen.getByRole("group", { name: "Document vector search" });
const state = () => within(block()).getByRole("status");
const button = (name: string) => within(block()).queryByRole("button", { name });
const index = () => within(block()).queryByTestId("vector-search-index");
const copyLine = () => within(block()).queryByTestId("vector-search-copy");
const dryBlock = () => within(block()).queryByTestId("vector-search-dry-run");
const defaults = () => within(block()).getByTestId("vector-search-defaults");

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  ignored = [];
  cost = COST;
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("NamespaceSettingsDialog document vector search", () => {
  // Fails when the methods are not the four, when the class defaults can be changed here,
  // or when the read sets anything.
  it("shows the method among four and every class default, before anything is sent", async () => {
    await open(answer(SCAN));
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(COMPRESSED);
    expect(screen.getByLabelText(CONTROL)).toBeEnabled();
    const listed = await options();
    for (const label of ["Exact scan", COMPRESSED, GRAPH, CLUSTERS]) {
      expect(within(listed).getAllByText(label).length).toBeGreaterThan(0);
    }
    expect(within(listed).queryByText("Brute force")).toBeNull();
    await userEvent.keyboard("{Escape}");
    await settle();
    expect(within(block()).getByTestId("vector-search-trade")).toHaveTextContent(`${GRAPH}, the default.`);
    expect(state().textContent).toBe("Ready.");
    expect(defaults()).toHaveTextContent(
      "Class defaults: documents Graph index (HNSW), memory Compressed scan, code Compressed scan, " +
        "conversations Compressed scan, entities Compressed scan, tracker Compressed scan, other Compressed scan.",
    );
    expect(within(defaults()).queryByRole("link")).toBeNull();
    expect(sent("knowledge.vector_search_status")).toEqual([{ org: "dev", namespace: "docs" }]);
    expect(sent("knowledge.vector_search_set")).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a platform admin is not pointed at where the defaults change.
  it("points a platform admin at Deployment settings for the defaults", async () => {
    await open({ ...answer(SCAN), can_change_defaults: true });
    expect(within(defaults()).getByRole("link", { name: "Deployment settings" })).toHaveAttribute(
      "href",
      "/admin/settings",
    );
  });

  // Fails when a pick sets the method, when the dry run's figures or warnings are not the
  // server's, or when Cancel sends anything.
  it("a pick sends a dry run and Cancel builds nothing", async () => {
    await open(answer(SCAN));
    await pick(GRAPH);
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: true },
    ]);
    const lines = within(dryBlock() as HTMLElement)
      .getAllByRole("listitem")
      .map((li) => li.textContent);
    expect(lines).toEqual([
      "Partitions: 1; parts: 1; the index table will hold 1,840 of 2,500",
      "Loaded memory: 1.4 GiB; storage: 20.0 GiB",
      "Build: 1 h; rebuild: 1 h; cold load: 8 s",
      "Rebuilt for dead rows about every 7 days",
      "Organization share of loaded memory: 42%",
      "Warning: The table would hold 1,840 of its 2,500 active parts. (vector_index_part_budget)",
    ]);
    // The pick is shown while the dry run waits; the state is the server's still.
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(GRAPH);
    expect(state().textContent).toBe("Ready.");
    await userEvent.click(button("Cancel") as HTMLElement);
    await settle();
    expect(dryBlock()).toBeNull();
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(COMPRESSED);
    expect(sent("knowledge.vector_search_set")).toHaveLength(1);
    // The settings save was not used: it registers the namespace.
    expect(sent("namespace.register")).toEqual([]);
  });

  // Fails when Confirm sends anything but the change the dry run weighed, or the dialog
  // does not show what the server answers after it.
  it("Confirm sends the change and shows the state after it", async () => {
    await open(answer(SCAN));
    await pick(GRAPH);
    await userEvent.click(button("Confirm") as HTMLElement);
    await settle();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: true },
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: false },
    ]);
    expect(dryBlock()).toBeNull();
    expect(state().textContent).toBe(
      "Building 0%. The graph is being built; compressed scan serves until it passes its recall check.",
    );
  });

  // Fails when a namespace that follows a graph default cannot ask for its graph, which
  // no build begins until a set names it, when its state reads as queued for a build, or
  // when such a namespace is read again and again although nothing moves it.
  it("a pick of the default's own method is a change, and a default is not read again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const detail =
      "No build begins for a scope that follows the class default, HNSW; compressed scan serves until HNSW is set for it.";
    await open(
      answer({
        ...SCAN,
        configured: "hnsw",
        source: "default",
        phase: "queued",
        reason: "default_not_built",
        detail,
      }),
    );
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(GRAPH);
    expect(state().textContent).toBe(detail);
    await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(1);
    await pick(GRAPH);
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: true },
    ]);
    expect(button("Confirm")).toBeEnabled();
  });

  // Fails when a server a release behind, which ignored a field of the call, can be sent
  // the change.
  it("an apply whose dry run reported ignored fields is disabled", async () => {
    ignored = ["vector_class"];
    await open(answer(SCAN));
    await pick("Exact scan");
    expect(button("Confirm")).toBeDisabled();
    expect(dryBlock()).toHaveTextContent("The server does not take vector_class yet");
    expect(sent("knowledge.vector_search_set")).toHaveLength(1);
  });

  // Fails when a refused method can be picked, or its reason is not in the page's text.
  it("a refusal disables the entry and shows its sentence", async () => {
    const refusal = "This namespace is an access mirror: its searches are filtered for each reader.";
    await open(answer({ ...SCAN, refused: { hnsw: refusal, ivf: refusal } }));
    expect(block()).toHaveTextContent(`${GRAPH}: ${refusal}`);
    expect(screen.getByLabelText(CONTROL)).toHaveAccessibleDescription(
      expect.stringMatching(/^Graph index \(HNSW\): /),
    );
    await userEvent.click(await within(await options()).findByText(GRAPH, undefined, WAIT));
    await userEvent.keyboard("{Escape}");
    await settle();
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(COMPRESSED);
    expect(sent("knowledge.vector_search_set")).toEqual([]);
  });

  // Fails when a build in progress reads as a graph in use, or is read once and never again.
  it("a build shows its progress and the server's sentence and is read again until ready", async () => {
    vi.useFakeTimers();
    await open(answer(BUILDING));
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(GRAPH);
    expect(state().textContent).toBe(
      "Building 25%. The graph is being built; compressed scan serves until it passes its recall check.",
    );
    status = answer(READY);
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(2);
    expect(state().textContent).toBe(
      "Ready. Checked on 30 of this namespace's own chunks: 291 of 300 true results found. " +
        "The index takes 7.6 GiB on disk and 768.0 MiB of ClickHouse memory loaded (block model).",
    );
    await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(2);
  });

  // Fails when a failed build reads as ready, or cannot be built again through a dry run.
  it("a failed build is retried through a dry run", async () => {
    const detail = "The recall check measured 0.91 (needs 0.95); compressed scan keeps serving.";
    await open(answer({ ...READY, serving: "codes_first", phase: "failed", detail }));
    expect(state().textContent).toBe(`Failed. ${detail}`);
    await userEvent.click(button("Retry build") as HTMLElement);
    await settle();
    expect(button("Retry build")).toBeNull();
    await userEvent.click(button("Confirm") as HTMLElement);
    await settle();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: true },
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: false },
    ]);
  });

  // Fails when a ready graph shows less than the status answers about it, when a figure
  // or a time is not the answer's, or when the line joins the announced state sentence.
  it("a ready graph shows its model, when it was built and verified, its parts and its dead rows", async () => {
    const scope = built();
    await open(answer(scope));
    expect(index()?.textContent).toBe(BUILT_LINE);
    expect([...(index() as HTMLElement).querySelectorAll("time")].map((t) => t.getAttribute("datetime"))).toEqual([
      scope.built_at,
      scope.verified_at,
    ]);
    expect(state().nextElementSibling).toBe(index());
    cleanup();
    await open(answer({ ...built(), built_at: null, verified_at: null, dead_share: 0 }));
    expect(index()?.textContent).toBe("text-embedding-3-small, 1,536 dimensions · 12 parts · 0.0% of rows are dead");
    cleanup();
    await open(answer(SCAN));
    expect(index()).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a scope read through clusters hides them, words them otherwise than the
  // command line prints them, or prints a generation, a recall or a fresh tier the
  // answer does not hold.
  it("a scope read through clusters shows them in the command line's words", async () => {
    await open(answer(IVF));
    expect(ivfLine()?.textContent).toBe(
      "ivf: generation 3, 240 clusters, probes 64, multiplier 50, recall 0.981 (strict 0.975), fresh tier 1,200 rows",
    );
    cleanup();
    const capped = { ...IVF_BLOCK, clusters_capped_by: "router" };
    await open(answer({ ...IVF, ivf: capped, recentre_due: true }));
    expect(ivfLine()).toHaveTextContent("generation 3, 240 clusters (capped by router), probes 64");
    expect(ivfLine()).toHaveTextContent(/, upkeep due$/);
    cleanup();
    await open(answer({ ...IVF, generation: 0, clusters: null, recall: null, fresh_rows: 4_000 }));
    expect(ivfLine()?.textContent).toBe("ivf: read as one cluster, probes 64, multiplier 50, fresh tier 4,000 rows");
    cleanup();
    // A viewer's answer holds neither the generation nor the fresh tier.
    await open(answer({ ...IVF, generation: null, fresh_rows: null }), "viewer");
    expect(ivfLine()?.textContent).toBe("ivf: 240 clusters, probes 64, multiplier 50, recall 0.981 (strict 0.975)");
    cleanup();
    await open(answer(SCAN));
    expect(ivfLine()).toBeNull();
  });

  // Fails when a scope's warning is dropped.
  it("shows each warning of the scope", async () => {
    const text = "A sentence on this scope.";
    await open(answer({ ...READY, warnings: [{ code: "note", text }] }));
    expect(within(block()).getByTestId("vector-search-warning").textContent).toBe(text);
  });

  // Fails when the copy line computes a figure of its own instead of printing the
  // status's, or when a backfilling copy is read once and never again.
  it("a backfilling copy shows the status's progress figure and is read again until ready", async () => {
    vi.useFakeTimers();
    const backfilling = {
      state: "backfilling" as const,
      copied: 1_234_567,
      total: 2_939_445,
      progress: 41,
      started_at: ago(5),
    };
    await open(answer(SCAN, { vector_copy: backfilling }));
    expect(copyLine()).toHaveTextContent("Vector copy: backfilling 41% (1,234,567 of 2,939,445 rows) since");
    status = answer(SCAN, { vector_copy: { state: "ready", copied: 2_939_445, total: 2_939_445, progress: 99 } });
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(2);
    expect(copyLine()?.textContent).toBe("Vector copy: ready");
    await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(2);
  });

  // Fails when a replica that has not loaded the graph reads as loaded, or a restart's
  // load time is lost.
  it("a warming graph shows each replica and whether it has loaded the graph", async () => {
    const detail =
      "A ClickHouse replica has not loaded the graph since it started, has dropped it from its cache, or read it too slowly; compressed scan serves until the index worker finds it loaded on every replica.";
    await open(
      answer({
        ...built(),
        serving: "codes_first",
        phase: "warming",
        reason: "warming",
        detail,
        replicas: [
          { replica: "1", warm: true, warmed_at: ago(4), warmup_seconds: 41.6 },
          { replica: "2", warm: false, warmed_at: null, warmup_seconds: null },
        ],
      }),
    );
    expect(state().textContent).toBe(`Warming. ${detail}`);
    const rows = within(within(block()).getByTestId("vector-search-replicas")).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Replica 1: loaded 4m ago, 42 s after a restart",
      "Replica 2: not loaded yet, searches read the fallback",
    ]);
  });

  // Fails when a scope without replicas draws an empty list.
  it("a scope without replicas shows no replica rows", async () => {
    await open(answer(built()));
    expect(within(block()).queryByTestId("vector-search-replicas")).toBeNull();
  });

  // Fails when a viewer is offered a set the server refuses, or is shown no state.
  it("a viewer sees the state and no button", async () => {
    await open(answer({ ...READY, phase: "failed", serving: "codes_first", detail: "The build failed." }), "viewer");
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(GRAPH);
    expect(screen.getByLabelText(CONTROL)).toBeDisabled();
    expect(screen.getByLabelText(CONTROL)).toHaveAccessibleDescription(/Needs admin on docs/);
    expect(state().textContent).toBe("Failed. The build failed.");
    expect(within(block()).queryAllByRole("button", { name: /Confirm|Cancel|Retry build/ })).toEqual([]);
    expect(sent("knowledge.vector_search_set")).toEqual([]);
  });

  // Fails when a server one release behind turns the dialog's block into an error.
  it("a server without the op shows no block", async () => {
    await open(null);
    expect(sent("knowledge.vector_search_status")).toHaveLength(1);
    expect(screen.queryByRole("group", { name: "Document vector search" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    // The tab says there is nothing to set, and the rest of the dialog is there.
    expect(screen.getByRole("tabpanel", { name: "Vector search" })).toHaveTextContent("Nothing to set here yet.");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "General" }));
    expect(screen.getByLabelText("Description")).toBeInTheDocument();
  });

  // Fails when a namespace that holds no documents is offered a method for nothing.
  it("a namespace with no documents shows no block", async () => {
    await open(answer(null));
    expect(sent("knowledge.vector_search_status")).toHaveLength(1);
    expect(screen.queryByRole("group", { name: "Document vector search" })).toBeNull();
  });

  // Fails when a documents scope offers no fallback, when the fallback's cost is not on
  // screen before Confirm, or when Confirm sends a method beside it, which would queue a
  // failed build again.
  it("a fallback pick weighs its cost and Confirm sends the fallback alone", async () => {
    await open(answer({ ...READY, fallback: "copy" }));
    expect(screen.getByLabelText(FALLBACK)).toHaveTextContent("Coded copy");
    await userEvent.click(screen.getByLabelText(FALLBACK));
    const listed = (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
    await userEvent.click(await within(listed).findByText("Exact scan", undefined, WAIT));
    await settle();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", fallback: "exact", dry_run: true },
    ]);
    const dry = dryBlock() as HTMLElement;
    expect(dry).toHaveTextContent(
      "Dry run: nothing changed. When the graph cannot serve, the whole namespace would read the exact scan:",
    );
    expect(
      within(dry)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([COST_LINE]);
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(GRAPH);
    await userEvent.click(button("Confirm") as HTMLElement);
    await settle();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", fallback: "exact", dry_run: true },
      { org: "dev", namespace: "docs", fallback: "exact", dry_run: false },
    ]);
    expect(dryBlock()).toBeNull();
    expect(screen.getByLabelText(FALLBACK)).toHaveTextContent("Exact scan");
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(GRAPH);
    // A scope whose status holds no fallback, as an older server answers, offers none.
    cleanup();
    await open(answer(SCAN));
    expect(screen.queryByLabelText(FALLBACK)).toBeNull();
  });

  // Fails when a fallback pick whose cost the server could not read shows the configured
  // method's build figures, as if the pick built something, or no cost line at all.
  it("a fallback pick whose cost could not be read says so and nothing else", async () => {
    cost = null;
    await open(answer({ ...READY, fallback: "copy" }));
    await userEvent.click(screen.getByLabelText(FALLBACK));
    const listed = (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
    await userEvent.click(await within(listed).findByText("Exact scan", undefined, WAIT));
    await settle();
    expect(
      within(dryBlock() as HTMLElement)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["When the graph cannot serve, the exact scan: its cost could not be read."]);
  });

  // Fails when a figure the command line prints whole, or without an exponent, reads
  // otherwise here.
  it("prints the cost figures as the command line does", () => {
    const wide = {
      ...COST,
      searches_per_second: 2212.6,
      cpu_seconds_per_search: 0.000123456,
      cpu_seconds_per_second: 1e-7,
    };
    expect(fallbackCostLine("copy", wide)).toBe(
      "When the graph cannot serve, the coded copy: 12% of 2,213 searches a second, " +
        "0.000123 CPU seconds each, 0.0000001 CPU seconds a second (measured).",
    );
    expect([0, 0.5, 12.34, 999.4, 999.6, 1000, 1234567.8].map(figure)).toEqual([
      "0",
      "0.5",
      "12.3",
      "999",
      "1,000",
      "1,000",
      "1,234,568",
    ]);
  });

  // Fails when a scope set to a method that reads no graph offers the choice: its
  // fallback answers nothing until the method is the graph index.
  it("offers the fallback only to a scope set to the graph index", async () => {
    await open(answer({ ...SCAN, fallback: "copy" }));
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(COMPRESSED);
    expect(screen.queryByLabelText(FALLBACK)).toBeNull();
  });

  it("passes the accessibility checks with a dry run waiting for Confirm", async () => {
    await open(answer(SCAN));
    await pick(GRAPH);
    expect(button("Confirm")).toBeEnabled();
    expect(await axeViolations(document.body)).toEqual([]);
  });
});
