/**
 * Add memory: a write that committed with only lists and search behind closes the dialog as
 * after a success, so the person does not send it again; a failure keeps it open and says why.
 * A note saved as private closes it only when the answer says it was kept private.
 */
import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  setMemory: vi.fn(),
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
}));
import { setMemory } from "../api";
import { toast, toastWithId } from "../components/Toast";
import { toastCommitted } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { AddMemoryDialog } from "./AddMemoryDialog";

const identity = { org: "acme", namespace: "team", agent: "loom-ui" };

async function mount({ isPrivate = false } = {}) {
  const onAdded = vi.fn();
  const onOpenChange = vi.fn();
  render(<AddMemoryDialog open onOpenChange={onOpenChange} identity={identity} onAdded={onAdded} />);
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Key (lower_snake_case)"), "coffee_pref");
  await user.type(screen.getByLabelText("Value"), "oat milk");
  if (isPrivate) await user.click(screen.getByRole("switch", { name: "Private" }));
  await user.click(screen.getByRole("button", { name: "Add memory" }));
  return { onAdded, onOpenChange, user };
}

const signedIn = (private_notes: { available: boolean; why: string; fix: string } | null) =>
  useStore.setState({ whoami: { authenticated: true, subject: "o@example.com", private_notes } });
const AVAILABLE = { available: true, why: "", fix: "" };

describe("AddMemoryDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, inspectedMemoryKey: null });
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
    expect(line()).toHaveAccessibleDescription("Your team cannot read it. Your organisation's admins can.");
  });
});
