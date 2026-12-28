import { cleanup, render, screen, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CapacityClassData, CapacitySlo, OpsHealthResponse } from "../../api";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";

const api = vi.hoisted(() => ({ getOpsHealth: vi.fn() }));
vi.mock("../../api", async (orig) => ({ ...(await orig<typeof import("../../api")>()), ...api }));
const reads = vi.hoisted(() => ({ sharedHealth: vi.fn() }));
vi.mock("../../lib/sharedReads", async (orig) => ({
  ...(await orig<typeof import("../../lib/sharedReads")>()),
  ...reads,
}));

import { parseCapacityClass } from "../../api";
import {
  CapacityClassIncident,
  CapacityClassPanel,
  capacityIncident,
  incidentWords,
  pivoted,
  targetText,
} from "./CapacityClassPanel";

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
    expect(api.getOpsHealth.mock.calls[0][1]).toMatchObject({ namespace: "team-a" });
    expect(await axeViolations(container)).toEqual([]);
  });

  it("above its class, every mark reads not admitted", async () => {
    api.getOpsHealth.mockResolvedValue(answer(data({ state: "above_class", share: 1.01 }, "not_admitted")));
    render(<CapacityClassPanel />);
    expect(await screen.findByText("above class")).toBeInTheDocument();
    expect(marks("Knowledge leg p95")).toEqual(["not admitted", "not admitted"]);
    expect(marks("Recall at 10")).toEqual(["not admitted", "not admitted"]);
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
});

describe("CapacityClassIncident", () => {
  const health = (reason: string | null) => ({
    readiness: {
      ready: true,
      checks: { capacity_class: reason === null ? { ok: true } : { ok: false, reason, required: false } },
    },
  });
  const NEAR = `capacity class 10m: past 80% of its vectors bound; the next class needs ${NEXT_RUN}`;
  const ABOVE = `capacity class 10m: past its vectors bound; published SLOs read not_admitted; the next class needs ${NEXT_RUN}`;

  it("reads past 80% near the bound, and past its bound above the class", async () => {
    reads.sharedHealth.mockResolvedValue(health(NEAR));
    render(<CapacityClassIncident />);
    expect(await screen.findByText(/^Capacity class 10m: past 80% of its vectors bound/)).toBeInTheDocument();
    cleanup();
    reads.sharedHealth.mockResolvedValue(health(ABOVE));
    render(<CapacityClassIncident />);
    expect(
      await screen.findByText(/^Capacity class 10m: past its vectors bound; published SLOs read not admitted;/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/not_admitted/)).not.toBeInTheDocument();
  });

  it("draws nothing while the check passes, and nothing for a viewer", async () => {
    reads.sharedHealth.mockResolvedValue(health(null));
    const { container } = render(<CapacityClassIncident />);
    await vi.waitFor(() => expect(reads.sharedHealth).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: { authenticated: true, subject: "v@example.com", org: "acme", roles: ["VIEWER"] } });
    reads.sharedHealth.mockResolvedValue(health(NEAR));
    const viewer = render(<CapacityClassIncident />);
    expect(viewer.container).toBeEmptyDOMElement();
    expect(reads.sharedHealth).not.toHaveBeenCalled();
  });

  it("reads the reason of the failing check only", () => {
    expect(capacityIncident(health(NEAR))).toBe(NEAR);
    expect(capacityIncident(health(null))).toBe("");
    expect(capacityIncident({})).toBe("");
    expect(capacityIncident(null)).toBe("");
  });

  it("names the check before a reason the readiness runner wrote", () => {
    expect(incidentWords("no answer within 2 s")).toBe("Capacity class: no answer within 2 s");
    expect(incidentWords("capacity class not read")).toBe("Capacity class not read");
  });
});
