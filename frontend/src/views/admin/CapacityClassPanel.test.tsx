import { act, cleanup, render, screen, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CapacityClassData, CapacitySlo, OpsHealthResponse } from "../../api";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";

const api = vi.hoisted(() => ({ getOpsHealth: vi.fn() }));
vi.mock("../../api", async (orig) => ({ ...(await orig<typeof import("../../api")>()), ...api }));

import { parseCapacityClass } from "../../api";
import { CapacityClassPanel, pivoted, targetText } from "./CapacityClassPanel";

const NEXT_RUN =
  "the 100m class run on the reference shape (docs/benchmarks/running.md), then set capacity_class to 100m";

const slo = (cls: string, key: string, mark: CapacitySlo["mark"], over: Partial<CapacitySlo> = {}): CapacitySlo => ({
  class: cls,
  key,
  label: key === "recall_at_10" ? "Recall at 10" : "Knowledge leg p95",
  target: key === "recall_at_10" ? 0.95 : 1500,
  unit: key === "recall_at_10" ? "ratio" : "ms",
  at_most: key !== "recall_at_10",
  mark,
  ...over,
});

const data = (over: Partial<CapacityClassData>, tenMark: CapacitySlo["mark"] = "admitted"): CapacityClassData => ({
  class: "10m",
  state: "near_bound",
  share: 0.85,
  bound_used: "vectors",
  bound: 10_000_000,
  next_class: "100m",
  next_run: NEXT_RUN,
  slos: [
    slo("10m", "knowledge_p95_ms", tenMark),
    slo("10m", "recall_at_10", tenMark),
    slo("100m", "knowledge_p95_ms", "not_admitted"),
    slo("100m", "recall_at_10", "not_admitted"),
  ],
  withheld: false,
  ...over,
});

const answer = (d: unknown, status: "ok" | "warn" = "warn"): OpsHealthResponse => ({
  checks: [{ name: "capacity_class", status, detail: "10m admitted", data: d as Record<string, unknown>, repair: "" }],
  overall: status,
});

beforeEach(() => {
  useStore.setState({
    identity: { org: "acme", namespace: "team-a", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "p@example.com", org: "acme", roles: ["PLATFORM_ADMIN"] },
  } as never);
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ identity: null, whoami: null } as never);
});

describe("parseCapacityClass", () => {
  it("reads a whole block and refuses a malformed field", () => {
    expect(parseCapacityClass(data({}))).toEqual(data({}));
    expect(parseCapacityClass(data({ class: null, share: null, bound_used: null, bound: null }))?.class).toBeNull();
    expect(parseCapacityClass({ ...data({}), state: "huge" })).toBeNull();
    expect(parseCapacityClass({ ...data({}), share: "85%" })).toBeNull();
    expect(parseCapacityClass({ ...data({}), slos: [{ ...slo("10m", "x", "admitted"), mark: "yes" }] })).toBeNull();
    expect(parseCapacityClass({ ...data({}), next_run: undefined })).toBeNull();
    expect(parseCapacityClass(null)).toBeNull();
  });
  it("reads a block whose figures are withheld", () => {
    const { withheld: _, ...sent } = data({ share: null });
    expect(parseCapacityClass({ ...sent, figures: "withheld" })).toEqual(data({ share: null, withheld: true }));
  });
});

describe("the SLO table's helpers", () => {
  it("words a ceiling and a floor", () => {
    expect(targetText({ target: 1500, unit: "ms", at_most: true })).toBe("≤ 1,500 ms");
    expect(targetText({ target: 0.95, unit: "ratio", at_most: false })).toBe("≥ 0.95");
  });
  it("pivots one row per key with a mark per class", () => {
    const { classes, rows } = pivoted(data({}).slos);
    expect(classes).toEqual(["10m", "100m"]);
    expect([...rows.keys()]).toEqual(["knowledge_p95_ms", "recall_at_10"]);
    expect(rows.get("recall_at_10")?.get("100m")?.mark).toBe("not_admitted");
  });
});

describe("CapacityClassPanel", () => {
  const marks = (label: string) =>
    within(screen.getByRole("row", { name: new RegExp(label) }))
      .getAllByRole("cell")
      .slice(2)
      .map((c) => within(c).getByText(/admitted$/).textContent);

  it("shows 10m near its bound: every 10m mark admitted, every 100m one not, and the next run", async () => {
    api.getOpsHealth.mockResolvedValue(answer(data({})));
    const { container } = render(<CapacityClassPanel />);
    expect(await screen.findByText("near bound")).toBeInTheDocument();
    expect(screen.getAllByText("10m").some((e) => !e.closest("table"))).toBe(true);
    expect(screen.getByText("85% of its vectors bound")).toBeInTheDocument();
    expect(marks("Knowledge leg p95")).toEqual(["admitted", "not admitted"]);
    expect(marks("Recall at 10")).toEqual(["admitted", "not admitted"]);
    expect(screen.getByText(`The next class needs ${NEXT_RUN}.`)).toBeInTheDocument();
    expect(api.getOpsHealth).toHaveBeenCalledTimes(1);
    // The block is deployment-wide: no namespace is counted for it.
    expect(api.getOpsHealth.mock.calls[0][1]).not.toHaveProperty("namespace");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("above its class, every mark reads not admitted", async () => {
    api.getOpsHealth.mockResolvedValue(answer(data({ state: "above_class", share: 1.01 }, "not_admitted")));
    render(<CapacityClassPanel />);
    expect(await screen.findByText("above class")).toBeInTheDocument();
    expect(marks("Knowledge leg p95")).toEqual(["not admitted", "not admitted"]);
    expect(marks("Recall at 10")).toEqual(["not admitted", "not admitted"]);
  });

  it("says the share is withheld from a caller that does not read every org's figures", async () => {
    const { withheld: _, ...sent } = data({ state: "within", share: null, bound_used: null, bound: null });
    api.getOpsHealth.mockResolvedValue(answer({ ...sent, figures: "withheld" }, "ok"));
    render(<CapacityClassPanel />);
    expect(await screen.findByText("within")).toBeInTheDocument();
    expect(screen.getByText("its share of the bounds is withheld: it counts every org's rows")).toBeInTheDocument();
    expect(screen.queryByText(/published SLOs read not admitted/)).toBeNull();
    expect(marks("Recall at 10")).toEqual(["admitted", "not admitted"]);
  });

  it("within its bound says no next run", async () => {
    api.getOpsHealth.mockResolvedValue(answer(data({ state: "within", share: 0.5 }), "ok"));
    render(<CapacityClassPanel />);
    expect(await screen.findByText("within")).toBeInTheDocument();
    expect(screen.queryByText(/The next class needs/)).toBeNull();
  });

  it("renders the error state for a malformed data block", async () => {
    api.getOpsHealth.mockResolvedValue(answer({ ...data({}), state: 7 }));
    render(<CapacityClassPanel />);
    expect(await screen.findByRole("button", { name: /retry/i })).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("says when the server does not run the check", async () => {
    api.getOpsHealth.mockResolvedValue({ checks: [], overall: "ok" });
    render(<CapacityClassPanel />);
    expect(await screen.findByText("Not reported by this server.")).toBeInTheDocument();
  });

  it("renders nothing on a 403", async () => {
    api.getOpsHealth.mockRejectedValue(new ApiError({ status: 403, message: "forbidden" }));
    const { container } = render(<CapacityClassPanel />);
    await vi.waitFor(() => expect(container).toBeEmptyDOMElement());
  });

  it("reads once per org from a clean state: a namespace switch reads nothing, and a refusal does not carry over", async () => {
    api.getOpsHealth.mockRejectedValueOnce(new ApiError({ status: 403, message: "forbidden" }));
    const { container } = render(<CapacityClassPanel />);
    await vi.waitFor(() => expect(container).toBeEmptyDOMElement());

    api.getOpsHealth.mockResolvedValueOnce(answer(data({})));
    act(() => useStore.setState({ identity: { org: "globex", namespace: "team-a", agent: "loom-ui" } } as never));
    expect(await screen.findByText("near bound")).toBeInTheDocument();

    // The same deployment-wide block in another namespace of the org: kept, not read again.
    act(() => useStore.setState({ identity: { org: "globex", namespace: "team-b", agent: "loom-ui" } } as never));
    expect(screen.getByText("near bound")).toBeInTheDocument();

    api.getOpsHealth.mockReturnValueOnce(new Promise(() => {}));
    act(() => useStore.setState({ identity: { org: "initech", namespace: "team-a", agent: "loom-ui" } } as never));
    expect(await screen.findByText("Reading the capacity class…")).toBeInTheDocument();
    expect(screen.queryByText("near bound")).toBeNull();
    expect(api.getOpsHealth.mock.calls.map((c) => c[0].org)).toEqual(["acme", "globex", "initech"]);
  });
});
