import { describe, expect, it } from "vitest";
import { pendingKey } from "./pendingKey";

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
