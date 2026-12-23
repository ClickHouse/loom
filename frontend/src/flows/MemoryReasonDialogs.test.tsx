// The reason dialogs of a memory's lock, reject and redact: each reason field holds at most
// its op's bound, so a reason the server would refuse cannot be typed, and the reason
// typed is the one sent.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { lockMemory, rejectMemory } from "../api/memoryLifecycle";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, waitFor } from "../test/rtl";
import { LockMemoryDialog, RedactVersionDialog, RejectMemoryDialog } from "./MemoryReasonDialogs";

vi.mock("../api/memoryLifecycle", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/memoryLifecycle")>()),
  lockMemory: vi.fn(),
  rejectMemory: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const ROW = { org: "acme", namespace: "team", agent: "coder", user_id: "-", session_id: "-" };

describe("The memory reason dialogs", () => {
  beforeEach(() => {
    vi.mocked(rejectMemory).mockReset();
    vi.mocked(lockMemory).mockReset();
    vi.mocked(rejectMemory).mockResolvedValue({ rejected: true });
  });
  afterEach(cleanup);

  // Fails if the reject reason takes more than memory.reject's 512 characters, or if the
  // reason sent is not the one typed.
  it("holds a reject reason to its op's bound and sends it", async () => {
    const onDone = vi.fn();
    render(<RejectMemoryDialog row={ROW} memoryKey="notes/a" onDone={onDone} onClose={vi.fn()} />);
    const field = screen.getByRole("textbox", { name: "Reason" });
    expect(field).toHaveAttribute("maxlength", "512");
    // The dialog renders in a portal outside render's container, so axe reads the dialog.
    expect(await axeViolations(screen.getByRole("dialog", { name: "Mark as wrong" }))).toEqual([]);
    await userEvent.type(field, "Wrong office");
    await userEvent.click(screen.getByRole("button", { name: "Mark as wrong" }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(rejectMemory).toHaveBeenCalledWith(ROW, "notes/a", "Wrong office");
  });

  // Fails if the lock reason takes more than memory.lock's 512 characters.
  it("holds a lock reason to memory.lock's bound", () => {
    render(<LockMemoryDialog row={ROW} memoryKey="notes/a" onDone={vi.fn()} onClose={vi.fn()} />);
    expect(screen.getByRole("textbox", { name: "Reason" })).toHaveAttribute("maxlength", "512");
  });

  // Fails if the redact reason, which memory.redact does not bound, is cut.
  it("leaves a redact reason unbounded", () => {
    render(
      <RedactVersionDialog memoryKey="notes/a" label="the version of noon" onSubmit={vi.fn()} onClose={vi.fn()} />,
    );
    expect(screen.getByRole("textbox", { name: "Reason" })).not.toHaveAttribute("maxlength");
  });
});
