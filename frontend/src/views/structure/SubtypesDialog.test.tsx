/**
 * The retire of a parent type: its title and body, Cancel focused first, each action's
 * label by the count of subtypes, and which callback each button calls.
 */
import { cleanup, render, screen } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../../test/axe";
import { SubtypesDialog } from "./SubtypesDialog";

afterEach(cleanup);

function show(children: string[], below = children.length, checking = false, busy = false) {
  const calls = { all: vi.fn(), detach: vi.fn(), cancel: vi.fn() };
  render(
    <SubtypesDialog
      name="service"
      children={children}
      below={below}
      busy={busy}
      checking={checking}
      onRetireAll={calls.all}
      onDetach={calls.detach}
      onCancel={calls.cancel}
    />,
  );
  return calls;
}

describe("SubtypesDialog", () => {
  it("names the subtypes and offers both actions, with Cancel focused first", async () => {
    const calls = show(["checkout_service", "microservice"], 3);
    const dialog = screen.getByRole("dialog", { name: "Retire service?" });
    expect(dialog).toHaveAccessibleDescription("service is the parent type of checkout_service and microservice.");
    expect(screen.getByRole("button", { name: "Cancel" })).toHaveFocus();
    await userEvent.click(screen.getByRole("button", { name: "Retire service and its 3 subtypes" }));
    await userEvent.click(screen.getByRole("button", { name: "Make them top-level, then retire" }));
    expect(calls.all).toHaveBeenCalledTimes(1);
    expect(calls.detach).toHaveBeenCalledTimes(1);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if the dialog, which hides the page's status line from a screen reader, says
  // nothing while an org-scope action's dry run runs.
  it("says Checking reach… in its status line while an action's dry run runs", () => {
    show(["microservice"], 1, true);
    expect(screen.getByRole("status")).toHaveTextContent("Checking reach…");
    cleanup();
    show(["microservice"]);
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  // Fails if an action is disabled while one runs: a browser drops the focus from a disabled
  // button, and a Cancel of the reach confirm then gives it back to no button.
  it("keeps both actions focusable while one runs, and ignores their presses", async () => {
    const calls = show(["microservice"], 1, true, true);
    for (const name of ["Retire service and its subtype", "Make it top-level, then retire"]) {
      const action = screen.getByRole("button", { name });
      expect(action).toBeEnabled();
      expect(action).toHaveAttribute("aria-busy", "true");
      await userEvent.click(action);
      expect(action).toHaveFocus();
    }
    expect(calls.all).not.toHaveBeenCalled();
    expect(calls.detach).not.toHaveBeenCalled();
  });

  it("words one subtype, and Escape cancels", async () => {
    const calls = show(["microservice"]);
    expect(screen.getByRole("button", { name: "Retire service and its subtype" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Make it top-level, then retire" })).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    expect(calls.cancel).toHaveBeenCalled();
  });
});
