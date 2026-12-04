import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { NamespacePicker } from "./NamespacePicker";

// The picker offers to invite people to the namespace in use, to its admins only, and the
// invite opens the members dialog on its add field.

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const rows = [row("alerts", "admin"), row("team", "viewer")];

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    isAuthDisabled: () => false,
    listMine: vi.fn(async () => rows),
    listGrants: vi.fn(async () => ({
      rows: [
        { subject: "pat", role: "admin", status: "active", granted_at: "2026-01-01 00:00:00", granted_by: "pat" },
      ],
      next_cursor: null,
    })),
  };
});

const whoami: WhoAmI = {
  authenticated: true,
  subject: "pat",
  org: "dev",
  roles: ["WRITER"],
  namespaces: ["alerts", "team"],
};

function showPicker(namespace: string) {
  useStore.setState({
    authed: true,
    whoami,
    myNamespaces: rows,
    identity: { org: "dev", namespace, agent: "loom-ui" },
  });
  render(<NamespacePicker />);
}

describe("NamespacePicker invite", () => {
  beforeEach(() => invalidateShared());
  afterEach(() => cleanup());

  it("opens the members dialog on the add field for a namespace you administer", async () => {
    const user = userEvent.setup();
    showPicker("alerts");
    await user.click(screen.getByRole("button", { name: /Namespace: alerts/ }));
    await user.click(await screen.findByRole("button", { name: "Invite people to this namespace" }));
    expect(await screen.findByRole("dialog", { name: /Members of alerts/ })).toBeInTheDocument();
    expect(await screen.findByRole("textbox", { name: /member to add/ })).toHaveFocus();
  });

  it("is not offered on a namespace you only read", async () => {
    const user = userEvent.setup();
    showPicker("team");
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    await screen.findByRole("button", { name: "Create namespace" });
    expect(screen.queryByRole("button", { name: "Invite people to this namespace" })).toBeNull();
  });
});
