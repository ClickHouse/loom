import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listMine, registerNamespace } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { CreateNamespaceDialog } from "./CreateNamespaceDialog";

// A create from any page drops the shared list_mine read: the picker and Namespaces in your
// org then read the new admin grant, instead of a cached list without the namespace.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, registerNamespace: vi.fn(async () => ({})), listMine: vi.fn(async () => []) };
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
// Creates `fresh-ns` and answers the fields each register call carried.
async function create() {
  await userEvent.type(screen.getByRole("textbox", { name: /^Name/ }), "fresh-ns");
  await userEvent.click(screen.getByRole("button", { name: "Create" }));
  await waitFor(() => expect(useStore.getState().identity?.namespace).toBe("fresh-ns"));
  return vi.mocked(registerNamespace).mock.calls.map(([, fields]) => fields);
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

  it("says a name that already existed had its settings changed, and a created one was created", async () => {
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

  it("says both when a name that already existed is written without the rule", async () => {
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
