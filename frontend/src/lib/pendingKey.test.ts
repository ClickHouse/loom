import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { pendingKey, rememberPending, withdrawRequest } from "./pendingKey";
import { useStore } from "./state";

const cancelNamespaceRequest = vi.fn(async () => ({}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  cancelNamespaceRequest: (...args: unknown[]) => cancelNamespaceRequest(...(args as [])),
}));

const SOURCES = import.meta.glob<string>(["../**/*.{ts,tsx}", "!../**/*.test.{ts,tsx}"], {
  query: "?raw",
  import: "default",
  eager: true,
});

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
  beforeEach(() => {
    localStorage.clear();
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "acme" } });
  });
  afterEach(() => useStore.setState({ whoami: null }));

  it("keeps one request per namespace, as the server does", () => {
    rememberPending("acme", "alpha", "writer");
    rememberPending("acme", "beta", "writer");
    rememberPending("acme", "alpha", "admin");
    expect(saved()).toEqual(["beta::writer", "alpha::admin"]);
  });
  it("drops a withdrawn request, and keeps one the server did not withdraw", async () => {
    rememberPending("acme", "alpha", "writer");
    rememberPending("acme", "beta", "writer");
    await withdrawRequest("acme", "alpha");
    expect(cancelNamespaceRequest).toHaveBeenCalledWith("acme", "alpha");
    expect(saved()).toEqual(["beta::writer"]);
    cancelNamespaceRequest.mockRejectedValueOnce(new Error("unavailable"));
    await expect(withdrawRequest("acme", "beta")).rejects.toThrow("unavailable");
    expect(saved()).toEqual(["beta::writer"]);
  });
  it("is the one way a withdraw is made", () => {
    // The boot writes every request still waiting, of any kind: a withdraw that skips the
    // list leaves its entry, and a grant made later reads as the withdrawn request's approval.
    const callers = Object.entries(SOURCES)
      .filter(([path]) => path !== "./pendingKey.ts" && !path.endsWith("api/namespaces.ts"))
      .filter(([, text]) => /\bcancelNamespaceRequest\(/.test(text))
      .map(([path]) => path);
    expect(callers).toEqual([]);
  });
});
