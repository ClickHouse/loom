import { afterEach, describe, expect, it } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { cleanup, render, screen } from "../test/rtl";
import { RoleChip } from "./RoleChip";

// A writer claim that names the namespace: its role there is its row's.
const whoami: WhoAmI = {
  authenticated: true,
  subject: "u@example.com",
  org: "dev",
  roles: ["WRITER"],
  namespaces: ["team"],
};
// list_mine's one row for the namespace, in a list that read the token's roles.
const mine = (role: MyNamespaceEntry["role"]) =>
  Object.assign(
    [
      {
        namespace: "team",
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
    { token_roles_read: true },
  ) as MyNamespaceEntry[];

afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null });
});

describe("RoleChip", () => {
  it("names the role the caller holds on the namespace", () => {
    useStore.setState({ whoami, myNamespaces: mine("viewer") });
    render(<RoleChip namespace="team" />);
    expect(screen.getByText("Your role here: viewer")).toBeInTheDocument();
  });

  // The server answered no role on the claim-only row: there is no role to name.
  it("shows nothing where the server answered that the token holds no role", () => {
    useStore.setState({ whoami, myNamespaces: mine("jwt") });
    render(<RoleChip namespace="team" />);
    expect(screen.queryByText(/^Your role here/)).toBeNull();
  });
});
