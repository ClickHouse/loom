/** A namespace's Vector search settings: each class's default, read-only, and the documents
 *  class's row with its configured and serving methods and its state, all from the status
 *  the server answers. A caller who may change the method gets a Change button; the dialog
 *  it opens sends a dry run of the pick, shows what the change takes, and sends the change
 *  itself only on Confirm. A viewer gets the rows alone. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { NamespaceVectorSearchControl } from "./NamespaceVectorSearchControl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { toast } from "../components/Toast";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import type { MyNamespaceEntry, NamespaceInfo, VectorSearchStatus } from "../api";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const WAIT = { timeout: 5000 };
const CHANGE = "Change method: Documents, Whole namespace";
const SCAN = "Scan";
const GRAPH = "Graph index (HNSW)";
// The scan serving a namespace the threshold watch has not judged: of a kind not known.
const SERVING_SCAN = "Serving the scan";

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

/** A namespace on the scan that may take an index, on a deployment whose vector width the
 *  benchmark has a row for. */
const OFF: VectorSearchStatus = {
  method: "brute_force",
  state: "off",
  serving: false,
  detail: "",
  chunks_live: 1_200_000,
  chunks_indexed: 0,
  checked_recall: null,
  index_bytes: 0,
  memory_bytes: 0,
  estimate: { storage_bytes: 8_053_063_680, memory_bytes: 790_835_200, build_seconds: 1_740 },
  reference: {
    chunks: 1_000_000,
    recall_hnsw: 0.962,
    recall_brute_force: 1,
    p95_hnsw_ms: 41.26,
    p95_brute_force_ms: 388.9,
  },
  eligible: true,
  refusal: "",
  class_defaults: [
    { vector_class: "documents", method: "codes_first", exact_tables: [] },
    { vector_class: "memory", method: "codes_first", exact_tables: [] },
  ],
};
const BUILDING: VectorSearchStatus = { ...OFF, method: "hnsw", state: "building", chunks_indexed: 300_000 };
const READY: VectorSearchStatus = {
  ...OFF,
  method: "hnsw",
  state: "ready",
  serving: true,
  chunks_indexed: 1_200_000,
  checked_recall: 0.97,
  index_bytes: 8_160_437_862,
  memory_bytes: 805_306_368,
};

// A build that failed its recall check, in the server's words, and one whose graphs failed
// to build, which the server answers with the building reason and sentence.
const RECALL_FAILED: VectorSearchStatus = {
  ...READY,
  state: "failed",
  serving: false,
  reason: "recall_check_failed",
  detail:
    "The index failed the recall check on this namespace's own chunks. Set the method to hnsw again to build it again.",
};
const BUILD_FAILED: VectorSearchStatus = {
  ...READY,
  state: "failed",
  serving: false,
  reason: "building",
  detail: "The index is being built. Searches use brute force until it is ready.",
};

// The server's times carry their zone; these are minutes before the call.
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

/** `READY` with what the status answers about the build. */
function built(): VectorSearchStatus {
  return {
    ...READY,
    reason: "",
    embedding_model: "text-embedding-3-small",
    embedding_dim: 1536,
    parts: 12,
    dead_share: 0.025,
    built_at: ago(3 * 24 * 60),
    verified_at: ago(2),
  };
}
const BUILT_LINE =
  "text-embedding-3-small, 1,536 dimensions · built 3d ago · last verified 2m ago · 12 parts · 2.5% of rows are dead";

const answer = (body: unknown, code = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status: code, headers });

// The control runs on the real clients over a fake `fetch`, so a test reads the body the
// server would receive. `status` is what the status op answers (null: a server without the
// op); `setAnswer` what a set answers, by default the status with `changed`.
let status: VectorSearchStatus | Response | null;
let setAnswer: ((body: { method: string; dry_run: boolean }) => Response | Promise<Response>) | null;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  if (path === "/v1/namespace.get") return answer({ found: true, ...info });
  if (path === "/v1/extraction_policy.get")
    return answer({ detail: { code: "AUTH_INSUFFICIENT", message: "refused" } }, 403);
  if (path === "/v1/insights.sql_access")
    return answer({ detail: { code: "NOT_FOUND", message: "unknown operation" } }, 404);
  if (path === "/v1/knowledge.vector_search_status") {
    if (status instanceof Response) return status.clone();
    return status ? answer(status) : answer({ detail: { code: "NOT_FOUND", message: "unknown operation" } }, 404);
  }
  if (path !== "/v1/knowledge.vector_search_set") throw new Error(`unexpected call: ${path}`);
  const body = JSON.parse(init.body) as { method: string; dry_run: boolean };
  if (setAnswer) return setAnswer(body);
  return answer({ ...(status as VectorSearchStatus), changed: !body.dry_run });
});

// What each call of `op` sent, without the name the dashboard signs every call with.
const sent = (op: string) =>
  fetchMock.mock.calls
    .filter(([path]) => path === `/v1/${op}`)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });

const settle = () =>
  act(async () => {
    if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(0);
    else await new Promise((resolve) => setTimeout(resolve, 0));
  });

function signIn(role: MyNamespaceEntry["role"] | null, roles: string[] = ["USER"]) {
  useStore.setState({
    identity: { org: "dev", namespace: "docs", agent: "me" },
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles },
    myNamespaces: role
      ? [
          {
            namespace: info.namespace,
            role,
            status: "active",
            visibility: "private",
            description: "",
            joined_at: null,
            is_new: false,
          },
        ]
      : [],
  });
}

async function show(
  answers: VectorSearchStatus | Response | null,
  { readOnly = false, namespace = "docs" }: { readOnly?: boolean; namespace?: string } = {},
) {
  status = answers;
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
}

const table = () => screen.getByRole("table", { name: "Documents" });
// Each cell's text after the column name Click UI repeats in it for narrow screens.
const cells = () => {
  const headings = within(table())
    .getAllByRole("columnheader")
    .map((th) => th.textContent ?? "");
  return within(table())
    .getAllByRole("cell")
    .map((c, i) => (c.textContent ?? "").slice(headings[i].length));
};
const dialog = () => screen.findByRole("dialog", { name: CHANGE }, WAIT);
const confirmButton = (d: HTMLElement) => within(d).getByRole("button", { name: /Confirm|Retry build|Calculating/ });

async function openDialog(): Promise<HTMLElement> {
  await userEvent.click(screen.getByRole("button", { name: CHANGE }));
  const d = await dialog();
  await settle();
  return d;
}

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  setAnswer = null;
  signIn("admin");
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  useStore.setState({ identity: null, whoami: null, myNamespaces: null });
});

describe("NamespaceVectorSearchControl", () => {
  // Fails when a row's method is named by its id, a default is missing, or the table has no
  // name of its own.
  it("shows each class default and the documents row with its Change button", async () => {
    await show(OFF);
    expect(sent("knowledge.vector_search_status")).toEqual([{ org: "dev", namespace: "docs" }]);
    expect(
      within(screen.getByRole("list", { name: "Class defaults" }))
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([
      "Default for documents: Compressed scan, a deployment setting",
      "Default for memory: Compressed scan, a deployment setting",
    ]);
    expect(cells()).toEqual(["Whole namespace", SCAN, SERVING_SCAN, "Ready", "Change"]);
    expect(screen.getByRole("button", { name: CHANGE })).toBeInTheDocument();
    // Only a platform admin changes a default.
    expect(screen.queryByRole("link", { name: /Deployment settings/ })).toBeNull();
    expect(sent("knowledge.vector_search_set")).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a viewer is offered a change the server refuses.
  it("a viewer sees the rows and no button", async () => {
    await show(RECALL_FAILED, { readOnly: true });
    expect(cells()).toEqual(["Whole namespace", GRAPH, SERVING_SCAN, `Build failed${RECALL_FAILED.detail}`]);
    expect(within(table()).queryAllByRole("button")).toEqual([]);
    expect(screen.queryByRole("button", { name: CHANGE })).toBeNull();
  });

  // Fails when a failed build reads as one being built: the server answers the building
  // sentence for a build whose graphs failed to build.
  it("a failed build says no sentence its phase contradicts", async () => {
    await show(BUILD_FAILED, { readOnly: true });
    expect(cells()).toEqual(["Whole namespace", GRAPH, SERVING_SCAN, "Build failed"]);
  });

  // Fails when the role read from the namespace list stops gating the button.
  it("a viewer of the namespace gets no button even outside the read-only pane", async () => {
    signIn("viewer");
    await show(OFF);
    expect(cells()).toEqual(["Whole namespace", SCAN, SERVING_SCAN, "Ready"]);
    expect(screen.queryByRole("button", { name: CHANGE })).toBeNull();
  });

  // Fails when a platform admin's link to a default is built by hand or names no setting.
  it("a platform admin's default links to its setting on Deployment settings", async () => {
    signIn(null, ["PLATFORM_ADMIN"]);
    await show(OFF);
    // Its name starts with the words it shows.
    const link = screen.getByRole("link", { name: "Change in Deployment settings: the memory default" });
    const href = new URL(link.getAttribute("href") ?? "", "http://localhost");
    expect(href.pathname).toBe("/admin/settings");
    expect(href.searchParams.get("q")).toBe("vector_method_default_memory");
  });

  // Fails when the dialog opens on no pick the watch recommended, or prices it without a
  // dry run, or shows Confirm before the cost.
  it("opens on the recommended method and shows its dry run before Confirm", async () => {
    await show({ ...OFF, recommended: ["hnsw"] });
    const d = await openDialog();
    expect(within(d).getByRole("radio", { name: GRAPH })).toBeChecked();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: true },
    ]);
    const lines = within(d).getByRole("region", { name: "Dry run" });
    expect(lines).toHaveTextContent("Storage7.5 GiB more on disk");
    expect(lines).toHaveTextContent("Memory754.2 MiB of ClickHouse memory, loaded");
    expect(lines).toHaveTextContent("Build timeabout 29 minutes");
    expect(lines).toHaveTextContent(
      "Search p9541.3 ms against 388.9 ms for the scan, in the benchmark at 1,000,000 chunks",
    );
    expect(lines).toHaveTextContent("Recall962 of every 1,000 true top-ten results");
    expect(confirmButton(d)).toHaveTextContent("Confirm");
    expect(confirmButton(d)).not.toHaveAttribute("aria-disabled");
    expect(within(d).getByText("Cost calculated")).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when opening the dialog sends anything before the pick moves off the method held.
  it("sends nothing until the pick differs from the method held", async () => {
    await show(OFF);
    const d = await openDialog();
    expect(within(d).getByRole("radio", { name: SCAN })).toBeChecked();
    expect(sent("knowledge.vector_search_set")).toEqual([]);
    expect(within(d).getByRole("region", { name: "Dry run" })).toHaveTextContent(
      "This is the method the namespace holds.",
    );
    expect(confirmButton(d)).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(within(d).getByRole("radio", { name: GRAPH }));
    await settle();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: true },
    ]);
  });

  // Fails when Cancel sends the change, or reads anything again.
  it("Cancel sends nothing more", async () => {
    await show({ ...OFF, recommended: ["hnsw"] });
    const d = await openDialog();
    await userEvent.click(within(d).getByRole("button", { name: "Cancel" }));
    await settle();
    expect(screen.queryByRole("dialog", { name: CHANGE })).toBeNull();
    expect(sent("knowledge.vector_search_set")).toHaveLength(1);
    expect(sent("knowledge.vector_search_status")).toHaveLength(1);
  });

  // Fails when Confirm sends anything but the dry run's change for real, or leaves the row
  // as it was.
  it("Confirm sends the change and reads the status again", async () => {
    await show({ ...OFF, recommended: ["hnsw"] });
    const d = await openDialog();
    status = { ...BUILDING, chunks_indexed: 0 };
    await userEvent.click(confirmButton(d));
    await settle();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: true },
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: false },
    ]);
    expect(toast).toHaveBeenCalledWith("Index build started", "ok");
    expect(screen.queryByRole("dialog", { name: CHANGE })).toBeNull();
    expect(sent("knowledge.vector_search_status")).toHaveLength(2);
    expect(cells()).toEqual(["Whole namespace", GRAPH, SERVING_SCAN, "Building: 0 of 1,200,000 chunks", "Change"]);
  });

  // Fails when Confirm can be pressed on a cost not yet known, or the wait is not said.
  it("while the dry run is out Confirm waits and the region is busy", async () => {
    let answerDry: () => void = () => undefined;
    setAnswer = () =>
      new Promise((resolve) => {
        answerDry = () => resolve(answer({ ...OFF, changed: false }));
      });
    await show({ ...OFF, recommended: ["hnsw"] });
    const d = await openDialog();
    expect(confirmButton(d)).toHaveTextContent("Calculating cost…");
    expect(confirmButton(d)).toHaveAttribute("aria-disabled", "true");
    expect(within(d).getByRole("region", { name: "Dry run" })).toHaveAttribute("aria-busy", "true");
    await userEvent.click(confirmButton(d));
    expect(sent("knowledge.vector_search_set")).toHaveLength(1);
    answerDry();
    await settle();
    expect(confirmButton(d)).toHaveTextContent("Confirm");
    expect(within(d).getByRole("region", { name: "Dry run" })).not.toHaveAttribute("aria-busy");
    expect(within(d).getByText("Cost calculated")).toBeInTheDocument();
  });

  // Fails when a later dry run's answer leaves the live region as it was, so it is not said.
  it("clears the live region for each dry run and for the method held", async () => {
    await show({ ...OFF, recommended: ["hnsw"] });
    const d = await openDialog();
    const live = () =>
      within(d)
        .getAllByRole("status")
        .find((el) => el.classList.contains("sr-only")) as HTMLElement;
    expect(live()).toHaveTextContent("Cost calculated");
    await userEvent.click(within(d).getByRole("radio", { name: SCAN }));
    await settle();
    expect(live()).toBeEmptyDOMElement();
    let answerDry: () => void = () => undefined;
    setAnswer = () =>
      new Promise((resolve) => {
        answerDry = () => resolve(answer({ ...OFF, changed: false }));
      });
    await userEvent.click(within(d).getByRole("radio", { name: GRAPH }));
    await settle();
    expect(live()).toBeEmptyDOMElement();
    answerDry();
    await settle();
    expect(live()).toHaveTextContent("Cost calculated");
  });

  // Fails when a change another admin made first is reported as one this call started.
  it("says when Confirm found the method already set", async () => {
    setAnswer = () => answer({ ...OFF, method: "hnsw", state: "building", changed: false });
    await show({ ...OFF, recommended: ["hnsw"] });
    const d = await openDialog();
    await userEvent.click(confirmButton(d));
    await settle();
    expect(toast).toHaveBeenCalledWith("Already set; nothing changed", "ok");
    expect(toast).not.toHaveBeenCalledWith("Index build started", "ok");
  });

  // Fails when a failed dry run loses the server's words or the id to quote.
  it("a failed dry run shows the server's words and its request id", async () => {
    setAnswer = () =>
      answer({ detail: { code: "INVALID_INPUT", message: "the method is not one this namespace takes" } }, 422, {
        "X-Request-Id": "req-123",
      });
    await show({ ...OFF, recommended: ["hnsw"] });
    const d = await openDialog();
    const alert = within(d).getByRole("alert");
    expect(alert).toHaveTextContent("the method is not one this namespace takes");
    expect(alert).toHaveTextContent("Request id req-123.");
    expect(confirmButton(d)).toHaveAttribute("aria-disabled", "true");
  });

  // Fails when a method the server refuses can be picked, or is offered without its reason.
  it("a refused method is listed with its sentence and takes no pick", async () => {
    const refusal = "This namespace has 1,200 chunks. The index is offered from 200,000.";
    await show({ ...OFF, chunks_live: 1_200, eligible: false, refusal });
    const d = await openDialog();
    const graph = within(d).getByRole("radio", { name: GRAPH });
    expect(graph).toHaveAttribute("aria-disabled", "true");
    expect(graph).toHaveAccessibleDescription(refusal);
    await userEvent.click(graph);
    await settle();
    expect(within(d).getByRole("radio", { name: SCAN })).toBeChecked();
    expect(sent("knowledge.vector_search_set")).toEqual([]);
  });

  // Fails when a dry run that answers a refusal still lets the change through.
  it("a dry run that answers a refusal blocks Confirm", async () => {
    const refusal = "Vector indexes are turned off for this deployment.";
    setAnswer = () => answer({ ...OFF, eligible: false, refusal, changed: false });
    await show({ ...OFF, recommended: ["hnsw"] });
    const d = await openDialog();
    expect(within(d).getByRole("alert")).toHaveTextContent(refusal);
    expect(confirmButton(d)).toHaveAttribute("aria-disabled", "true");
  });

  // Fails when a failed build cannot be started again, or is started without its cost.
  it("a failed build prices its retry at once and offers Retry build", async () => {
    await show(BUILD_FAILED);
    const d = await openDialog();
    expect(within(d).getByRole("radio", { name: GRAPH })).toBeChecked();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: true },
    ]);
    expect(confirmButton(d)).toHaveTextContent("Retry build");
    expect(confirmButton(d)).not.toHaveAttribute("aria-disabled");
  });

  // Fails when a removal is priced as a build, or does not say what it frees, or when the
  // dialog does not open on the scan the watch recommends, compressed or exact.
  it.each(["codes_first", "exact"] as const)(
    "the %s scan's dry run on an index says what the removal frees",
    async (scan) => {
      await show({ ...READY, recommended: [scan] });
      const d = await openDialog();
      expect(sent("knowledge.vector_search_set")).toEqual([
        { org: "dev", namespace: "docs", method: "brute_force", dry_run: true },
      ]);
      const lines = within(d).getByRole("region", { name: "Dry run" });
      expect(lines).toHaveTextContent("Storage7.6 GiB freed");
      expect(lines).toHaveTextContent("Memory768.0 MiB of ClickHouse memory freed");
      await userEvent.click(confirmButton(d));
      await settle();
      expect(toast).toHaveBeenCalledWith("Index removed", "ok");
    },
  );

  // Fails when a build is read once and never again, when a figure alone is announced, or
  // when the first answer is announced.
  it("a build in progress is read again until ready, and only a phase that moved is said", async () => {
    vi.useFakeTimers();
    await show(BUILDING);
    const live = () => screen.getAllByRole("status").find((el) => el.classList.contains("sr-only")) as HTMLElement;
    expect(cells()[3]).toBe("Building: 300,000 of 1,200,000 chunks");
    expect(live()).toBeEmptyDOMElement();
    status = { ...BUILDING, chunks_indexed: 600_000 };
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    expect(cells()[3]).toBe("Building: 600,000 of 1,200,000 chunks");
    expect(live()).toBeEmptyDOMElement();
    status = READY;
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(3);
    expect(cells()[2]).toBe("Serving HNSW");
    expect(live()).toHaveTextContent("Documents, Whole namespace: Ready");
    await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(3);
  });

  // Fails when a build waiting for a slot or held for memory reads as copying chunks.
  it("a queued or a held build says so with the server's sentence", async () => {
    const queued = "The build waits for a free slot under vector_index_builds_in_flight.";
    await show({ ...BUILDING, chunks_indexed: 0, reason: "queued", detail: queued });
    expect(cells()[3]).toBe(`Waiting for a build slot${queued}`);
    cleanup();
    const held = "The build is held: its loaded bytes would pass vector_index_memory_org_share_max.";
    await show({ ...BUILDING, reason: "held", detail: held });
    expect(cells()[3]).toBe(`Held${held}`);
  });

  // Fails when a namespace whose method is `hnsw`, on a deployment with indexes turned off,
  // reads as ready, or without the word that searches use the scan.
  it("an index turned off for the deployment says so, and searches use the scan", async () => {
    const DISABLED = "Vector indexes are turned off for this deployment: vector_index_memory_budget_bytes is 0.";
    vi.useFakeTimers();
    await show(
      {
        ...READY,
        state: "off",
        serving: false,
        reason: "disabled",
        detail: DISABLED,
        eligible: false,
        refusal: DISABLED,
      },
      { readOnly: true },
    );
    expect(cells()).toEqual(["Whole namespace", GRAPH, SERVING_SCAN, `Turned off${DISABLED}`]);
    // It moves on only when the deployment changes: no read again.
    await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(1);
  });

  // Fails when the scan the threshold watch found serving is named another kind.
  it("names the scan serving the namespace as the threshold watch found it", async () => {
    await show({ ...OFF, evaluated_method: "exact" });
    expect(cells().slice(1, 3)).toEqual([SCAN, "Serving exact scan"]);
  });

  // Fails when a ready index shows less than the status answers, or a guess for a field it
  // lacks.
  it("a ready index shows its recall, its sizes and what it is built of", async () => {
    const ready = { ...built(), memory_counted_by: "observed" as const };
    await show(ready);
    expect(screen.getByText(/^Checked on 30 of this namespace's own chunks/)).toHaveTextContent(
      "Checked on 30 of this namespace's own chunks: 291 of 300 true results found. " +
        "The index takes 7.6 GiB on disk and 768.0 MiB of ClickHouse memory loaded (observed).",
    );
    const line = screen.getByTestId("vector-search-index");
    expect(line.textContent).toBe(BUILT_LINE);
    expect([...line.querySelectorAll("time")].map((t) => t.getAttribute("datetime"))).toEqual([
      ready.built_at,
      ready.verified_at,
    ]);
    cleanup();
    await show({ ...READY, parts: 1, dead_share: 0 });
    expect(screen.getByTestId("vector-search-index").textContent).toBe("1 part · 0.0% of rows are dead");
    cleanup();
    await show({ ...built(), state: "building" });
    expect(screen.queryByTestId("vector-search-index")).toBeNull();
  });

  // Fails when a replica that has not loaded the graphs reads as loaded.
  it("a warming index shows each replica and whether it has loaded the graphs", async () => {
    const detail = "A ClickHouse replica has not loaded the index since it started.";
    await show({
      ...built(),
      serving: false,
      reason: "warming",
      detail,
      replicas: [
        { replica: "1", warm: true, warmed_at: ago(4), warmup_seconds: 41.6 },
        { replica: "2", warm: false, warmed_at: null, warmup_seconds: null },
      ],
    });
    expect(cells()[3]).toBe(`Loading on replicas${detail}`);
    const rows = within(screen.getByTestId("vector-search-replicas")).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Replica 1: loaded 4m ago, 42 s after a restart",
      "Replica 2: not loaded yet, searches use the scan",
    ]);
  });

  // Fails when the first read shows nothing, an empty namespace a table of nothing, or a
  // namespace of memories is told it holds no vectors: the status counts document chunks
  // of the embedding model searches use.
  it("shows a skeleton while it reads, and says when the namespace holds no documents", async () => {
    status = { ...OFF, chunks_live: 0, embedding_model: "text-embedding-3-small" };
    render(<NamespaceVectorSearchControl org="dev" namespace="docs" empty={null} />);
    expect(screen.getByRole("status", { name: "Loading the vector search methods" })).toBeInTheDocument();
    await settle();
    expect(
      screen.getByText("This namespace holds no documents embedded with text-embedding-3-small yet."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByRole("list", { name: "Class defaults" })).toBeInTheDocument();
  });

  // Fails when a server one release behind turns the tab into an error, or a refusal is
  // reworded.
  it("a server without the op shows what the tab says instead, and a refusal its own words", async () => {
    await show(null);
    expect(screen.getByText("Nothing to set here yet.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    cleanup();
    await show(answer({ detail: { code: "RESOURCE_NOT_FOUND", message: "namespace col-x not found" } }, 404), {
      namespace: "col-x",
    });
    expect(screen.getByText("namespace col-x not found")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();
    cleanup();
    await show(answer({ detail: { code: "INTERNAL_ERROR", message: "boom" } }, 500));
    expect(screen.getByRole("button", { name: /Retry/ })).toBeInTheDocument();
  });

  // Fails when a collection's methods are read or set anywhere but its own address, or its
  // admin is refused by a role the namespace list cannot hold.
  it("a collection's control calls the operations on its address", async () => {
    signIn(null);
    await show({ ...OFF, recommended: ["hnsw"] }, { namespace: "col-x" });
    expect(sent("knowledge.vector_search_status")).toEqual([{ org: "dev", namespace: "col-x" }]);
    await openDialog();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "col-x", method: "hnsw", dry_run: true },
    ]);
  });
});

describe("NamespaceSettingsDialog Vector search", () => {
  // Fails when a member below admin cannot read the methods, or is offered a change.
  it("below admin, the Vector search section shows the rows read-only", async () => {
    signIn("viewer");
    status = OFF;
    render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace="docs" />);
    await settle();
    const section = await screen.findByRole("region", { name: "Vector search" }, WAIT);
    expect(within(section).getByRole("table", { name: "Documents" })).toBeInTheDocument();
    expect(within(section).queryByRole("button")).toBeNull();
  });

  // Fails when a link's tab is ignored, so an admin lands on General.
  it("opens on the tab a link names", async () => {
    status = OFF;
    render(
      <NamespaceSettingsDialog
        open
        onOpenChange={() => undefined}
        org="dev"
        namespace="docs"
        initialTab="vector_search"
      />,
    );
    await settle();
    expect(await screen.findByRole("tab", { name: "Vector search", selected: true }, WAIT)).toBeInTheDocument();
    const panel = screen.getByRole("tabpanel", { name: "Vector search" });
    expect(within(panel).getByRole("button", { name: CHANGE })).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "General" }));
    expect(screen.getByLabelText("Description")).toBeInTheDocument();
  });
});
