import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { forgetPending, pendingKey, rememberPending } from "./pendingKey";
import { useStore } from "./state";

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
  it("drops a withdrawn request", () => {
    rememberPending("acme", "alpha", "writer");
    rememberPending("acme", "beta", "writer");
    forgetPending("acme", "alpha");
    expect(saved()).toEqual(["beta::writer"]);
  });
});
