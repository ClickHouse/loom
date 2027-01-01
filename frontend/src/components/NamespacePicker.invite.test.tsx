import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listMine, type MyNamespaceEntry, type WhoAmI } from "../api";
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
const rows = [
  row("alerts", "admin"),
  row("team", "viewer"),
  row("repo-main", "admin", "code"),
  row("repo-docs", "viewer", "code"),
];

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

function showPicker(namespace: string, stored: MyNamespaceEntry[] | null = rows, who: WhoAmI = whoami) {
  useStore.setState({
    authed: true,
    whoami: who,
    myNamespaces: stored,
    identity: { org: "dev", namespace, agent: "loom-ui" },
  });
  render(<NamespacePicker />);
}

describe("NamespacePicker invite", () => {
  beforeEach(() => {
    invalidateShared();
    vi.mocked(listMine).mockClear();
  });
  afterEach(() => cleanup());

  it("shares the picker's fresh membership check after the first one failed", async () => {
    const user = userEvent.setup();
    vi.mocked(listMine).mockResolvedValueOnce(rows);
    showPicker("team", null);
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    await act(() => vi.dynamicImportSettled());
    await waitFor(() => expect(useStore.getState().myNamespaces).toEqual(rows));
    expect(listMine).toHaveBeenCalledTimes(1);
  });

  it("shares the picker's answer only while the membership list is still missing", async () => {
    const user = userEvent.setup();
    let release!: (r: MyNamespaceEntry[]) => void;
    const pending = new Promise<MyNamespaceEntry[]>((resolve) => {
      release = resolve;
    });
    vi.mocked(listMine).mockReturnValueOnce(pending);
    showPicker("team", null);
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    await act(() => vi.dynamicImportSettled());
    await waitFor(() => expect(listMine).toHaveBeenCalledTimes(1));
    const fresh = [row("team", "viewer")];
    act(() => useStore.getState().setMyNamespaces(fresh));
    await act(async () => {
      release([row("team", "admin")]);
      await pending;
    });
    expect(useStore.getState().myNamespaces).toEqual(fresh);
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    expect(invite).toHaveAttribute("aria-disabled", "true");
    expect(invite).toHaveAccessibleDescription("Needs admin on team. An admin of it can grant that.");

    await user.keyboard("{Escape}");
    vi.mocked(listMine).mockResolvedValueOnce(fresh);
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    await act(() => vi.dynamicImportSettled());
    expect(await screen.findByRole("button", { name: "Invite people to this namespace" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(listMine).toHaveBeenCalledTimes(2);
  });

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

  it("names a repository's maintainer as who can grant it", async () => {
    const user = userEvent.setup();
    showPicker("repo-docs");
    await user.click(screen.getByRole("button", { name: /Namespace: repo-docs/ }));
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    expect(invite).toHaveAccessibleDescription("Needs maintainer on repo-docs. A maintainer of it can grant that.");
  });

  it("leaves a token scoped per namespace to the server, as the members dialog does", async () => {
    const user = userEvent.setup();
    // No flat role, and list_mine answers only the claim for team.
    const claimOnly = [row("team", "jwt")];
    vi.mocked(listMine).mockResolvedValueOnce(claimOnly);
    showPicker("team", claimOnly, { ...whoami, roles: [] });
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    expect(invite).toHaveAccessibleDescription(
      "The server decides this token's access to team; it does not show here.",
    );
  });

  it.each([{ delegated: true }, { ns_roles: { team: "viewer" } }])(
    "requires a confirmed admin role to invite with %j",
    async (claim) => {
      const user = userEvent.setup();
      const unread = Object.assign([{ ...row("team", "admin"), token_role: null }], { token_roles_read: false });
      vi.mocked(listMine).mockResolvedValueOnce(unread);
      showPicker("team", null, { ...whoami, roles: [], ...claim });
      await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
      const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
      expect(invite).toHaveAttribute("aria-disabled", "true");
      expect(invite).toHaveAccessibleDescription(/The server decides/);
      await user.click(invite);
      expect(screen.queryByRole("dialog", { name: /Members of/ })).toBeNull();
    },
  );

  it("updates Invite when another panel refreshes the role", async () => {
    const user = userEvent.setup();
    showPicker("alerts", null);
    await user.click(screen.getByRole("button", { name: /Namespace: alerts/ }));
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    expect(invite).not.toHaveAttribute("aria-disabled", "true");
    act(() => useStore.getState().setMyNamespaces([row("alerts", "viewer")]));
    expect(invite).toHaveAttribute("aria-disabled", "true");
    await user.click(invite);
    expect(screen.queryByRole("dialog", { name: /Members of/ })).toBeNull();
  });

  it("keeps Invite unavailable when a scoped token's membership read fails", async () => {
    const user = userEvent.setup();
    vi.mocked(listMine).mockRejectedValueOnce(new Error("down"));
    showPicker("team", null, { ...whoami, roles: [], ns_roles: { team: "viewer" } });
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    expect(invite).toHaveAttribute("aria-disabled", "true");
    expect(invite).toHaveAccessibleDescription("Couldn't check your access to team.");
  });

  // Fails if Invite's line reads list_mine's raw `token_role`: a role the gate answered as
  // none would read as one the server decides.
  it("tells a token the gate answered with no role there that it holds none", async () => {
    const user = userEvent.setup();
    const answered = () => Object.assign([{ ...row("team", "admin"), token_role: null }], { token_roles_read: true });
    vi.mocked(listMine).mockResolvedValueOnce(answered());
    showPicker("team", answered(), { ...whoami, roles: [], ns_roles: { team: "viewer" } });
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    await waitFor(() =>
      expect(invite).toHaveAccessibleDescription(
        "Needs admin on team. This token holds no role there: its own role, and any grant it acts within there, limit it.",
      ),
    );
    expect(invite).toHaveAttribute("aria-disabled", "true");
  });

  it("says the role is still loading on a namespace the stored rows predate", async () => {
    // Just created: the boot rows have no entry for it, and the panel's own read is out.
    vi.mocked(listMine).mockReturnValueOnce(new Promise(() => {}));
    const user = userEvent.setup();
    showPicker("fresh-ns");
    await user.click(screen.getByRole("button", { name: /Namespace: fresh-ns/ }));
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    expect(invite).toHaveAccessibleDescription("Your role on this namespace is still loading.");
  });

  it("says a failed read could not check the access to a namespace the stored rows lack", async () => {
    vi.mocked(listMine).mockRejectedValueOnce(new Error("down"));
    const user = userEvent.setup();
    showPicker("team", [row("alerts", "admin")]);
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    await waitFor(() => expect(invite).toHaveAccessibleDescription("Couldn't check your access to team."));
  });

  it("after a failed read, judges the namespace in use by the stored rows", async () => {
    vi.mocked(listMine).mockRejectedValueOnce(new Error("down"));
    const user = userEvent.setup();
    showPicker("team");
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    const invite = await screen.findByRole("button", { name: "Invite people to this namespace" });
    await waitFor(() => expect(listMine).toHaveBeenCalledTimes(1));
    await act(() => vi.mocked(listMine).mock.results[0].value.catch(() => {}));
    expect(invite).toHaveAccessibleDescription("Needs admin on team. An admin of it can grant that.");
  });

  it("after a failed read, opens the members dialog for an admin by grant in the stored rows", async () => {
    // The WRITER claim alone makes no admin: the stored grant does.
    vi.mocked(listMine).mockRejectedValueOnce(new Error("down"));
    const user = userEvent.setup();
    showPicker("alerts");
    await user.click(screen.getByRole("button", { name: /Namespace: alerts/ }));
    await waitFor(() => expect(listMine).toHaveBeenCalledTimes(1));
    await act(() => vi.mocked(listMine).mock.results[0].value.catch(() => {}));
    await user.click(screen.getByRole("button", { name: "Invite people to this namespace" }));
    expect(await screen.findByRole("dialog", { name: /Members of alerts/ })).toBeInTheDocument();
  });

  it("after a failed read, lists the stored rows Invite judges by", async () => {
    // `ops` is in no claim: only the stored rows know it.
    vi.mocked(listMine).mockRejectedValueOnce(new Error("down"));
    const user = userEvent.setup();
    showPicker("team", [...rows, row("ops", "viewer")]);
    await user.click(screen.getByRole("button", { name: /Namespace: team/ }));
    await waitFor(() => expect(listMine).toHaveBeenCalledTimes(1));
    await act(() => vi.mocked(listMine).mock.results[0].value.catch(() => {}));
    expect(screen.getByRole("button", { name: /\bops\b/ })).toBeInTheDocument();
  });

  it("opens a repository's readers for an admin claim when the panel's read fails", async () => {
    vi.mocked(listMine).mockRejectedValueOnce(new Error("down"));
    const user = userEvent.setup();
    showPicker("repo-main", rows, { ...whoami, roles: ["ADMIN"] });
    await user.click(screen.getByRole("button", { name: /Namespace: repo-main/ }));
    await waitFor(() => expect(listMine).toHaveBeenCalledTimes(1));
    await act(() => vi.mocked(listMine).mock.results[0].value.catch(() => {}));
    await user.click(await screen.findByRole("button", { name: "Invite people to this namespace" }));
    expect(await screen.findByRole("dialog", { name: /Readers of repo-main/ })).toBeInTheDocument();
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
