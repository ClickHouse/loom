import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { updateKnowledgeSource } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { axeViolations } from "../test/axe";
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import {
  CONFIRM_LABEL,
  DAYS_LABEL,
  daysNote,
  RECORD_EFFECT,
  TermsAttestationDialog,
  TICK_TO_RECORD,
  withdrawEffect,
} from "./TermsAttestationDialog";

vi.mock("../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../api/knowledgeSources")>()),
  updateKnowledgeSource: vi.fn(),
}));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));

const NS = { org: "acme", namespace: "team" };
type Shown = Pick<KnowledgeSource, "name" | "kind_options" | "terms_attested_at">;
const OPEN: Shown = { name: "decks", kind_options: {}, terms_attested_at: "" };
const attested = (rolling_days?: number): Shown => ({
  name: "decks",
  kind_options: rolling_days === undefined ? {} : { rolling_days },
  terms_attested_at: "2026-11-02T09:00:00Z",
});

/** The dialog behind a row control that opens it, as Library → Sources has it. */
function Opener({ source, onDone = () => {} }: { source: Shown; onDone?: () => void }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Record terms attestation
      </button>
      {open && <TermsAttestationDialog {...NS} source={source} onClose={() => setOpen(false)} onDone={onDone} />}
    </>
  );
}

async function opened(source: Shown, onDone?: () => void) {
  const user = userEvent.setup();
  render(<Opener source={source} onDone={onDone} />);
  await user.click(screen.getByRole("button", { name: "Record terms attestation" }));
  await screen.findByRole("dialog");
  return user;
}

beforeEach(() => {
  vi.mocked(updateKnowledgeSource).mockResolvedValue({ name: "decks" } as Awaited<
    ReturnType<typeof updateKnowledgeSource>
  >);
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe("TermsAttestationDialog", () => {
  // Fails when an attestation can be sent before the person confirms they hold the
  // permission, or the reference is not what is sent.
  it("records the reference only once the confirmation is ticked", async () => {
    const done = vi.fn();
    const user = await opened(OPEN, done);
    expect(screen.getByText(RECORD_EFFECT)).toBeInTheDocument();
    await user.type(screen.getByLabelText("Reference"), "contract 12");
    const record = screen.getByRole("button", { name: "Record" });
    expect(record).toHaveAttribute("aria-disabled", "true");
    expect(record).toHaveAccessibleDescription(TICK_TO_RECORD);
    await user.click(record);
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
    await user.click(screen.getByRole("checkbox", { name: CONFIRM_LABEL }));
    expect(record).not.toHaveAttribute("aria-disabled");
    await user.click(record);
    await waitFor(() => expect(done).toHaveBeenCalled());
    expect(updateKnowledgeSource).toHaveBeenCalledWith(NS, "decks", {
      kind_options: { terms_attestation: { reference: "contract 12" } },
    });
    expect(toast).toHaveBeenCalledWith("Recorded the terms attestation of decks", "ok");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // Fails when a blank reference, which the server reads as a withdrawal, can be recorded.
  it("records no blank reference", async () => {
    const user = await opened(OPEN);
    await user.click(screen.getByRole("checkbox", { name: CONFIRM_LABEL }));
    await user.type(screen.getByLabelText("Reference"), "   ");
    await user.click(screen.getByRole("button", { name: "Record" }));
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
  });

  // Fails when the server's refusal of a caller who is not an org admin of the namespace
  // closes the dialog or is not shown in it.
  it("shows an org admin refusal in the open dialog", async () => {
    vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(
      new ApiError({
        status: 403,
        code: "AUTH_INSUFFICIENT",
        message: "an org admin who administers the namespace records a terms attestation",
        detail: { reason: "org_admin_required" },
      }),
    );
    const done = vi.fn();
    const user = await opened(OPEN, done);
    await user.type(screen.getByLabelText("Reference"), "contract 12");
    await user.click(screen.getByRole("checkbox", { name: CONFIRM_LABEL }));
    await user.click(screen.getByRole("button", { name: "Record" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "an org admin who administers the namespace records a terms attestation",
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(done).not.toHaveBeenCalled();
  });

  // Fails when a withdrawal sends more than the blank reference on a source whose window
  // is within the limit, or does not say what it brings back.
  it.each([
    { stored: 10, keeps: 10 },
    { stored: undefined, keeps: 28 },
  ])("withdraws with the blank reference alone when the window is $stored", async ({ stored, keeps }) => {
    const user = await opened(attested(stored));
    expect(screen.getByText(withdrawEffect(keeps))).toBeInTheDocument();
    expect(screen.queryByLabelText(DAYS_LABEL)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Withdraw" }));
    await waitFor(() =>
      expect(updateKnowledgeSource).toHaveBeenCalledWith(NS, "decks", {
        kind_options: { terms_attestation: { reference: "" } },
      }),
    );
    expect(toast).toHaveBeenCalledWith("Withdrew the terms attestation of decks", "ok");
  });

  // Fails when a withdrawal from a source whose window is past the limit does not lower it
  // in the same update, which the server would refuse.
  it.each([
    { typed: null, sent: 30 },
    { typed: "20", sent: 20 },
  ])("lowers a 60-day window to $sent with the withdrawal", async ({ typed, sent }) => {
    const user = await opened(attested(60));
    const days = screen.getByLabelText(DAYS_LABEL);
    expect(days).toHaveValue("30");
    expect(days).toHaveAccessibleDescription(daysNote(60));
    if (typed !== null) fireEvent.change(days, { target: { value: typed } });
    expect(screen.getByText(withdrawEffect(sent))).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Withdraw" }));
    await waitFor(() =>
      expect(updateKnowledgeSource).toHaveBeenCalledWith(NS, "decks", {
        kind_options: { terms_attestation: { reference: "" }, rolling_days: sent },
      }),
    );
  });

  // Fails when a window past the limit can be kept by a withdrawal.
  it("refuses a window past the limit in the days field without a request", async () => {
    const user = await opened(attested(60));
    const days = screen.getByLabelText(DAYS_LABEL);
    fireEvent.change(days, { target: { value: "45" } });
    await user.click(screen.getByRole("button", { name: "Withdraw" }));
    expect(days).toHaveAttribute("aria-invalid", "true");
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
  });

  // Fails when the dialog does not open on its reference field, its Tab order leaves the
  // fields' order, Escape does not close it, or the focus is lost on close.
  it("opens on the reference, tabs through its controls, and gives the focus back", async () => {
    // jsdom lays nothing out: every control is drawn, as the dialog's first focus asks.
    vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([new DOMRect()] as unknown as DOMRectList);
    const user = await opened(OPEN);
    expect(screen.getByLabelText("Reference")).toHaveFocus();
    expect(await axeViolations(document.body)).toEqual([]);
    await user.tab();
    expect(screen.getByRole("checkbox", { name: CONFIRM_LABEL })).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Record" })).toHaveFocus();
    // On Record its reason's tooltip is open, which an Escape closes first.
    await user.click(screen.getByLabelText("Reference"));
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("button", { name: "Record terms attestation" })).toHaveFocus();
  });

  // Fails when Escape closes the dialog while its update is in flight.
  it("stays open on Escape while the update is in flight", async () => {
    vi.mocked(updateKnowledgeSource).mockReturnValueOnce(new Promise(() => {}));
    const user = await opened(attested(10));
    await user.click(screen.getByRole("button", { name: "Withdraw" }));
    await user.keyboard("{Escape}");
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  // Fails when the withdrawal's days field fails an accessibility check.
  it("passes axe with the days field", async () => {
    await opened(attested(60));
    expect(await axeViolations(document.body)).toEqual([]);
  });
});
