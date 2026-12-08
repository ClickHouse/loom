import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "./state";
import { joinMembership, leaveMembership, pendingKey, withdrawRequest } from "./waitingRequests";

// A request that waits; a member's keeps the role they hold beside the role it asks.
const joinNamespace = vi.fn<typeof import("../api").joinNamespace>(async (_org, ns, opts) => ({
  joined: false,
  namespace: ns,
  role: "viewer",
  status: "pending",
  requested_role: opts?.role,
  joined_at: "",
}));

const cancelNamespaceRequest = vi.fn<typeof import("../api").cancelNamespaceRequest>(async (_org, ns) => ({
  cancelled: true,
  namespace: ns,
  cleared_role: null,
  cancelled_at: "2026-01-01 00:00:00",
}));
const leaveNamespace = vi.fn<typeof import("../api").leaveNamespace>(async (_org, ns) => ({
  left: true,
  namespace: ns,
}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  joinNamespace: (org: string, ns: string, opts?: { role?: "viewer" | "writer" | "admin" }) =>
    joinNamespace(org, ns, opts),
  cancelNamespaceRequest: (org: string, ns: string) => cancelNamespaceRequest(org, ns),
  leaveNamespace: (org: string, ns: string) => leaveNamespace(org, ns),
}));

// The key is persisted in users' browsers: these literals are the format as shipped.
describe("pendingKey", () => {
  it("keys on the org and the subject", () => {
    expect(pendingKey("alice", "acme")).toBe("loom_pending_v2_acme/alice");
    // One person signed in to two orgs keeps a list in each.
    expect(pendingKey("alice", "beta")).toBe("loom_pending_v2_beta/alice");
    expect(pendingKey("sa:ci/bot", "acme")).toBe("loom_pending_v2_acme/sa%3Aci%2Fbot");
  });
  it("keys on the org alone for an empty or missing subject", () => {
    expect(pendingKey("", "acme")).toBe("loom_pending_v2_acme/");
    expect(pendingKey(undefined, "dev")).toBe("loom_pending_v2_dev/");
  });
});

describe("the waiting list", () => {
  const saved = () => JSON.parse(localStorage.getItem(pendingKey("alice", "acme")) || "null");
  const request = (ns: string, role: "writer" | "admin") => joinMembership("acme", ns, { role });
  beforeEach(() => {
    localStorage.clear();
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "acme" } });
  });
  afterEach(() => useStore.setState({ whoami: null }));

  it("records a join that waits, one request per namespace, as the server does", async () => {
    await request("alpha", "writer");
    await request("beta", "writer");
    await request("alpha", "admin");
    expect(joinNamespace).toHaveBeenLastCalledWith("acme", "alpha", { role: "admin" });
    expect(saved()).toEqual(["beta::writer", "alpha::admin"]);
  });
  it("records nothing for a join that admits the caller or fails", async () => {
    joinNamespace.mockResolvedValueOnce({
      joined: true,
      namespace: "alpha",
      role: "writer",
      status: "active",
      joined_at: "",
    });
    await request("alpha", "writer");
    joinNamespace.mockRejectedValueOnce(new Error("unavailable"));
    await expect(request("beta", "writer")).rejects.toThrow("unavailable");
    expect(saved()).toBeNull();
  });
  it("drops a request the server withdrew, and keeps one it did not", async () => {
    await request("alpha", "writer");
    await request("beta", "writer");
    await request("gamma", "writer");
    await withdrawRequest("acme", "alpha");
    expect(cancelNamespaceRequest).toHaveBeenCalledWith("acme", "alpha");
    expect(saved()).toEqual(["beta::writer", "gamma::writer"]);
    // None withdrawn: an approval made meanwhile is still announced on the next visit.
    cancelNamespaceRequest.mockResolvedValueOnce({
      cancelled: false,
      namespace: "beta",
      cleared_role: null,
      cancelled_at: null,
    });
    await withdrawRequest("acme", "beta");
    cancelNamespaceRequest.mockRejectedValueOnce(new Error("unavailable"));
    await expect(withdrawRequest("acme", "gamma")).rejects.toThrow("unavailable");
    expect(saved()).toEqual(["beta::writer", "gamma::writer"]);
  });
  it("drops the request a leave ends, and keeps one with no grant to leave", async () => {
    await request("alpha", "admin"); // a member's request for a higher role
    await request("beta", "writer");
    await leaveMembership("acme", "alpha");
    expect(leaveNamespace).toHaveBeenCalledWith("acme", "alpha");
    expect(saved()).toEqual(["beta::writer"]);
    leaveNamespace.mockResolvedValueOnce({ left: false, namespace: "beta" });
    await leaveMembership("acme", "beta");
    expect(saved()).toEqual(["beta::writer"]);
  });
});
