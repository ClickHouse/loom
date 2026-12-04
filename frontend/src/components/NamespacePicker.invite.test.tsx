import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { NamespacePicker } from "./NamespacePicker";

// The picker offers to invite people to the namespace in use, unavailable with the reason to
// any role but admin, and the invite opens the members dialog on its add field.

const row = (
  namespace: string,
  role: MyNamespaceEntry["role"],
  kind: MyNamespaceEntry["kind"] = "memory",
): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind,
});
const rows = [row("alerts", "admin"), row("team", "viewer"), row("repo-main", "admin", "code")];

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    isAuthDisabled: () => false,
    listMine: vi.fn(async () => rows),
    listGrants: vi.fn(async () => ({
      rows: [{ subject: "pat", role: "admin", status: "active", granted_at: "2026-01-01 00:00:00", granted_by: "pat" }],
      next_cursor: null,
    })),
  };
});

const whoami: WhoAmI = {
  authenticated: true,
  subject: "pat",
  org: "dev",
  roles: ["WRITER"],
  namespaces: ["alerts", "team", "repo-main"],
};

function showPicker(namespace: string, stored: MyNamespaceEntry[] | null = rows) {
  useStore.setState({
    authed: true,
    whoami,
    myNamespaces: stored,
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
    const field = await screen.findByRole("textbox", { name: /member to add/ });
    expect(field).toHaveFocus();
    expect(field).toHaveAccessibleDescription(/A login handle is the name a person signs in with/);
  });

  it("gives the focus back to the picker as the dialog closes", async () => {
    const user = userEvent.setup();
    showPicker("alerts");
    await user.click(screen.getByRole("button", { name: /Namespace: alerts/ }));
    await user.click(await screen.findByRole("button", { name: "Invite people to this namespace" }));
    await screen.findByRole("textbox", { name: /member to add/ });
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: /Members of alerts/ })).toBeNull();
    expect(screen.getByRole("button", { name: /Namespace: alerts/ })).toHaveFocus();
  });

  it("opens a repository's readers from the panel's own read when the stored list has none", async () => {
    const user = userEvent.setup();
    showPicker("repo-main", null);
    await user.click(screen.getByRole("button", { name: /Namespace: repo-main/ }));
    await user.click(await screen.findByRole("button", { name: "Invite people to this namespace" }));
    expect(await screen.findByRole("dialog", { name: /Readers of repo-main/ })).toBeInTheDocument();
  });

  it("is unavailable, with the reason, on a namespace you only read", async () => {
    const user = userEvent.setup();
    showPicker("team");
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    expect(invite).toHaveAttribute("aria-disabled", "true");
    expect(invite).toHaveAccessibleDescription("Needs admin on team. An admin of it can grant that.");
    await user.click(invite);
    expect(screen.queryByRole("dialog", { name: /Members of team/ })).toBeNull();
  });

  it("gives the focus back to the picker as the create dialog closes", async () => {
    const user = userEvent.setup();
    showPicker("alerts");
    await user.click(screen.getByRole("button", { name: /Namespace: alerts/ }));
    await user.click(await screen.findByRole("button", { name: "Create namespace" }));
    await screen.findByRole("dialog", { name: /Create namespace/ });
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: /Create namespace/ })).toBeNull();
    expect(screen.getByRole("button", { name: /Namespace: alerts/ })).toHaveFocus();
  });
});
