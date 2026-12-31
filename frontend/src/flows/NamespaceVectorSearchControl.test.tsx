/** A namespace's Vector search settings: a read-only line per class default, then a table
 *  for each class the namespace holds, a row a scope with its configured and serving
 *  methods and its state, all from the status the server answers. A caller who may change a
 *  scope's method gets a Change button on its row; the dialog it opens sends a dry run of
 *  the pick, shows what the change takes, and sends the change itself only on Confirm. A
 *  viewer gets the rows alone. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { NamespaceVectorSearchControl } from "./NamespaceVectorSearchControl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { toast } from "../components/Toast";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import progress from "../lib/vectorStatusProgress.fixture.json";
import { axeViolations } from "../test/axe";
import type {
  MyNamespaceEntry,
  NamespaceInfo,
  VectorClass,
  VectorClassStatus,
  VectorDryRun,
  VectorFallbackCost,
  VectorScopeStatus,
  VectorScopeThreshold,
  VectorSearchStatus,
} from "../api";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const WAIT = { timeout: 5000 };
const CLASSES: VectorClass[] = ["documents", "memory", "code", "conversations", "entities", "tracker", "other"];
const WHOLE = "Change method: Documents, Whole namespace";
const MEMORY = "Change method: Memory, Shared memories";
const CODE = "Change method: Code, Whole namespace";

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

/** A scope on the compressed scan, its class's default. */
function scope(over: Partial<VectorScopeStatus> = {}): VectorScopeStatus {
  return {
    scope: "",
    configured: "codes_first",
    serving: "codes_first",
    phase: "ready",
    source: "default",
    reason: "",
    detail: "",
    progress: null,
    recall: null,
    clusters: null,
    refused: {},
    warnings: [],
    ...over,
  };
}

/** What the threshold watch last found of a scope past its scan threshold: a graph helps. */
const PAST: VectorScopeThreshold = {
  threshold_state: "report",
  evaluated_method: "codes_first",
  share: 0.85,
  binding: "vector_rows",
  recommended: ["hnsw"],
  scope_vectors: 1,
  projected_p95_ms: 1,
  cpu_ms_per_search: 1,
  scan_cpu_share: 0,
  rate_source: "ledger",
  flags: [],
  evaluated_at: "2026-01-01T00:00:00Z",
};

/** A status whose classes hold the scopes `scopes` names, each class's default the scan. */
function answer(
  scopes: Partial<Record<VectorClass, VectorScopeStatus[]>>,
  over: Partial<VectorSearchStatus> = {},
  copy: VectorClassStatus["vector_copy"] = null,
): VectorSearchStatus {
  return {
    classes: CLASSES.map((c) => ({
      vector_class: c,
      default: "codes_first",
      exact_tables: [],
      embedding_model: "text-embedding-3-small",
      embedding_dim: 1536,
      vector_copy: c === "documents" ? copy : null,
      scopes: scopes[c] ?? [],
    })),
    can_change_defaults: false,
    org_budget: { memory_share: 0.42, parts_share: null },
    ...over,
  };
}

/** What a dry run of a graph answers. */
function dryRun(over: Partial<VectorDryRun> = {}): VectorDryRun {
  return {
    method: "hnsw",
    partitions: 2,
    parts: 14,
    table_parts: 1_840,
    part_budget: 2_500,
    memory_bytes: 1_503_238_553,
    storage_bytes: 21_474_836_480,
    build_seconds: 4_200,
    rebuild_seconds: 4_200,
    cold_load_seconds: 8,
    dead_row_rebuild_seconds: 7 * 86_400,
    p95_ms: 41.3,
    cpu_ms_per_search: null,
    org_share: 0.42,
    deployment_share: null,
    clusters: null,
    warnings: [{ code: "cold_load", setting: null, text: "A replica takes 8 s to load it after a restart." }],
    ...over,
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

const respond = (body: unknown, code = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status: code, headers });

// The control runs on the real clients over a fake `fetch`, so a test reads the body the
// server would receive. `statuses` answer the status reads in turn, the last one every read
// after; `setAnswer` what a set answers, by default a dry run of a graph or the status with
// `changed`.
let statuses: (VectorSearchStatus | Response)[];
let setAnswer: ((body: Record<string, unknown>) => Response | Promise<Response>) | null;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  if (path === "/v1/namespace.get") return respond({ found: true, ...info });
  if (path === "/v1/extraction_policy.get")
    return respond({ detail: { code: "AUTH_INSUFFICIENT", message: "refused" } }, 403);
  if (path === "/v1/insights.sql_access")
    return respond({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
  if (path === "/v1/knowledge.vector_search_status") {
    const next = statuses.length > 1 ? statuses.shift() : statuses[0];
    return next instanceof Response ? next.clone() : respond(next);
  }
  if (path !== "/v1/knowledge.vector_search_set") throw new Error(`unexpected call: ${path}`);
  const body = JSON.parse(init.body) as Record<string, unknown>;
  if (setAnswer) return setAnswer(body);
  const status = statuses[0] as VectorSearchStatus;
  return respond({ ...status, dry_run: dryRun(), changed: !body.dry_run });
});

// What each call of `op` sent, without the name the dashboard signs every call with.
const sent = (op: string) =>
  fetchMock.mock.calls
    .filter(([path]) => path === `/v1/${op}`)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const sets = () => sent("knowledge.vector_search_set");

// A read or a set is several promise turns: a task later, every one of them has run.
const settle = () =>
  act(async () => {
    if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(0);
    else await new Promise((resolve) => setTimeout(resolve, 0));
  });

function signIn(role: MyNamespaceEntry["role"] = "admin", namespace = "docs") {
  useStore.setState({
    identity: { org: "dev", namespace: "docs", agent: "me" },
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles: ["USER"] },
    myNamespaces: [
      {
        namespace,
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
  });
}

async function show(
  answers: VectorSearchStatus | Response | (VectorSearchStatus | Response)[],
  { readOnly = false, namespace = "docs" }: { readOnly?: boolean; namespace?: string } = {},
) {
  statuses = Array.isArray(answers) ? [...answers] : [answers];
  // In a landmark, as the settings dialog holds it.
  render(
    <main>
      <NamespaceVectorSearchControl
        org="dev"
        namespace={namespace}
        readOnly={readOnly}
        empty={<p>Nothing to set here yet.</p>}
      />
    </main>,
  );
  await settle();
  await settle();
}

const table = (name: string) => screen.getByRole("table", { name });
const row = (tableName: string, scopeName: string) =>
  within(table(tableName))
    .getAllByRole("row")
    .find((r) => within(r).queryByText(scopeName)) as HTMLElement;
const dialog = () => screen.getByRole("dialog", { name: /^Change method/ });
const confirm = () => within(dialog()).getByRole("button", { name: /^(Confirm|Retry build|Calculating cost…)$/ });
/** The polite live region of `within`: the control's, or the dialog's. */
const live = (inside: HTMLElement = document.body) =>
  within(inside)
    .getAllByRole("status")
    .find((el) => el.getAttribute("aria-live") === "polite") as HTMLElement;

async function change(name: string) {
  fireEvent.click(screen.getByRole("button", { name }));
  // The dialog's module loads with the first Change pressed.
  await screen.findByRole("dialog", { name: /^Change method/ }, WAIT);
  await settle();
  await settle();
}
async function pick(label: string, group = "Method") {
  fireEvent.click(
    within(within(dialog()).getByRole("radiogroup", { name: group })).getByRole("radio", { name: label }),
  );
  await settle();
  await settle();
}
const FALLBACK = "When the graph cannot serve";

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  setAnswer = null;
  signIn();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  useStore.setState({ identity: null, whoami: null, myNamespaces: [] });
});

describe("NamespaceVectorSearchControl", () => {
  // Fails when a viewer gets any change control, or a count the answer does not hold.
  it("shows a viewer every class's rows with no button", async () => {
    signIn("viewer");
    await show(
      answer(
        {
          documents: [scope()],
          memory: [scope({ scope: "shared", configured: "ivf", serving: "ivf", source: "override" })],
        },
        { org_budget: null },
      ),
      { readOnly: true },
    );
    for (const name of ["Documents", "Memory"]) expect(within(table(name)).queryAllByRole("button")).toEqual([]);
    expect(within(row("Memory", "Shared memories")).getByText("Serving IVF")).toBeInTheDocument();
    expect(screen.queryByText(/^Organization budget use/)).toBeNull();
    expect(sets()).toEqual([]);
  });

  // Fails when the first read shows nothing while it is out, or an empty namespace shows a
  // table or drops a class default.
  it("shows a skeleton while it reads, and every default over a namespace with no vectors", async () => {
    statuses = [answer({})];
    render(<NamespaceVectorSearchControl org="dev" namespace="docs" empty={null} />);
    expect(screen.getByRole("status", { name: "Loading the vector search methods" })).toBeInTheDocument();
    await settle();
    await settle();
    expect(screen.getByText("This namespace holds no vectors yet.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    const defaults = within(screen.getByRole("list", { name: "Class defaults" })).getAllByRole("listitem");
    expect(defaults.map((li) => li.textContent)).toEqual([
      "Default for documents: Compressed scan (deployment setting)",
      "Default for memory: Compressed scan (deployment setting)",
      "Default for code: Compressed scan (deployment setting)",
      "Default for conversations: Compressed scan (deployment setting)",
      "Default for entities: Compressed scan (deployment setting)",
      "Default for tracker: Compressed scan (deployment setting)",
      "Default for other: Compressed scan (deployment setting)",
    ]);
    expect(screen.getByText("Organization budget use: memory 42%")).toBeInTheDocument();
  });

  // Fails when a platform admin is not pointed at the one setting, or anyone else is.
  it("links the class defaults to Deployment settings only for a caller who may change them", async () => {
    await show(answer({ documents: [scope()] }, { can_change_defaults: true }));
    expect(screen.getByRole("link", { name: "Change in Deployment settings: the memory default" })).toHaveAttribute(
      "href",
      "/admin/settings?namespace=docs&q=vector_method_default_memory&all=1",
    );
    cleanup();
    await show(answer({ documents: [scope()] }));
    expect(screen.queryByRole("link")).toBeNull();
  });

  // Fails when two Change buttons read alike, or a table has no name.
  it("names each class's table and each row's Change", async () => {
    await show(
      answer({
        documents: [scope()],
        conversations: [scope(), scope({ scope: "agent:support" })],
      }),
    );
    expect(table("Documents")).toBeInTheDocument();
    const names = within(table("Conversations"))
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label"));
    expect(names).toEqual([
      "Change method: Conversations, Whole namespace",
      "Change method: Conversations, Agent support",
    ]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a row whose method follows other rows or is fixed offers a change, a
  // documents or memory shadow offers none or withholds its clusters, or the mirror's
  // namespace name shows.
  it("offers no change on the memory chunks or the mirrored sources, and IVF on a derived shadow", async () => {
    const follows = "Follows Private and Shared memories; set those scopes to change it.";
    const fixed = "Mirrored sources keep compressed scan in this release.";
    const graphless = { hnsw: "No graph." };
    await show(
      answer({
        documents: [
          scope({ source: "override" }),
          scope({ scope: "derived", refused: graphless }),
          scope({ scope: "mirror", detail: fixed, refused: { ...graphless, ivf: "No clusters." } }),
        ],
        memory: [scope({ scope: "chunks", detail: follows }), scope({ scope: "derived", refused: graphless })],
      }),
    );
    expect(within(row("Documents", "Mirrored sources")).queryByRole("button")).toBeNull();
    expect(within(row("Documents", "Mirrored sources")).getByText(fixed)).toBeInTheDocument();
    expect(within(row("Memory", "Memory chunks")).queryByRole("button")).toBeNull();
    expect(within(row("Memory", "Memory chunks")).getByText(follows)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Change method: Documents, Derived shadow" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: WHOLE })).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/acl-/);
    await change("Change method: Memory, Derived shadow");
    expect(within(dialog()).getByRole("radio", { name: "Graph index (HNSW)" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    await pick("Clusters (IVF)");
    expect(sets()).toEqual([
      { org: "dev", namespace: "docs", method: "ivf", vector_class: "memory", scope: "derived", dry_run: true },
    ]);
  });

  // Fails when the copy's line, a held build's sentence or a warning is left out, or the
  // copy's start and its note read in another order than the command line prints them.
  it("shows a class's copy line above its table, and each scope's sentence and warnings", async () => {
    const held = "Held: the build would pass vector_index_memory_budget_bytes. It starts once there is room.";
    const kept = "Kept on compressed scan by the upgrade although past the minimum size.";
    await show(
      answer(
        {
          documents: [
            scope({ configured: "hnsw", phase: "held", source: "override", detail: held }),
            scope({ scope: "agent:a", source: "upgrade", warnings: [{ code: "kept_by_upgrade", text: kept }] }),
          ],
        },
        {},
        { state: "backfilling", copied: 1_234_567, total: 2_939_445, progress: 42, started_at: null, ready_at: null },
      ),
    );
    expect(screen.getByTestId("vector-search-copy").textContent).toBe(
      "Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows)",
    );
    expect(within(row("Documents", "Whole namespace")).getByText("Held")).toBeInTheDocument();
    expect(within(row("Documents", "Whole namespace")).getByText(held)).toBeInTheDocument();
    expect(within(row("Documents", "Agent a")).getByText(kept)).toBeInTheDocument();
    cleanup();
    // A copy filled again: its start, then why, in the command line's order.
    const started_at = new Date(Date.now() - 12 * 60_000).toISOString();
    const again = { state: "backfilling", copied: 5, total: 10, progress: 50, started_at, ready_at: null } as const;
    await show(answer({ documents: [scope()] }, {}, { ...again, reason: "copy_rows_missing" }));
    expect(screen.getByTestId("vector-search-copy").textContent).toMatch(
      /^Vector copy: backfilling 50% \(5 of 10 rows\) since .+ \(copy rows were missing\)$/,
    );
  });

  // Fails when a ready graph's model, times, parts and dead rows are dropped, or a replica
  // that has not loaded it reads as loaded.
  it("shows what a ready graph holds and each replica's load", async () => {
    const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();
    await show(
      answer({
        documents: [
          scope({
            configured: "hnsw",
            serving: "hnsw",
            source: "override",
            recall: 0.97,
            storage_bytes: 8_160_437_862,
            memory_bytes: 805_306_368,
            memory_counted_by: "block_capacity",
            parts: 12,
            dead_share: 0.025,
            built_at: ago(3 * 24 * 60),
            verified_at: ago(2),
            replicas: [
              { replica: "1", warm: true, warmed_at: null, warmup_seconds: 41 },
              { replica: "2", warm: false, warmed_at: null, warmup_seconds: null },
            ],
          }),
        ],
      }),
    );
    const cell = row("Documents", "Whole namespace");
    // Each time in a row also says its absolute time to a screen reader.
    expect(within(cell).getByTestId("vector-search-index").textContent).toMatch(
      /^text-embedding-3-small, 1,536 dimensions · built 3d ago \(.+\) · last verified 2m ago \(.+\) · 12 parts · 2\.5% of rows are dead$/,
    );
    expect(
      within(cell).getByText(
        "Checked on 30 of this namespace's own chunks: 291 of 300 true results found. The index takes 7.6 GiB on disk and 768.0 MiB of ClickHouse memory loaded (block model).",
      ),
    ).toBeInTheDocument();
    expect(
      within(within(cell).getByTestId("vector-search-replicas"))
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["Replica 1: loaded, 41 s after a restart", "Replica 2: not loaded yet, searches read the fallback"]);
  });

  // Fails when opening the dialog sends anything before the pick changes, or a pick sends a
  // body that misses the class.
  it("opens on the recommended method and weighs it at once, else sends nothing until a pick", async () => {
    await show(answer({ memory: [scope({ scope: "shared", threshold: PAST })] }));
    await change(MEMORY);
    expect(within(dialog()).getByRole("radio", { name: "Graph index (HNSW)" })).toBeChecked();
    expect(sets()).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", vector_class: "memory", scope: "shared", dry_run: true },
    ]);
    cleanup();
    fetchMock.mockClear();
    await show(answer({ memory: [scope({ scope: "shared" })] }));
    await change(MEMORY);
    expect(within(dialog()).getByRole("radio", { name: "Compressed scan" })).toBeChecked();
    expect(sets()).toEqual([]);
    expect(confirm()).toHaveAttribute("aria-disabled", "true");
  });

  // Fails when the dialog opens on a method the server refuses now and weighs it: the
  // watch recommends from its last pass, and an unbuilt default can be refused too.
  it("opens on no refused method and weighs none, whether recommended or an unbuilt default", async () => {
    const refused = { hnsw: "The version of every ClickHouse replica could not be read." };
    await show(answer({ documents: [scope({ threshold: PAST, refused })] }));
    await change(WHOLE);
    expect(within(dialog()).getByRole("radio", { name: "Compressed scan" })).toBeChecked();
    expect(sets()).toEqual([]);
    cleanup();
    await show(
      answer({ documents: [scope({ configured: "hnsw", phase: "queued", reason: "default_not_built", refused })] }),
    );
    await change(WHOLE);
    const radio = within(dialog()).getByRole("radio", { name: "Graph index (HNSW)" });
    expect(radio).toBeChecked();
    expect(radio).toHaveAttribute("aria-disabled", "true");
    // The radio says why; the scope holds no method of its own to name.
    expect(within(dialog()).queryByText(/This is what the scope holds/)).toBeNull();
    expect(sets()).toEqual([]);
    expect(confirm()).toHaveAttribute("aria-disabled", "true");
  });

  // Fails when Confirm is offered before the dry run shows its figures, Cancel sends
  // anything, or Confirm sends another body than the dry run's.
  it("shows the dry run before Confirm, sends nothing on Cancel and the same body on Confirm", async () => {
    await show(answer({ documents: [scope({ source: "override" })] }));
    await change(WHOLE);
    await pick("Graph index (HNSW)");
    const figures = within(dialog()).getByRole("region", { name: "Dry run" });
    expect(within(figures).getByText("14 parts; the index table will hold 1,840 of 2,500")).toBeInTheDocument();
    expect(within(figures).getByText("1.4 GiB loaded")).toBeInTheDocument();
    expect(within(figures).getByText("about every 7 days")).toBeInTheDocument();
    expect(within(figures).getByText("41 ms")).toBeInTheDocument();
    expect(within(figures).getByText("not measured")).toBeInTheDocument();
    expect(within(figures).queryByText("Deployment share")).toBeNull();
    expect(within(figures).getByText("A replica takes 8 s to load it after a restart.")).toBeInTheDocument();
    expect(confirm()).not.toHaveAttribute("aria-disabled");
    expect(live(dialog()).textContent).toBe("Cost calculated");
    fireEvent.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    await settle();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(sets()).toEqual([{ org: "dev", namespace: "docs", method: "hnsw", dry_run: true }]);

    await change(WHOLE);
    await pick("Graph index (HNSW)");
    fireEvent.click(confirm());
    await settle();
    await settle();
    expect(sets().at(-1)).toEqual({ org: "dev", namespace: "docs", method: "hnsw", dry_run: false });
    expect(toast).toHaveBeenCalledWith("Vector search method set", "ok");
    expect(screen.queryByRole("dialog")).toBeNull();
    // The status is read again after the change.
    expect(sent("knowledge.vector_search_status")).toHaveLength(2);
  });

  // Fails when a scope with an override cannot return to its class default, or one that
  // follows it is offered the default again.
  it("offers the class default to a scope with an override, sent as default", async () => {
    await show(answer({ documents: [scope({ source: "upgrade" }), scope({ scope: "agent:a" })] }));
    await change(WHOLE);
    await pick("Class default (Compressed scan)");
    expect(sets()).toEqual([{ org: "dev", namespace: "docs", method: "default", dry_run: true }]);
    fireEvent.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    await settle();
    await change("Change method: Documents, Agent a");
    expect(within(dialog()).queryByRole("radio", { name: /^Class default/ })).toBeNull();
  });

  // Fails when a derived shadow's default is named by the class default, a graph no shadow
  // takes, in its row or its dialog, or its return to the default is sent otherwise.
  it("names a derived shadow's default as its scan, whatever the class default", async () => {
    const graphless = { hnsw: "No graph.", ivf: "No clusters." };
    const status = answer({
      documents: [
        scope({ scope: "derived", configured: "exact", serving: "exact", source: "override", refused: graphless }),
      ],
      conversations: [scope({ scope: "derived", refused: graphless })],
    });
    for (const c of status.classes) c.default = "hnsw";
    await show(status);
    expect(within(row("Conversations", "Derived shadow")).getByText("Default (the shadow's scan)")).toBeInTheDocument();
    expect(within(table("Conversations")).queryByText("Class default")).toBeNull();
    await change("Change method: Documents, Derived shadow");
    expect(within(dialog()).getByRole("radio", { name: "Default (the shadow's scan)" })).toBeInTheDocument();
    expect(within(dialog()).queryByRole("radio", { name: /^Class default/ })).toBeNull();
    expect(within(dialog()).getAllByText(/Graph index \(HNSW\)/)).toHaveLength(1);
    await pick("Default (the shadow's scan)");
    expect(sets()).toEqual([{ org: "dev", namespace: "docs", method: "default", scope: "derived", dry_run: true }]);
  });

  // Fails when Confirm stays usable while the dry run is out, or a late answer for an
  // earlier pick shows under a later one.
  it("keeps Confirm busy while a dry run is out, and shows only the latest pick's answer", async () => {
    const pending: ((r: Response) => void)[] = [];
    setAnswer = () => new Promise((resolve) => pending.push(resolve));
    await show(answer({ documents: [scope({ source: "override" })] }));
    await change(WHOLE);
    await pick("Graph index (HNSW)");
    expect(confirm()).toHaveTextContent("Calculating cost…");
    expect(confirm()).toHaveAttribute("aria-disabled", "true");
    expect(within(dialog()).getByRole("region", { name: "Dry run" })).toHaveAttribute("aria-busy", "true");
    await pick("Clusters (IVF)");
    const unchanged = answer({ documents: [scope()] });
    pending[0](respond({ ...unchanged, dry_run: dryRun(), changed: false }));
    await settle();
    expect(confirm()).toHaveTextContent("Calculating cost…");
    pending[1](
      respond({ ...unchanged, dry_run: dryRun({ method: "ivf", clusters: null, warnings: [] }), changed: false }),
    );
    await settle();
    await settle();
    expect(confirm()).toHaveTextContent("Confirm");
    expect(within(dialog()).queryByText("Clusters")).toBeNull();
    expect(sets().map((b) => b.method)).toEqual(["hnsw", "ivf"]);
  });

  // Fails when a refused dry run hides the server's words or its request id, leaves
  // Confirm usable, or is announced twice.
  it("shows a refused dry run in the server's words with its request id", async () => {
    const refusal =
      "This build needs 1.4 GiB of loaded memory, past the deployment's index memory budget (vector_index_memory_budget_bytes).";
    setAnswer = () =>
      respond({ detail: { code: "VALIDATION_FAILED", message: refusal } }, 422, { "x-request-id": "req-123" });
    await show(answer({ memory: [scope({ scope: "shared" })] }));
    await change(MEMORY);
    await pick("Graph index (HNSW)");
    const alert = within(dialog()).getByRole("alert");
    expect(alert).toHaveTextContent(refusal);
    expect(alert).toHaveTextContent("Request id: req-123");
    expect(live(dialog()).textContent).toBe("");
    expect(confirm()).toHaveAttribute("aria-disabled", "true");
  });

  // Fails when a server that ignored the class would be sent the change, which it would
  // apply to the documents in place of the scope asked for.
  it("disables Confirm when the dry run's server ignored the class", async () => {
    setAnswer = () =>
      respond({
        ...answer({ memory: [scope({ scope: "shared" })] }),
        dry_run: dryRun(),
        changed: false,
        ignored_args: ["vector_class"],
      });
    await show(answer({ memory: [scope({ scope: "shared" })] }));
    await change(MEMORY);
    await pick("Graph index (HNSW)");
    expect(
      within(dialog()).getByText("This server does not take a class or scope yet; nothing was changed."),
    ).toBeInTheDocument();
    expect(confirm()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(confirm());
    await settle();
    expect(sets().filter((b) => b.dry_run === false)).toEqual([]);
  });

  // Fails when a refused method can be picked, weighed, or shown without its sentence: a
  // deployment state that refuses a graph, and a method the class does not serve, which the
  // status names on every scope of the class.
  it.each([
    ["documents", WHOLE, "hnsw", "Graph index (HNSW)", "The version of every ClickHouse replica could not be read."],
    ["code", CODE, "ivf", "Clusters (IVF)", "The code class cannot use IVF yet."],
  ] as const)(
    "lists a method the server refuses on a %s row as unavailable with its sentence",
    async (cls, button, method, label, refusal) => {
      await show(answer({ [cls]: [scope({ refused: { [method]: refusal } })] }));
      await change(button);
      const radio = within(dialog()).getByRole("radio", { name: label });
      expect(radio).toHaveAttribute("aria-disabled", "true");
      expect(within(dialog()).getByText(refusal)).toBeInTheDocument();
      fireEvent.click(radio);
      await settle();
      expect(sets()).toEqual([]);
    },
  );

  // Fails when a failed build cannot be started again, or the method held is a change.
  it("weighs a failed build at once, and Retry build sends the method it holds", async () => {
    await show(answer({ documents: [scope({ configured: "hnsw", phase: "failed", source: "override" })] }));
    await change(WHOLE);
    expect(sets()).toEqual([{ org: "dev", namespace: "docs", method: "hnsw", dry_run: true }]);
    expect(confirm()).toHaveTextContent("Retry build");
    fireEvent.click(confirm());
    await settle();
    expect(sets().at(-1)).toEqual({ org: "dev", namespace: "docs", method: "hnsw", dry_run: false });
  });

  // Fails when a documents graph scope offers no fallback, its row does not name it, the
  // fallback's cost is not on screen before Confirm, or Confirm sends a method beside it,
  // which would begin a failed build again.
  it("weighs a fallback pick alone and Confirm sends the fallback alone", async () => {
    setAnswer = (body) => respond({ ...statuses[0], dry_run: dryRun({ fallback_cost: COST }), changed: !body.dry_run });
    await show(
      answer({
        documents: [
          scope({ configured: "hnsw", serving: "hnsw", phase: "failed", source: "override", fallback: "copy" }),
        ],
      }),
    );
    expect(within(row("Documents", "Whole namespace")).getByText("Falls back to the coded copy")).toBeInTheDocument();
    await change(WHOLE);
    const group = within(dialog()).getByRole("radiogroup", { name: FALLBACK });
    expect(within(group).getByRole("radio", { name: "Coded copy" })).toBeChecked();
    expect(confirm()).toHaveTextContent("Retry build");
    await pick("Exact scan", FALLBACK);
    expect(sets().at(-1)).toEqual({ org: "dev", namespace: "docs", fallback: "exact", dry_run: true });
    const figures = within(dialog()).getByRole("region", { name: "Dry run" });
    expect(figures).toHaveTextContent(COST_LINE);
    // A change of the fallback alone builds nothing: no build figures, no warning.
    expect(within(figures).queryByText("Build time")).toBeNull();
    expect(within(figures).queryByText("A replica takes 8 s to load it after a restart.")).toBeNull();
    expect(confirm()).toHaveTextContent("Confirm");
    fireEvent.click(confirm());
    await settle();
    await settle();
    expect(sets().at(-1)).toEqual({ org: "dev", namespace: "docs", fallback: "exact", dry_run: false });
    expect(toast).toHaveBeenCalledWith("Fallback set", "ok");
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when the fallback is offered beside a method that reads no graph, or a graph pick
  // with a fallback of its own sends them in two calls or prints the cost line alone.
  it("offers the fallback only beside the graph index, and weighs both in one call", async () => {
    setAnswer = (body) =>
      respond({ ...statuses[0], dry_run: dryRun({ fallback_cost: body.fallback ? COST : null }), changed: false });
    await show(answer({ documents: [scope({ source: "override", fallback: "copy" })] }));
    expect(within(row("Documents", "Whole namespace")).queryByText(/^Falls back/)).toBeNull();
    await change(WHOLE);
    expect(within(dialog()).queryByRole("radiogroup", { name: FALLBACK })).toBeNull();
    await pick("Graph index (HNSW)");
    await pick("Exact scan", FALLBACK);
    expect(sets()).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: true },
      { org: "dev", namespace: "docs", method: "hnsw", fallback: "exact", dry_run: true },
    ]);
    const figures = within(dialog()).getByRole("region", { name: "Dry run" });
    expect(within(figures).getByText("1.4 GiB loaded")).toBeInTheDocument();
    expect(within(figures).getByText(COST_LINE)).toBeInTheDocument();
    await pick("Clusters (IVF)");
    expect(within(dialog()).queryByRole("radiogroup", { name: FALLBACK })).toBeNull();
    expect(sets().at(-1)).toEqual({ org: "dev", namespace: "docs", method: "ivf", dry_run: true });
    // A scope whose status holds no fallback, as any class but documents, is offered none.
    cleanup();
    await show(
      answer({ memory: [scope({ scope: "shared", configured: "hnsw", serving: "hnsw", source: "override" })] }),
    );
    await change(MEMORY);
    expect(within(dialog()).queryByRole("radiogroup", { name: FALLBACK })).toBeNull();
  });

  // Fails when a fallback whose cost the server could not read shows no line, or a server
  // that ignored the fallback can be sent the change.
  it("says a fallback's cost could not be read, and refuses Confirm where the server ignored it", async () => {
    setAnswer = () => respond({ ...statuses[0], dry_run: dryRun(), changed: false, ignored_args: ["fallback"] });
    await show(
      answer({ documents: [scope({ configured: "hnsw", serving: "hnsw", source: "override", fallback: "copy" })] }),
    );
    await change(WHOLE);
    await pick("Exact scan", FALLBACK);
    const figures = within(dialog()).getByRole("region", { name: "Dry run" });
    expect(figures).toHaveTextContent("When the graph cannot serve, the exact scan: its cost could not be read.");
    expect(
      within(dialog()).getByText("This server does not take a fallback yet; nothing was changed."),
    ).toBeInTheDocument();
    expect(confirm()).toHaveAttribute("aria-disabled", "true");
  });

  // Fails when a scope on a default no build reads says it waits for a build, is read
  // again for ever, or cannot be set to the method that builds it, for each class whose
  // default the server answers so: a documents clusters default and a memory graph default.
  it.each([
    [
      "documents",
      "ivf",
      "No build begins for a scope that follows the class default, IVF; compressed scan serves until IVF is set for it.",
    ],
    [
      "memory",
      "hnsw",
      "No build begins for a scope that follows the class default, HNSW; compressed scan serves until HNSW is set for it.",
    ],
  ] as const)(
    "reads a %s scope on an unbuilt %s default once, and sets it to that default's method",
    async (cls, method, waits) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const id = cls === "memory" ? "shared" : "";
      const reason = "default_not_built";
      await show(answer({ [cls]: [scope({ scope: id, configured: method, phase: "queued", reason, detail: waits })] }));
      const cell = cls === "memory" ? row("Memory", "Shared memories") : row("Documents", "Whole namespace");
      expect(within(cell).getByText(waits)).toBeInTheDocument();
      expect(within(cell).queryByText("Waiting for a build slot")).toBeNull();
      await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
      expect(sent("knowledge.vector_search_status")).toHaveLength(1);
      await change(cls === "memory" ? MEMORY : WHOLE);
      const label = method === "ivf" ? "Clusters (IVF)" : "Graph index (HNSW)";
      expect(within(dialog()).getByRole("radio", { name: label })).toBeChecked();
      expect(within(dialog()).queryByText(/Waiting for a build slot/)).toBeNull();
      const target = cls === "memory" ? { vector_class: "memory", scope: "shared" } : {};
      expect(sets()).toEqual([{ org: "dev", namespace: "docs", method, ...target, dry_run: true }]);
      expect(confirm()).toHaveTextContent("Confirm");
      expect(confirm()).not.toHaveAttribute("aria-disabled");
      expect(await axeViolations(dialog())).toEqual([]);
    },
  );

  // Fails when a graph a scope holds while every index is switched off, set for it or its
  // class default, says it waits for a build slot, or is read again for ever, though no
  // build begins until the budget is raised; or when its dialog takes the graph it holds
  // for a change, or for one the server refuses.
  it.each(["override", "default"] as const)(
    "reads a graph scope (%s) at budget 0 once, with no phase",
    async (source) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const off =
        "Graph and cluster indexes are switched off on this deployment (vector_index_memory_budget_bytes is 0); compressed scan serves.";
      const refusal =
        "Graph and cluster indexes are switched off on this deployment (vector_index_memory_budget_bytes is 0). Ask a platform admin to turn them back on.";
      // Budget 0 refuses a graph and clusters on the scope, as the set does.
      const refused = { hnsw: refusal, ivf: refusal };
      await show(
        answer({
          documents: [scope({ configured: "hnsw", phase: "queued", source, reason: "disabled", detail: off, refused })],
        }),
      );
      expect(within(row("Documents", "Whole namespace")).getByText(off)).toBeInTheDocument();
      expect(within(row("Documents", "Whole namespace")).queryByText("Waiting for a build slot")).toBeNull();
      await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
      expect(sent("knowledge.vector_search_status")).toHaveLength(1);
      await change(WHOLE);
      const radio = within(dialog()).getByRole("radio", { name: "Graph index (HNSW)" });
      expect(radio).toBeChecked();
      expect(radio).not.toHaveAttribute("aria-disabled");
      // The clusters alone are refused: the graph is the method the scope holds.
      expect(within(dialog()).getAllByText(refusal)).toHaveLength(1);
      expect(within(dialog()).getByText(/This is what the scope holds/)).toBeInTheDocument();
      expect(within(dialog()).queryByText(/Waiting for a build slot/)).toBeNull();
      expect(sets()).toEqual([]);
    },
  );

  // Fails when a scope on a default whose build is coming is taken for one no build reads:
  // its phase hidden, its status read once, and a set of the method it holds weighed and
  // offered as a change that writes a row and builds nothing.
  it.each([
    [
      "documents",
      "hnsw",
      "queued",
      "The build waits for a free slot under vector_index_builds_in_flight_per_org. It starts on its own, oldest first; compressed scan serves until it is ready.",
    ],
    [
      "documents",
      "hnsw",
      "backfill_pending",
      "This namespace is past the graph minimum (knowledge_vector_index_min_chunks); compressed scan serves until each of its sources has completed its first full listing, and the graph is built on its own then.",
    ],
    ["memory", "ivf", "not_built", "The graph is not built; compressed scan serves until it is."],
  ] as const)(
    "shows a %s scope on a %s default whose build is coming (%s) waiting, and reads it again",
    async (cls, method, reason, waits) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const id = cls === "memory" ? "shared" : "";
      await show(answer({ [cls]: [scope({ scope: id, configured: method, phase: "queued", reason, detail: waits })] }));
      const cell = cls === "memory" ? row("Memory", "Shared memories") : row("Documents", "Whole namespace");
      expect(within(cell).getByText("Waiting for a build slot")).toBeInTheDocument();
      expect(within(cell).getByText(waits)).toBeInTheDocument();
      await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
      await settle();
      expect(sent("knowledge.vector_search_status")).toHaveLength(2);
      await change(cls === "memory" ? MEMORY : WHOLE);
      const label = method === "ivf" ? "Clusters (IVF)" : "Graph index (HNSW)";
      expect(within(dialog()).getByRole("radio", { name: label })).toBeChecked();
      expect(within(dialog()).getByText(/Waiting for a build slot/)).toBeInTheDocument();
      expect(sets()).toEqual([]);
      expect(confirm()).toHaveAttribute("aria-disabled", "true");
    },
  );

  // Fails when a dry run of clusters below the threshold claims a cluster count.
  it("shows no clusters for an ivf dry run read as one cluster, and its warning", async () => {
    setAnswer = () =>
      respond({
        ...answer({ documents: [scope()] }),
        dry_run: dryRun({
          method: "ivf",
          parts: 0,
          clusters: null,
          warnings: [
            { code: "one_cluster", setting: null, text: "Read as one cluster until it holds 1,000,000 rows." },
          ],
        }),
        changed: false,
      });
    await show(answer({ documents: [scope()] }));
    await change(WHOLE);
    await pick("Clusters (IVF)");
    expect(within(dialog()).queryByText("Clusters")).toBeNull();
    expect(within(dialog()).getByText("Read as one cluster until it holds 1,000,000 rows.")).toBeInTheDocument();
  });

  // Fails when a collection's methods are read or set on another address, or its admin
  // gets no Change.
  it("reads and sets a collection's methods on its address", async () => {
    await show(answer({ documents: [scope()] }), { namespace: "col-x" });
    expect(sent("knowledge.vector_search_status")).toEqual([{ org: "dev", namespace: "col-x" }]);
    await change(WHOLE);
    await pick("Graph index (HNSW)");
    expect(sets()).toEqual([{ org: "dev", namespace: "col-x", method: "hnsw", dry_run: true }]);
  });

  // Fails when a refused status is reworded, so a collection the caller cannot reach reads
  // otherwise than one that does not exist, or another failure hides its request id.
  it("shows a refused status in the server's words, and another failure with its request id", async () => {
    const missing = "Namespace col-x not found or you have no role on it.";
    await show(respond({ detail: { code: "RESOURCE_NOT_FOUND", message: missing } }, 404), { namespace: "col-x" });
    expect(screen.getByText(missing)).toBeInTheDocument();
    cleanup();
    await show(respond({ detail: { code: "INTERNAL", message: "boom" } }, 500, { "x-request-id": "req-9" }));
    expect(screen.getByRole("alert")).toHaveTextContent("req-9");
    cleanup();
    await show(respond({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404));
    expect(screen.getByText("Nothing to set here yet.")).toBeInTheDocument();
  });

  // Fails when a moving scope is not read again, the shared answers render otherwise than
  // the command line prints them, a phase change goes unsaid or a figure is said.
  it("reads a moving scope again, says each phase change once, and never a figure", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const [backfilling, clustering, served] = progress.statuses as unknown as VectorSearchStatus[];
    const moved = structuredClone(clustering);
    moved.classes[0].scopes[0].progress = 61;
    await show([backfilling, clustering, moved, served]);
    const whole = () => row("Documents", "Whole namespace");
    expect(screen.getByTestId("vector-search-copy").textContent).toBe(progress.lines[0][0]);
    expect(within(whole()).getByText("Waiting for a build slot")).toBeInTheDocument();
    expect(live().textContent).toBe("");
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    await settle();
    expect(within(whole()).getByText("Clustering 42%")).toBeInTheDocument();
    expect(live().textContent).toBe("Documents, Whole namespace: Clustering");
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    await settle();
    expect(within(whole()).getByText("Clustering 61%")).toBeInTheDocument();
    expect(live().textContent).toBe("Documents, Whole namespace: Clustering");
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    await settle();
    expect(within(whole()).getByText("Serving IVF, 812 clusters")).toBeInTheDocument();
    expect(live().textContent).toBe("Documents, Whole namespace: Ready");
    // Ready, and the copy ready: nothing moves, and nothing is read again.
    const reads = sent("knowledge.vector_search_status").length;
    await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(reads);
  });

  // Fails when the live region says a scope waits for a build slot that its row leaves
  // unsaid, because every index was switched off while it was being built.
  it("says the server's sentence when a build in progress is switched off", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const off =
      "Graph and cluster indexes are switched off on this deployment (vector_index_memory_budget_bytes is 0); compressed scan serves.";
    // A memory scope's graph build reports no progress; the drop row turns it `off`.
    const graph = { scope: "private", configured: "hnsw", source: "override" } as const;
    await show([
      answer({ memory: [scope({ ...graph, phase: "building", reason: "building" })] }),
      answer({ memory: [scope({ ...graph, phase: "queued", reason: "disabled", detail: off })] }),
    ]);
    expect(within(row("Memory", "Namespace's own memories")).getByText("Building")).toBeInTheDocument();
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    await settle();
    expect(within(row("Memory", "Namespace's own memories")).getByText(off)).toBeInTheDocument();
    expect(live().textContent).toBe(`Memory, Namespace's own memories: ${off.slice(0, -1)}`);
    expect(screen.queryByText(/Waiting for a build slot/)).toBeNull();
    // No build comes: the status is not read again.
    const reads = sent("knowledge.vector_search_status").length;
    await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(reads);
  });

  // Fails when an admin's budget line is left out, or a switched-off budget reads as a share.
  it("shows an admin the org's budget use", async () => {
    await show(answer({ documents: [scope()] }, { org_budget: { memory_share: null, parts_share: 0.18 } }));
    expect(
      screen.getByText("Organization budget use: index memory budget switched off, parts 18%"),
    ).toBeInTheDocument();
  });
});

describe("the Vector search settings by role", () => {
  async function openSettings(role: MyNamespaceEntry["role"]) {
    signIn(role);
    statuses = [answer({ documents: [scope()] })];
    render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace="docs" />);
    await settle();
    await settle();
  }

  // Fails when a viewer's settings give a change control, or an admin's read the methods
  // before the tab is shown.
  it("stacks the rows read-only for a viewer, and reads them on an admin's tab once shown", async () => {
    await openSettings("viewer");
    expect(await screen.findByRole("table", { name: "Documents" }, WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Change method/ })).toBeNull();
    cleanup();
    fetchMock.mockClear();
    await openSettings("admin");
    expect(sent("knowledge.vector_search_status")).toEqual([]);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Vector search" }));
    await settle();
    await settle();
    expect(screen.getByRole("button", { name: WHOLE })).toBeInTheDocument();
    expect(sent("knowledge.vector_search_status")).toEqual([{ org: "dev", namespace: "docs" }]);
  });
});
