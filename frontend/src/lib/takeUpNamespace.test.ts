import { afterEach, describe, expect, it, vi } from "vitest";
import type { MineRows, MyNamespaceEntry } from "../api";
import { useStore } from "./state";
import { takeUpNamespace } from "./takeUpNamespace";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  markNamespaceSeen: vi.fn(async () => undefined),
}));

describe("takeUpNamespace", () => {
  afterEach(() => {
    useStore.setState({ myNamespaces: null });
  });

  it("marks the stored row taken up and keeps whether list_mine read the token's roles", async () => {
    const row: MyNamespaceEntry = {
      namespace: "team",
      role: "admin",
      status: "active",
      visibility: "private",
      description: "",
      joined_at: null,
      is_new: true,
      in_sessions: false,
    };
    useStore.getState().setMyNamespaces(Object.assign([row], { token_roles_read: false }));
    await takeUpNamespace("acme", "team");
    const stored = useStore.getState().myNamespaces as MineRows;
    expect(stored[0]).toMatchObject({ in_sessions: true, is_new: false });
    expect(stored.token_roles_read).toBe(false);
  });
});
