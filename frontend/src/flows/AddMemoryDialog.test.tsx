/**
 * Add memory: a write that committed with only lists and search behind closes the dialog as
 * after a success, so the person does not send it again; a failure keeps it open and says why.
 * A note saved as private closes it only when the answer says it was kept private.
 */
import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  setMemory: vi.fn(),
  getMemory: vi.fn(),
  getMemoryById: vi.fn(),
  getNamespace: vi.fn(async () => ({ writer_proposals: "off" })),
}));
vi.mock("../lib/tagVocabulary", () => ({ sharedTagVocabulary: vi.fn(async () => []) }));
vi.mock("../lib/errorWords", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/errorWords")>()),
  toastCommitted: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
  toastWithId: vi.fn(),
  toastErrorLine: vi.fn(),
}));
import {
  getMemory,
  getMemoryById,
  getNamespace,
  setMemory,
  type MemoryById,
  type MemoryDetail,
  type NamespaceInfo,
} from "../api";
import { toast, toastErrorLine, toastWithId } from "../components/Toast";
import { toastCommitted } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { AddMemoryDialog } from "./AddMemoryDialog";
import { confirmMemoryWrite } from "./confirmMemoryWrite";

const identity = { org: "acme", namespace: "team", agent: "loom-ui" };

async function mount({ isPrivate = false, namespace = identity.namespace, key = "coffee_pref" } = {}) {
  const onAdded = vi.fn();
  const onOpenChange = vi.fn();
  const { unmount } = render(
    <AddMemoryDialog open onOpenChange={onOpenChange} identity={{ ...identity, namespace }} onAdded={onAdded} />,
  );
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Key"), key);
  await user.type(screen.getByLabelText("Value"), "oat milk");
  if (isPrivate) await user.click(screen.getByRole("switch", { name: "Private" }));
  await user.click(screen.getByRole("button", { name: "Add memory" }));
  return { onAdded, onOpenChange, user, unmount };
}

const signedIn = (private_notes: { available: boolean; why: string; fix: string } | null, subject = "o@example.com") =>
  useStore.setState({ whoami: { authenticated: true, subject, private_notes } });
const AVAILABLE = { available: true, why: "", fix: "" };

describe("AddMemoryDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({
      whoami: null,
      identity: null,
      inspectedMemoryKey: null,
      inspectedOwner: null,
      inspectedScope: null,
      inspectedAgent: "",
    });
  });

  it.each([false, true])(
    "shows the active rule before sending and lets an exempt admin ask for review (%j)",
    async (exempt) => {
      vi.mocked(getNamespace).mockResolvedValueOnce({
        writer_proposals: "required",
        writer_proposals_exempt: exempt,
      } as NamespaceInfo);
      vi.mocked(setMemory).mockResolvedValue({ version: 1, pinned: false, status: "proposed" });
      render(<AddMemoryDialog open onOpenChange={vi.fn()} identity={identity} onAdded={vi.fn()} />);
      const user = userEvent.setup();
      await user.type(screen.getByLabelText("Key"), "billing/howto/retry");
      await user.type(screen.getByLabelText("Value"), "Check the confirmation.");
      if (exempt) {
        expect(screen.getByRole("button", { name: "Add memory" })).toBeEnabled();
        await user.click(screen.getByRole("switch", { name: "Request review" }));
      } else expect(screen.queryByRole("switch", { name: "Request review" })).toBeNull();
      expect(screen.getByText(/Teammates can read it during review/)).toBeVisible();
      await user.click(screen.getByRole("button", { name: "Submit proposal" }));
      expect(vi.mocked(setMemory).mock.calls[0][3]).toMatchObject({ proposed: true, private: false });
    },
  );

  it.each(["delegated", "own"] as const)("checks an independent rule for a caller in %s mode", async (mode) => {
    useStore.setState({
      whoami: {
        authenticated: true,
        subject: "writer@example.com",
        is_service_account: false,
        delegated: true,
        acting_for_mode: mode,
      },
    });
    vi.mocked(getNamespace).mockResolvedValueOnce({
      writer_proposals: "off",
      review_policy: "independent",
    } as NamespaceInfo);
    render(<AddMemoryDialog open onOpenChange={vi.fn()} identity={identity} onAdded={vi.fn()} />);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Key"), "billing/checks");
    await user.type(screen.getByLabelText("Value"), "Read the invoice status.");
    const held = mode === "delegated";
    const button = screen.getByRole("button", { name: held ? "Submit proposal" : "Add memory" });
    expect(button).toBeEnabled();
    expect(!!screen.queryByRole("switch", { name: "Request review" })).toBe(!held);
  });

  it.each(["own_user", "own_session"] as const)("keeps a %s write out of the shared review flow", async (scope) => {
    useStore.setState({
      whoami: {
        authenticated: true,
        subject: "writer@example.com",
        read_scope: scope,
        read_user_pinned: true,
        is_service_account: false,
      },
    });
    vi.mocked(getNamespace).mockResolvedValue({ writer_proposals: "required" } as NamespaceInfo);
    vi.mocked(setMemory).mockResolvedValue({ version: 1, pinned: false, status: "active" });
    try {
      const { onAdded } = await mount();
      expect(onAdded).toHaveBeenCalledOnce();
      expect(
        screen.getByText(
          scope === "own_session" ? /limits writes in team to one session/ : /limits writes in team to one user/,
        ),
      ).toBeVisible();
      expect(getNamespace).not.toHaveBeenCalled();
      expect(screen.queryByRole("switch", { name: "Request review" })).toBeNull();
      expect(vi.mocked(setMemory).mock.calls[0][3]).not.toHaveProperty("proposed");
    } finally {
      vi.mocked(getNamespace).mockReset();
    }
  });

  it("never asks for review on a personal save", async () => {
    signedIn(AVAILABLE);
    vi.mocked(setMemory).mockResolvedValue({ version: 1, pinned: false, status: "active" });
    await mount({ namespace: "personal-alex" });
    expect(screen.queryByRole("switch", { name: "Request review" })).toBeNull();
    expect(vi.mocked(setMemory).mock.calls[0][3]).not.toHaveProperty("proposed");
  });

  it("keeps a new draft in place when a previous receipt leads to another namespace", async () => {
    useStore.setState({ identity });
    confirmMemoryWrite(identity.org, "ops", "deploy/freeze", { status: "proposed" }, "add");
    const link = vi.mocked(toast).mock.calls.at(-1)?.[2]?.action;
    expect(link).toBeDefined();
    const form = render(<AddMemoryDialog open onOpenChange={vi.fn()} identity={identity} onAdded={vi.fn()} />);
    await userEvent.type(screen.getByLabelText("Value"), "oat milk");
    const navigate = vi.spyOn(useStore.getState(), "navigate").mockImplementation(() => {});
    try {
      act(() => link?.run());
      expect(navigate).not.toHaveBeenCalled();
      expect(useStore.getState().identity).toEqual(identity);
      expect(screen.getByLabelText("Value")).toHaveValue("oat milk");
      form.unmount();
      act(() => vi.mocked(toast).mock.calls.at(-1)?.[2]?.action?.run());
      expect(useStore.getState().identity?.namespace).toBe("ops");
      expect(navigate).toHaveBeenCalledWith("admin:review_queue", {
        query: { tab: "proposals", key: "deploy/freeze" },
      });
    } finally {
      navigate.mockRestore();
    }
  });

  it("opens a proposal only while the writer is in the same organization", async () => {
    useStore.setState({ identity });
    vi.mocked(setMemory).mockResolvedValue({ version: 1, pinned: false, namespace: "team", status: "proposed" });
    const { onAdded, onOpenChange, unmount } = await mount();
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    unmount();
    expect(onAdded).toHaveBeenCalledOnce();
    expect(toast).toHaveBeenCalledOnce();
    const [message, , options] = vi.mocked(toast).mock.calls[0];
    expect(message).toMatch(/Proposal sent to team.*admin must accept it/);
    expect(options?.action?.label).toBe("Open proposals");
    const navigate = vi.spyOn(useStore.getState(), "navigate").mockImplementation(() => {});
    try {
      useStore.setState({ identity: { ...identity, org: "other" } });
      options?.action?.run();
      expect(navigate).not.toHaveBeenCalled();
      useStore.setState({ identity });
      options?.action?.run();
      expect(navigate).toHaveBeenCalledWith("admin:review_queue", { query: { tab: "proposals", key: "coffee_pref" } });
    } finally {
      navigate.mockRestore();
    }
  });

  it("submits the full path and keeps a disputed proposal in Proposals", async () => {
    vi.mocked(setMemory).mockResolvedValue({
      version: 1,
      pinned: false,
      status: "proposed",
      conflict_verdict: "conflict",
    });
    await mount({ key: "billing/howto/check-retries" });
    expect(vi.mocked(setMemory).mock.calls[0][1]).toBe("billing/howto/check-retries");
    const [message, , opts] = vi.mocked(toast).mock.calls[0];
    expect(message).toMatch(/admin must accept.*may disagree/);
    expect(opts?.action?.label).toBe("Open proposals");
  });

  it.each([
    { status: "", conflict_verdict: "merge", id: "m1", label: "Open existing memory", text: /No new copy or proposal/ },
    {
      status: "duplicate",
      conflict_verdict: "duplicate",
      id: "m2",
      label: "Open original",
      text: /possible duplicate/,
    },
    {
      status: "conflicted",
      conflict_verdict: "conflict",
      id: "m1",
      label: "Open memory",
      text: /may disagree with another memory.*Conflicts/,
    },
  ])(
    "opens the memory the $conflict_verdict receipt names by ID",
    async ({ status, conflict_verdict, id, label, text }) => {
      useStore.setState({ identity });
      vi.mocked(setMemory).mockResolvedValue({
        version: 1,
        pinned: false,
        memory_id: "m1",
        status,
        conflict_verdict,
        duplicate_of: status === "duplicate" ? "m2" : "",
      });
      vi.mocked(getMemoryById).mockResolvedValue({
        found: true,
        namespace: "team",
        agent: "owner",
        user_id: "u",
        session_id: "s",
        memory_key: "customer/decision/drink",
        memory_id: id,
      } as MemoryById);
      const { onOpenChange, unmount } = await mount();
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      unmount();
      const [message, , options] = vi.mocked(toast).mock.calls[0];
      expect(message).toMatch(text);
      expect(options?.action?.label).toBe(label);
      await options?.action?.run();
      expect(getMemoryById).toHaveBeenCalledWith(identity.org, id, { omit_high_value: true });
      const state = useStore.getState();
      expect(state.inspectedMemoryKey).toBe("customer/decision/drink");
      expect(state.inspectedAgent).toBe("owner");
      expect(state.inspectedOwner).toEqual({ user_id: "u", session_id: "s" });
      expect(state.inspectedScope).toEqual({ namespace: "team", memoryId: id, exact: true });
    },
  );

  it.each([false, true])("falls back when checking review settings stalls, timeout only %j", async (only) => {
    const limit = new AbortController();
    if (only) vi.stubGlobal("AbortSignal", { timeout: () => limit.signal });
    const timeout = vi.spyOn(AbortSignal, "timeout").mockReturnValue(limit.signal);
    try {
      vi.mocked(getNamespace).mockImplementationOnce(
        (_id, options) =>
          new Promise((_resolve, reject) => {
            options?.signal?.addEventListener("abort", () => reject(new Error("timeout")));
          }),
      );
      render(<AddMemoryDialog open onOpenChange={vi.fn()} identity={identity} onAdded={vi.fn()} />);
      const user = userEvent.setup();
      await user.type(screen.getByLabelText("Key"), "billing/limits");
      await user.type(screen.getByLabelText("Value"), "Check quotas.");
      expect(screen.getByRole("button", { name: "Add memory" })).toBeDisabled();
      await act(async () => limit.abort());
      expect(screen.getByText(/review settings are unavailable/)).toBeVisible();
      expect(screen.getByRole("button", { name: "Add memory" })).toBeEnabled();
      expect(setMemory).not.toHaveBeenCalled();
    } finally {
      timeout.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("explains an occupied proposal key and keeps the text", async () => {
    vi.mocked(getNamespace).mockResolvedValueOnce({ writer_proposals: "required" } as NamespaceInfo);
    vi.mocked(setMemory).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "if_match_sha256 does not match current row" }),
    );
    const close = vi.fn();
    render(<AddMemoryDialog open onOpenChange={close} identity={identity} onAdded={vi.fn()} />);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Key"), "billing/draft");
    await user.type(screen.getByLabelText("Value"), "Check the invoice.");
    await user.click(screen.getByRole("button", { name: "Submit proposal" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("billing/draft is already in use in team");
    expect(screen.getByRole("alert")).toHaveTextContent(/different key/);
    expect(screen.queryByText(/if_match_sha256/)).toBeNull();
    expect(screen.getByLabelText("Value")).toHaveValue("Check the invoice.");
    expect(close).not.toHaveBeenCalled();
  });

  it.each(["second receipt", "another selection", "navigation"])("ignores a late lookup after %s", async (change) => {
    useStore.setState({ identity });
    const row = (id: string) =>
      ({
        found: true,
        namespace: identity.namespace,
        agent: identity.agent,
        memory_key: id,
        memory_id: id,
      }) as MemoryById;
    const click = (id: string) => {
      confirmMemoryWrite(identity.org, identity.namespace, id, { memory_id: id, conflict_verdict: "merge" }, "add");
      return vi.mocked(toast).mock.calls.at(-1)?.[2]?.action?.run();
    };
    let finish!: (value: MemoryById) => void;
    vi.mocked(getMemoryById).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const pending = click("first");
    if (change === "second receipt") {
      vi.mocked(getMemoryById).mockResolvedValueOnce(row("second"));
      await click("second");
    } else if (change === "another selection") {
      useStore.getState().inspect("second");
    } else {
      useStore.setState({ navSeq: useStore.getState().navSeq + 1 });
    }
    finish(row("first"));
    await pending;
    expect(useStore.getState().inspectedMemoryKey).toBe(change === "navigation" ? null : "second");
  });

  it("confirms a direct shared save", async () => {
    vi.mocked(setMemory).mockResolvedValue({ version: 1, pinned: false, status: "active" });
    await mount();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Memory added", "ok"));
  });

  it("closes on a write that committed with only lists and search behind", async () => {
    vi.mocked(setMemory).mockRejectedValue(
      new ApiError({ status: 503, code: "PUBLICATION_PENDING", detail: { retryable: false } }),
    );
    const { onAdded, onOpenChange } = await mount();
    await waitFor(() => expect(setMemory).toHaveBeenCalled());
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(onAdded).toHaveBeenCalledTimes(1);
    expect(toastCommitted).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("stays open with the reason on a failure", async () => {
    vi.mocked(setMemory).mockRejectedValue(new ApiError({ status: 409, message: "the key is locked" }));
    const { onAdded, onOpenChange } = await mount();
    expect(await screen.findByText(/the key is locked/)).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(onAdded).not.toHaveBeenCalled();
  });

  it("saves a private note and says who reads it", async () => {
    signedIn(AVAILABLE);
    vi.mocked(setMemory).mockResolvedValue({
      version: 1,
      pinned: false,
      namespace: "home",
      private: true,
      next: "Saved to your private notes.",
      recorded_conversation_note: "The conversation is recorded.",
    });
    const { onOpenChange } = await mount({ isPrivate: true });
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(vi.mocked(setMemory).mock.calls[0][3]).toMatchObject({ private: true });
    expect(toastWithId).toHaveBeenCalledWith("Saved to your private notes. The conversation is recorded.", "ok", null);
  });

  // Fails when a note the team can read is reported as saved, or its error leaves by itself.
  it("an answer without private true stays on screen as an error", async () => {
    signedIn(AVAILABLE);
    vi.mocked(setMemory).mockResolvedValue({ version: 1, pinned: false, namespace: "team" });
    const { onAdded, onOpenChange, user } = await mount({ isPrivate: true });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This note was not kept private. It is in team, and everyone who can read team can read it. Open it to delete it.",
    );
    expect(toast).not.toHaveBeenCalled();
    expect(toastWithId).not.toHaveBeenCalled();
    expect(onAdded).toHaveBeenCalledTimes(1);
    // A click beside the dialog does not dismiss it.
    await user.click(document.querySelector(".bg-overlay") as HTMLElement);
    expect(onOpenChange).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Open" }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "coffee_pref",
      inspectedScope: { namespace: "team" },
    });
  });

  describe("a private save that is done, whose answer does not say where the note is", () => {
    const pending = new ApiError({ status: 503, code: "PUBLICATION_PENDING", detail: { committed: true } });
    const save = async (row: Partial<MemoryDetail> | Error) => {
      signedIn(AVAILABLE);
      vi.mocked(setMemory).mockRejectedValue(pending);
      if (row instanceof Error) vi.mocked(getMemory).mockRejectedValue(row);
      else vi.mocked(getMemory).mockResolvedValue(row as MemoryDetail);
      return mount({ isPrivate: true });
    };

    // Fails when a note the team can read is reported as done.
    it("is an error when the team holds the note", async () => {
      const { onOpenChange } = await save({ found: true, value: "oat milk" });
      expect(await screen.findByRole("alert")).toHaveTextContent("This note was not kept private. It is in team,");
      expect(vi.mocked(getMemory).mock.calls[0].slice(0, 2)).toEqual([identity, "coffee_pref"]);
      expect(onOpenChange).not.toHaveBeenCalled();
      expect(toastCommitted).not.toHaveBeenCalled();
    });

    it("is done when the note read back is private", async () => {
      const { onOpenChange } = await save({ found: true, value: "oat milk", private: true, namespace: "home" });
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      expect(vi.mocked(toastCommitted).mock.calls).toEqual([[pending]]);
    });

    // Fails when a note in a namespace named after its owner, where none is marked private, is
    // reported as one the team can read.
    it("is done in the person's own namespace, named as they are", async () => {
      signedIn(AVAILABLE, "ana");
      vi.mocked(setMemory).mockRejectedValue(pending);
      const { onOpenChange } = await mount({ isPrivate: true, namespace: "ana" });
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      expect(vi.mocked(toastCommitted).mock.calls).toEqual([[pending]]);
      expect(getMemory).not.toHaveBeenCalled();
    });

    // Fails when the person is sent to the team's memory, which has no badge, to look for one.
    it("is looked for on the page when the team holds another memory under the key", async () => {
      const { onOpenChange } = await save({ found: true, value: "tea" });
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      expect(vi.mocked(toastCommitted).mock.calls).toEqual([
        [
          pending,
          "Loom saved the note but did not confirm that it is private. team holds another memory under coffee_pref: look on the Memories page for yours, with the Private badge. It can take a moment to appear there.",
        ],
      ]);
    });

    it.each([
      ["no row yet", { found: false }],
      ["an earlier text of the note", { found: true, value: "tea", private: true, namespace: "home" }],
      ["a failed read", new Error("Failed to fetch")],
    ])("is not confirmed on %s", async (_, row) => {
      const { onOpenChange } = await save(row);
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      const [, line, more] = vi.mocked(toastCommitted).mock.calls[0];
      expect(line).toMatch(/did not confirm that it is private/);
      more?.action?.run();
      expect(useStore.getState()).toMatchObject({
        inspectedMemoryKey: "coffee_pref",
        inspectedScope: { namespace: "team" },
      });
    });
  });

  // Fails when the answer of a save whose dialog was closed closes, wipes or marks the next one.
  describe("closed while a save is under way, and opened again for another memory", () => {
    const pending = new ApiError({ status: 503, code: "PUBLICATION_PENDING", detail: { committed: true } });
    const onAdded = vi.fn();
    function Page() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>
            New
          </button>
          <AddMemoryDialog open={open} onOpenChange={setOpen} identity={identity} onAdded={onAdded} />
        </>
      );
    }
    /** Saves a private note, cancels, types the key of another, then lets `call` answer. */
    const late = async <T,>(call: { mockReturnValue(v: Promise<T>): unknown }, answer: Promise<T>) => {
      let land = () => {};
      call.mockReturnValue(new Promise<void>((r) => (land = r)).then(() => answer));
      signedIn(AVAILABLE);
      render(<Page />);
      const user = userEvent.setup();
      const type = async (key: string) => {
        await user.click(screen.getByRole("button", { name: "New" }));
        await user.type(screen.getByLabelText("Key"), key);
        await user.type(screen.getByLabelText("Value"), "oat milk");
      };
      await type("coffee_pref");
      await user.click(screen.getByRole("switch", { name: "Private" }));
      await user.click(screen.getByRole("button", { name: "Add memory" }));
      await user.click(screen.getByRole("button", { name: "Cancel" }));
      await type("tea_pref");
      await act(async () => land());
      expect(screen.getByLabelText("Key")).toHaveValue("tea_pref");
      expect(screen.getByRole("button", { name: "Add memory" })).toBeEnabled();
      expect(screen.queryByRole("alert")).toBeNull();
    };

    it("says that the note was saved", async () => {
      const saved = { version: 1, pinned: false, namespace: "home", private: true, next: "Saved." };
      await late(vi.mocked(setMemory), Promise.resolve(saved));
      expect(toastWithId).toHaveBeenCalledWith("Saved.", "ok", null);
      expect(onAdded).toHaveBeenCalledTimes(1);
    });

    it("says that the note was not kept private, with the way to it", async () => {
      vi.mocked(setMemory).mockRejectedValue(pending);
      await late(vi.mocked(getMemory), Promise.resolve({ found: true, value: "oat milk" } as MemoryDetail));
      expect(onAdded).toHaveBeenCalledTimes(1);
      const [line, kind, , opts] = vi.mocked(toastWithId).mock.calls[0];
      expect([line, kind]).toEqual([
        expect.stringMatching(/^coffee_pref: This note was not kept private\. It is in team,/),
        "error",
      ]);
      act(() => opts?.action?.run());
      expect(useStore.getState()).toMatchObject({
        inspectedMemoryKey: "coffee_pref",
        inspectedScope: { namespace: "team" },
      });
    });

    it("says that the note was not saved", async () => {
      const refused = new ApiError({ status: 409, message: "the key is locked" });
      const answer = Promise.reject(refused);
      answer.catch(() => {});
      await late(vi.mocked(setMemory), answer);
      expect(toastErrorLine).toHaveBeenCalledWith(expect.stringMatching(/^coffee_pref: .*the key is locked/), refused);
      expect(onAdded).not.toHaveBeenCalled();
    });
  });

  it("words a refused private note for the person", async () => {
    signedIn(AVAILABLE);
    const message =
      "Not saved. Your own namespace is being created: try again in a second. Do not save it to the team instead; tell the user.";
    vi.mocked(setMemory).mockRejectedValue(new ApiError({ status: 503, code: "OVERLOADED", message }));
    await mount({ isPrivate: true });
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Not saved. Your own namespace is being created: try again in a second.",
    );
  });

  it("a switch that turned unavailable while on can be turned off", async () => {
    signedIn(AVAILABLE);
    render(<AddMemoryDialog open onOpenChange={() => {}} identity={identity} onAdded={() => {}} />);
    const user = userEvent.setup();
    const button = screen.getByRole("switch", { name: "Private" });
    await user.type(screen.getByLabelText("Key"), "coffee_pref");
    await user.type(screen.getByLabelText("Value"), "oat milk");
    await user.click(button);
    act(() => signedIn({ available: false, why: "no_reach", fix: "Create a token." }));
    expect(screen.getByRole("button", { name: "Add memory" })).toBeDisabled();
    await user.click(button);
    expect(button).not.toBeChecked();
    expect(button).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add memory" })).toBeEnabled();
  });

  it("unavailable switch gives the fix", () => {
    const line = () => screen.getByRole("switch", { name: "Private" });
    signedIn({ available: false, why: "no_reach", fix: "Run `loom token create --namespace <team>`." });
    const { rerender } = render(
      <AddMemoryDialog open onOpenChange={() => {}} identity={identity} onAdded={() => {}} />,
    );
    expect(line()).toBeDisabled();
    expect(line()).toHaveAccessibleDescription("Run loom token create --namespace team.");

    // Without sign-in whoami names no person and carries no answer about private notes.
    useStore.setState({ whoami: { authenticated: false } });
    rerender(<AddMemoryDialog open onOpenChange={() => {}} identity={identity} onAdded={() => {}} />);
    expect(line()).toBeDisabled();
    expect(line()).toHaveAccessibleDescription(
      "Everyone who can reach this server reads everything on it, so a note here cannot be private.",
    );

    signedIn(AVAILABLE);
    rerender(<AddMemoryDialog open onOpenChange={() => {}} identity={identity} onAdded={() => {}} />);
    expect(line()).not.toBeChecked();
    expect(line()).toHaveAccessibleDescription(
      "With Private on, your team cannot read the note. Your organisation's admins can.",
    );
  });
});
