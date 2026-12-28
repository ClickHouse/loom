/**
 * An org-scope confirm's words above its reach: a memory-facts action says its dry run's
 * consequence, whichever path asks, below any lead the caller gives, and neither is dropped.
 * A dry run's refusal throws as the change's own; any other failure as a reach not read,
 * whose toast offers Retry when the caller gives one.
 */
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ORG_LAYER, type Reach } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { ToastViewport } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { act, cleanup, render, screen, within } from "../../test/rtl";
import { confirmReach, ReachUnread, reachConfirmed, toastDryRunFailed } from "./ReachConfirm";

vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const lines = ["Memory facts follow this in 12 namespaces; payments and ops keep their own setting."];
const reach: Reach = { namespaces: 14, copied: { total: 0, names: [] }, hidden: { total: 0, names: [] }, lines };
const consequence = "caused_by is no longer used for memory facts in org acme; facts keep their verb.";
const ORG = { org: "acme", namespace: ORG_LAYER };

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const asked = () => vi.mocked(confirmAction).mock.calls[0][0].message;

describe("confirmReach", () => {
  // Fails if Stop using or an Undo, which ask through reachConfirmed, says less than the Use
  // row action, which asks through confirmReach itself.
  it("leads a memory-facts action with the dry run's consequence on either path", async () => {
    await reachConfirmed(ORG, "caused_by", "stop_using_for_memory_facts", async () => ({ reach, consequence }));
    expect(asked()).toBe(`${consequence}\n${lines[0]}`);
    vi.clearAllMocks();
    await confirmReach("caused_by", { reach, consequence }, "use_for_memory_facts", "org acme");
    expect(asked()).toBe(`${consequence}\n${lines[0]}`);
  });

  // Fails if a caller's lead replaces a memory-facts action's consequence, or the
  // consequence replaces the lead.
  it("keeps the caller's lead above the consequence", async () => {
    await confirmReach("caused_by", { reach, consequence }, "use_for_memory_facts", "org acme", { lead: "Said." });
    expect(asked()).toBe(`Said.\n${consequence}\n${lines[0]}`);
  });

  // Fails if another action's confirm, whose reach lines say what it does, repeats the
  // consequence its dry run also answers.
  it("leads no other action with the consequence", async () => {
    await reachConfirmed(ORG, "blocks", "hide", async () => ({ reach, consequence: "blocks is hidden." }));
    expect(asked()).toBe(lines[0]);
  });
});

describe("reachConfirmed", () => {
  const failing = (err: unknown) => () => Promise.reject(err);

  // Fails if a refusal, which the caller says as the change's own (on its field, as who
  // changed the term, as the upgrade's line), reaches it as a reach not read.
  it.each([
    ["a refusal", new ApiError({ status: 422, code: "VALIDATION_ERROR", detail: { reason: "alias_taken" } })],
    ["a term changed since it was read", new ApiError({ status: 409, code: "PRECONDITION_FAILED" })],
    ["a server without the op", new ApiError({ status: 404, code: "UNKNOWN_OP" })],
    [
      "an unfinished upgrade",
      new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } }),
    ],
  ])("throws %s as it came", async (_case, err) => {
    await expect(reachConfirmed(ORG, "blocks", "hide", failing(err))).rejects.toBe(err);
    expect(confirmAction).not.toHaveBeenCalled();
  });

  // Fails if any other failure of the dry run, after which nothing was saved, reaches the
  // caller as a failure it words as a write's, or without its cause.
  it.each([
    ["a lost connection", new TypeError("Failed to fetch")],
    ["a server error", new ApiError({ status: 500, code: "INTERNAL_ERROR" })],
    ["a busy server", new ApiError({ status: 503, code: "OVERLOADED" })],
  ])("throws %s as a reach it could not read", async (_case, err) => {
    const checking = vi.fn();
    const asked = reachConfirmed(ORG, "blocks", "hide", failing(err), checking);
    await expect(asked).rejects.toBeInstanceOf(ReachUnread);
    await expect(asked).rejects.toMatchObject({
      message: "Could not check where blocks reaches. Nothing was saved.",
      cause: err,
    });
    expect(checking.mock.calls).toEqual([[true], [false]]);
    expect(confirmAction).not.toHaveBeenCalled();
  });
});

describe("toastDryRunFailed", () => {
  const lost = new TypeError("Failed to fetch");
  const said = "Could not check where blocks reaches. Nothing was saved.";

  // Fails if a failed dry run whose control is still on the page (a row action, the term
  // dialog's Save) offers a second retry beside it.
  it("offers no action without a retry", () => {
    render(<ToastViewport />);
    act(() => toastDryRunFailed(said, lost));
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(`${said} Lost connection to Loom.`);
    expect(within(alert).queryByRole("button", { name: "Retry" })).toBeNull();
  });

  // Fails if the failed dry run of an Undo, whose toast left as it ran, drops the caller's
  // Retry, its focus, or the `onLeave` that gives the focus back when the toast is dismissed.
  it("offers the caller's Retry, focused, and runs its onLeave when dismissed", async () => {
    render(<ToastViewport />);
    const run = vi.fn();
    const onLeave = vi.fn();
    const raise = () =>
      act(() => toastDryRunFailed(said, lost, { action: { label: "Retry", run, focus: true }, onLeave }));
    raise();
    let alert = screen.getByRole("alert");
    expect(within(alert).getByRole("button", { name: "Retry" })).toHaveFocus();
    await userEvent.click(within(alert).getByRole("button", { name: "Dismiss notification" }));
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(run).not.toHaveBeenCalled();
    raise();
    alert = screen.getByRole("alert");
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(run).toHaveBeenCalledTimes(1);
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
