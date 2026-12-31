import { cleanup, render, screen } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../../lib/state";

const reads = vi.hoisted(() => ({ sharedHealth: vi.fn() }));
vi.mock("../../lib/sharedReads", async (orig) => ({
  ...(await orig<typeof import("../../lib/sharedReads")>()),
  ...reads,
}));

import { CapacityClassIncident, capacityIncident, incidentWords } from "./CapacityClassIncident";

const NEXT_RUN =
  "the 100m class run on the reference shape (docs/benchmarks/running.md), then set capacity_class to 100m";

beforeEach(() => {
  useStore.setState({
    whoami: { authenticated: true, subject: "p@example.com", org: "acme", roles: ["PLATFORM_ADMIN"] },
  } as never);
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ whoami: null } as never);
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
