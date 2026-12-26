import { afterEach, describe, expect, it, vi } from "vitest";
import { listMine } from "./api";

// list_mine's flags ride beside its rows, so the role checks can tell an unread role from none.
describe("listMine", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("carries whether the token's roles were read", async () => {
    const rows = [{ namespace: "col-q3", role: "admin", token_role: null }];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ rows, token_roles_read: false }), { status: 200 })),
    );
    const mine = await listMine("o");
    expect(mine.map((r) => r.namespace)).toEqual(["col-q3"]);
    expect(mine.token_roles_read).toBe(false);
  });
});
