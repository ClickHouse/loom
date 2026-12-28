import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import type { VectorSearchReport, VectorSearchReportEntry } from "../../api";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { NO_RECOMMENDATION } from "../../lib/vectorMethods";
import { cleanup, fireEvent, render, screen } from "../../test/rtl";
import HealthIndexMethods, { reportState } from "./HealthIndexMethods";

vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return { ...actual, vectorSearchReport: vi.fn() };
});

const ENTRY: VectorSearchReportEntry = {
  org: "acme",
  namespace: "support",
  label: "",
  vector_class: "memory",
  scope: "shared",
  scope_kind: "memory",
  configured: "codes_first",
  serving: "codes_first",
  threshold_state: "report",
  not_helping: false,
  share: 0.92,
  binding: "vector_rows",
  scan_cpu_share: 0.31,
  scope_vectors: 980_000,
  projected_p95_ms: 230,
  cpu_ms_per_search: 460,
  filtered_share: 0.04,
  rate_source: "ledger",
  recommended: ["hnsw"],
  cost: { storage_bytes: 1, memory_bytes: 1288490188, build_seconds: 2400 },
  flags: ["method_threshold_passed"],
  evaluated_at: "2026-01-01T00:00:00Z",
};

function page(over: Partial<VectorSearchReport> = {}): VectorSearchReport {
  return {
    entries: [ENTRY],
    next_cursor: null,
    last_pass_at: new Date().toISOString(),
    report_share: 0.8,
    degraded: [],
    ...over,
  };
}

describe("HealthIndexMethods", () => {
  beforeEach(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "me" },
      whoami: { authenticated: true, subject: "a@example.com", org: "acme", roles: ["ORG_ADMIN"] },
    });
  });
  afterEach(() => {
    cleanup();
    vi.mocked(api.vectorSearchReport).mockReset();
    useStore.setState({ identity: null, whoami: null });
  });

  it("reads its own org and shows each scope in the server's order", async () => {
    const mirror = {
      ...ENTRY,
      scope: "mirror",
      scope_kind: "mirror" as const,
      recommended: [],
      cost: null,
      scan_cpu_share: 0.1,
      projected_p95_ms: 1234.4,
      cpu_ms_per_search: 24680.2,
    };
    vi.mocked(api.vectorSearchReport).mockResolvedValue(page({ entries: [ENTRY, mirror] }));
    render(<HealthIndexMethods />);
    expect(await screen.findAllByText("92% of the codes_first row threshold")).toHaveLength(2);
    expect(api.vectorSearchReport).toHaveBeenCalledWith({ org: "acme", page_size: 50 }, expect.anything());
    expect(screen.getByText("Mirrored sources")).toBeInTheDocument();
    expect(screen.getByText(NO_RECOMMENDATION.mirror)).toBeInTheDocument();
    expect(screen.getByText("1.2 GiB, 40 min")).toBeInTheDocument();
    // Milliseconds are whole, with the thousands grouped.
    expect(screen.getByText("1,234 ms")).toBeInTheDocument();
    expect(screen.getByText("24,680 ms")).toBeInTheDocument();
    // An org admin sees no organization toggle.
    expect(screen.queryByRole("button", { name: "Every organization" })).toBeNull();
  });

  it("gives a platform admin every org's scopes on request", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "p@example.com", org: "acme", roles: ["PLATFORM_ADMIN"] },
    });
    vi.mocked(api.vectorSearchReport).mockResolvedValue(page());
    render(<HealthIndexMethods />);
    fireEvent.click(await screen.findByRole("button", { name: "Every organization" }));
    await screen.findByRole("columnheader", { name: "Organization" });
    expect(api.vectorSearchReport).toHaveBeenLastCalledWith({ org: null, page_size: 50 }, expect.anything());
  });

  it("loads the next page after the ones shown", async () => {
    vi.mocked(api.vectorSearchReport)
      .mockResolvedValueOnce(page({ next_cursor: "c1" }))
      .mockResolvedValueOnce(page({ entries: [{ ...ENTRY, namespace: "billing" }] }));
    render(<HealthIndexMethods />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("billing")).toBeInTheDocument();
    expect(screen.getByText("support")).toBeInTheDocument();
    expect(api.vectorSearchReport).toHaveBeenLastCalledWith(
      { org: "acme", page_size: 50, cursor: "c1" },
      expect.anything(),
    );
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("keeps the pages shown when the next one fails, and reads it again", async () => {
    vi.mocked(api.vectorSearchReport)
      .mockResolvedValueOnce(page({ next_cursor: "c1" }))
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "UNAVAILABLE", message: "the store did not answer" }))
      .mockResolvedValueOnce(page({ entries: [{ ...ENTRY, namespace: "billing" }] }));
    render(<HealthIndexMethods />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Couldn't load more index methods: /);
    expect(screen.getByText("support")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("billing")).toBeInTheDocument();
    expect(screen.getByText("support")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(vi.mocked(api.vectorSearchReport).mock.calls.map(([ask]) => ask.cursor)).toEqual([undefined, "c1", "c1"]);
  });

  it("drops a page of the selection it left", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "p@example.com", org: "acme", roles: ["PLATFORM_ADMIN"] },
    });
    let late: (p: VectorSearchReport) => void = () => {};
    vi.mocked(api.vectorSearchReport)
      .mockResolvedValueOnce(page({ next_cursor: "c1" }))
      .mockReturnValueOnce(new Promise((resolve) => (late = resolve)))
      .mockResolvedValueOnce(page({ entries: [{ ...ENTRY, org: "globex", namespace: "ledger" }] }));
    render(<HealthIndexMethods />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    const [, sent] = vi.mocked(api.vectorSearchReport).mock.calls[1];
    fireEvent.click(screen.getByRole("button", { name: "Every organization" }));
    expect(await screen.findByText("ledger")).toBeInTheDocument();
    expect(sent?.signal?.aborted).toBe(true);
    late(page({ entries: [{ ...ENTRY, namespace: "billing" }] }));
    await Promise.resolve();
    expect(screen.queryByText("billing")).toBeNull();
    expect(screen.queryByText("support")).toBeNull();
  });

  it("shows the server's refusal", async () => {
    const refusal = new ApiError({
      status: 403,
      code: "AUTH_INSUFFICIENT",
      message: "an org admin of org acme required",
    });
    vi.mocked(api.vectorSearchReport).mockRejectedValue(refusal);
    render(<HealthIndexMethods />);
    expect(await screen.findByText(/an org admin of org acme required/)).toBeInTheDocument();
  });
});

describe("reportState", () => {
  it("words each state above the table", () => {
    expect(reportState(page({ entries: [] }))).toEqual(["No scope is past 80% of its threshold."]);
    expect(reportState(page({ last_pass_at: null }))).toEqual([
      "Not evaluated yet: the threshold watch has not completed a pass.",
    ]);
    expect(reportState(page({ last_pass_at: null, degraded: ["knowledge: watch_unread"] }))).toEqual([
      "Partial: the threshold watch could not be read.",
    ]);
    expect(reportState(page({ degraded: ["knowledge: restricted_unread"] }))).toEqual([
      "Partial: the namespaces your organization restricts could not be read.",
    ]);
    expect(reportState(page({ degraded: ["knowledge: watch_stale"] }))[0]).toMatch(
      /^Partial: the threshold watch last completed a pass at /,
    );
    expect(reportState(page())).toEqual([]);
  });
});
