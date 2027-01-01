import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getNamespace, listMine, registerNamespace, type NamespaceInfo } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { CreateNamespaceDialog } from "./CreateNamespaceDialog";

// A create from any page drops the shared list_mine read: the picker and Namespaces in your
// org then read the new admin grant, instead of a cached list without the namespace. The
// dialog reads the name first and registers none the read answers a namespace for.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getNamespace: vi.fn(async () => null),
    registerNamespace: vi.fn(async () => ({})),
    listMine: vi.fn(async () => []),
  };
});

vi.mock("../components/Toast", () => ({ toast: vi.fn() }));

beforeEach(() => {
  invalidateShared();
  vi.clearAllMocks();
  useStore.setState({
    whoami: { authenticated: true, subject: "pat", org: "dev", roles: ["WRITER"], is_service_account: false },
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
  });
});
afterEach(() => cleanup());

const PROTECT = "Only people can change pinned and verified memories";
const PROTECT_LATER = "Turn on protection in Namespace settings once every server runs this release.";
const CREATED_UNPROTECTED = `Created fresh-ns. ${PROTECT_LATER}`;
const EXISTED = "fresh-ns already exists: its settings were changed";
const nameField = () => screen.getByRole("textbox", { name: /^Name/ });
// Types `fresh-ns` and presses Create.
async function submit() {
  await userEvent.type(nameField(), "fresh-ns");
  await userEvent.click(screen.getByRole("button", { name: "Create" }));
}
// Creates `fresh-ns` and answers the fields each register call carried.
async function create() {
  await submit();
  await waitFor(() => expect(useStore.getState().identity?.namespace).toBe("fresh-ns"));
  return vi.mocked(registerNamespace).mock.calls.map(([, fields]) => fields);
}
// The namespace stored under `fresh-ns`, as the read of the name answers it.
const stored = (over: Partial<NamespaceInfo> = {}): NamespaceInfo => ({
  namespace: "fresh-ns",
  owner_email: "pat",
  description: "kept",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  created_at: "",
  updated_at: "",
  ...over,
});
// What a read answers late: a rejected promise for a read that fails, made when the case
// answers, so that no rejection is left unhandled.
type Late = [string, () => NamespaceInfo | null | Promise<never>];
const LATE_NAMESPACE: Late = ["a namespace", () => stored()];
const LATE_NONE: Late = ["no namespace", () => null];
const LATE_FAILURE: Late = ["a failure", () => Promise.reject(new TypeError("Failed to fetch"))];
// Holds the read of the name until the case answers it. The dialog has acted on the answer
// once the returned promise resolves.
function heldRead() {
  let settle!: (answer: ReturnType<Late[1]>) => void;
  vi.mocked(getNamespace).mockReturnValueOnce(
    new Promise((resolve) => {
      settle = resolve;
    }),
  );
  return (answer: ReturnType<Late[1]>) =>
    act(async () => {
      settle(answer);
      await new Promise((done) => setTimeout(done));
    });
}

describe("CreateNamespaceDialog", () => {
  it("switches to the new namespace and drops the shared list_mine read", async () => {
    await sharedMine("dev");
    expect(listMine).toHaveBeenCalledTimes(1);
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    expect(await create()).toHaveLength(1);
    await sharedMine("dev");
    expect(listMine).toHaveBeenCalledTimes(2);
  });

  it("reads the name and registers one with no namespace stored under it", async () => {
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    expect(await create()).toHaveLength(1);
    expect(getNamespace).toHaveBeenCalledExactlyOnceWith({ org: "dev", namespace: "fresh-ns" });
    expect(toast).toHaveBeenCalledWith("Created fresh-ns", "ok");
  });

  it.each([
    ["exists", stored(), "fresh-ns already exists. Choose another name."],
    ["was deleted", stored({ active: false }), "fresh-ns is the name of a deleted namespace. Choose another name."],
  ])("writes nothing for a name whose namespace %s, and says so on the name field", async (_which, row, words) => {
    vi.mocked(getNamespace).mockResolvedValueOnce(row);
    const onOpenChange = vi.fn();
    render(<CreateNamespaceDialog open onOpenChange={onOpenChange} />);
    await submit();
    await waitFor(() => expect(nameField()).toHaveAccessibleDescription(words));
    expect(nameField()).toHaveAttribute("aria-invalid", "true");
    expect(nameField()).toHaveFocus();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();
    expect(registerNamespace).not.toHaveBeenCalled();
    // The dialog stays open on the namespace it was opened from, with no notice.
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    expect(useStore.getState().identity?.namespace).toBe("team");
    // The reason goes once the name changes.
    await userEvent.type(nameField(), "-2");
    expect(nameField()).not.toHaveAttribute("aria-invalid");
  });

  // Enter leaves the focus on the name field, so the reason is said by a live region.
  it("says why a name is not created when Enter is pressed in the name field", async () => {
    const words = "fresh-ns already exists. Choose another name.";
    vi.mocked(getNamespace).mockResolvedValueOnce(stored());
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    await userEvent.type(nameField(), "fresh-ns{Enter}");
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
    expect(nameField()).toHaveFocus();
    expect(nameField()).toHaveAttribute("aria-invalid", "true");
    expect(nameField()).toHaveAccessibleDescription(words);
    expect(registerNamespace).not.toHaveBeenCalled();
  });

  // Namespaces in your org keeps the dialog mounted while it is closed.
  it.each([LATE_NAMESPACE, LATE_NONE, LATE_FAILURE])(
    "drops %s the read answers after Cancel: nothing is sent, and it reopens empty",
    async (_what, late) => {
      const answer = heldRead();
      const onOpenChange = vi.fn();
      const { rerender } = render(<CreateNamespaceDialog open onOpenChange={onOpenChange} />);
      await submit();
      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect(onOpenChange).toHaveBeenCalledExactlyOnceWith(false);
      rerender(<CreateNamespaceDialog open={false} onOpenChange={onOpenChange} />);
      await answer(late());
      rerender(<CreateNamespaceDialog open onOpenChange={onOpenChange} />);
      expect(nameField()).toHaveValue("");
      expect(nameField()).not.toHaveAttribute("aria-invalid");
      expect(screen.queryByRole("alert")).toBeNull();
      expect(registerNamespace).not.toHaveBeenCalled();
      expect(onOpenChange).toHaveBeenCalledTimes(1);
      expect(toast).not.toHaveBeenCalled();
      expect(useStore.getState().identity?.namespace).toBe("team");
    },
  );

  it.each([LATE_NAMESPACE, LATE_NONE])(
    "drops %s the read answers for a name edited since, and creates the edited name",
    async (_what, late) => {
      const answer = heldRead();
      render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
      await submit();
      await userEvent.type(nameField(), "-2");
      expect(nameField()).toHaveValue("fresh-ns-2");
      await answer(late());
      expect(nameField()).not.toHaveAttribute("aria-invalid");
      expect(screen.queryByRole("alert")).toBeNull();
      expect(registerNamespace).not.toHaveBeenCalled();
      // The button is free for the name as it stands.
      await userEvent.click(screen.getByRole("button", { name: "Create" }));
      await waitFor(() => expect(useStore.getState().identity?.namespace).toBe("fresh-ns-2"));
      expect(getNamespace).toHaveBeenLastCalledWith({ org: "dev", namespace: "fresh-ns-2" });
      expect(vi.mocked(registerNamespace).mock.calls.map(([place]) => place.namespace)).toEqual(["fresh-ns-2"]);
    },
  );

  it("keeps a second create going when the first read answers during it", async () => {
    const first = heldRead();
    const second = heldRead();
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    await submit();
    await userEvent.type(nameField(), "-2");
    await userEvent.click(screen.getByRole("button", { name: "Create" }));
    await first(stored());
    // The first read's answer shows no reason and leaves the second create waiting.
    expect(nameField()).not.toHaveAttribute("aria-invalid");
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    expect(registerNamespace).not.toHaveBeenCalled();
    await second(null);
    await waitFor(() => expect(useStore.getState().identity?.namespace).toBe("fresh-ns-2"));
    expect(vi.mocked(registerNamespace).mock.calls.map(([place]) => place.namespace)).toEqual(["fresh-ns-2"]);
  });

  it("sends nothing when the read answers after the dialog left the page", async () => {
    const answer = heldRead();
    const { unmount } = render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    await submit();
    unmount();
    await answer(null);
    expect(registerNamespace).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    expect(useStore.getState().identity?.namespace).toBe("team");
  });

  // A 403 that does not say the caller holds no role there stops the create too.
  const unchecked = { category: "dependency", retryable: true };
  it.each([
    ["the server does not answer", new ApiError({ status: 503, code: "OVERLOADED", message: "busy" }), /busy/],
    ["the connection is lost", new TypeError("Failed to fetch"), /^Lost connection to Loom\.$/],
    [
      "the server could not check the caller's role",
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "grants unread", detail: unchecked }),
      /grants unread/,
    ],
    [
      "the org's policy refuses the read",
      new ApiError({ status: 403, code: "POLICY_FORBIDDEN", message: "denied by a rule" }),
      /denied by a rule/,
    ],
  ])("stops and writes nothing when the read of the name fails: %s", async (_why, failure, words) => {
    vi.mocked(getNamespace).mockRejectedValueOnce(failure);
    const onOpenChange = vi.fn();
    render(<CreateNamespaceDialog open onOpenChange={onOpenChange} />);
    await submit();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(words);
    // Nothing was sent to be saved, so the line does not say it may have been.
    expect(alert).not.toHaveTextContent(/may have been saved/);
    expect(registerNamespace).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(useStore.getState().identity?.namespace).toBe("team");
  });

  // The answer for a name the caller holds no role on, whether or not it is registered.
  const refused = () => new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "only an admin changes it" });

  it("creates a name the server refuses to read and no namespace holds", async () => {
    vi.mocked(getNamespace).mockRejectedValueOnce(refused());
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    expect(await create()).toHaveLength(1);
    expect(toast).toHaveBeenCalledWith("Created fresh-ns", "ok");
  });

  it("leaves a registered name the server refuses to read to the register call", async () => {
    vi.mocked(getNamespace).mockRejectedValueOnce(refused());
    // The register is refused as it is without the read.
    vi.mocked(registerNamespace).mockRejectedValueOnce(refused());
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    await submit();
    expect(await screen.findByRole("alert")).toHaveTextContent(/only an admin changes it/);
    expect(registerNamespace).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
    expect(useStore.getState().identity?.namespace).toBe("team");
  });

  it("ticked and sent for a person, absent without sign-in", async () => {
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    expect(screen.getByRole("checkbox", { name: PROTECT })).toBeChecked();
    expect(await create()).toEqual([expect.objectContaining({ memory_protection: "people" })]);
    expect(toast).toHaveBeenCalledWith("Created fresh-ns", "ok");
    cleanup();

    useStore.setState({ whoami: { authenticated: false, subject: "", org: "dev", roles: [] } });
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    expect(screen.queryByRole("checkbox", { name: PROTECT })).toBeNull();
  });

  it("sends no rule when a person unticks it", async () => {
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    await userEvent.click(screen.getByRole("checkbox", { name: PROTECT }));
    const [fields] = await create();
    expect(fields).not.toHaveProperty("memory_protection");
    expect(toast).toHaveBeenCalledWith("Created fresh-ns", "ok");
  });

  // The read answered no namespace and the register one: the name was registered in between.
  // A name the server refused to read and lets the caller update gets the same notice.
  it("says a name registered since the read had its settings changed, and a created one was created", async () => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: false,
      namespace: "fresh-ns",
      updated_at: "",
    });
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    expect(await create()).toHaveLength(1);
    expect(toast).toHaveBeenCalledWith(EXISTED, "info", { stays: true });
    cleanup();

    vi.mocked(toast).mockClear();
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: true,
      namespace: "fresh-ns",
      updated_at: "",
    });
    useStore.setState({ identity: { org: "dev", namespace: "team", agent: "loom-ui" } });
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    await create();
    expect(toast).toHaveBeenCalledWith("Created fresh-ns", "ok");
  });

  it("registers once with a server that ignores the rule, and says it is not on", async () => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      namespace: "fresh-ns",
      updated_at: "",
      ignored_args: ["memory_protection"],
    });
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    expect(await create()).toHaveLength(1);
    expect(toast).toHaveBeenCalledWith(CREATED_UNPROTECTED, "info", { stays: true });
  });

  it.each([true, false])("counts a create whose lists lag as made (ticked: %s)", async (ticked) => {
    vi.mocked(registerNamespace).mockRejectedValueOnce(new ApiError({ status: 503, code: "PUBLICATION_PENDING" }));
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    if (!ticked) await userEvent.click(screen.getByRole("checkbox", { name: PROTECT }));
    expect(await create()).toHaveLength(1);
    expect(toast).toHaveBeenCalledWith("Created fresh-ns", "ok");
  });

  it("creates it without the rule while a server that does not keep it runs, and says so", async () => {
    vi.mocked(registerNamespace).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } }),
    );
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    const [first, second] = await create();
    expect(first).toMatchObject({ memory_protection: "people" });
    expect(second).not.toHaveProperty("memory_protection");
    expect(toast).toHaveBeenCalledWith(CREATED_UNPROTECTED, "info", { stays: true });
  });

  it("says both when a name registered since the read is written without the rule", async () => {
    vi.mocked(registerNamespace)
      .mockRejectedValueOnce(
        new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } }),
      )
      .mockResolvedValueOnce({ registered: true, created: false, namespace: "fresh-ns", updated_at: "" });
    render(<CreateNamespaceDialog open onOpenChange={() => {}} />);
    expect(await create()).toHaveLength(2);
    expect(toast).toHaveBeenCalledWith(`${EXISTED}. ${PROTECT_LATER}`, "info", { stays: true });
  });
});
