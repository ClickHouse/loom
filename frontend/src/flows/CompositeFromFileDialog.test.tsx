// Adding a composite read from a file: a file for another namespace keeps Check and Save
// disabled, Check sends a dry run and lists each part, and Save closes with what it stored.
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setComposite, type CompositeSetOutput } from "../api/composites";
import { wrongNamespace } from "../lib/composites";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, within } from "../test/rtl";
import { CompositeFromFileDialog } from "./CompositeFromFileDialog";

vi.mock("../api/composites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/composites")>()),
  setComposite: vi.fn(),
}));

const set = vi.mocked(setComposite);
const ID = { org: "acme", namespace: "eng" };
const DIGEST = "c122e1712d68".padEnd(64, "0");
const DECLARATION = {
  name: "blocker_fixes",
  description: "Blocker issues matching a topic.",
  parts: [{ id: "blockers", kind: "search", request: { top_k: 20 } }],
};

const answer = (over: Partial<CompositeSetOutput> = {}): CompositeSetOutput => ({
  name: "blocker_fixes",
  digest: DIGEST,
  state: "pending",
  stored: true,
  parts: [{ id: "blockers", kind: "search", op: "search.query", valid: true, errors: [] }],
  waves: [["blockers"]],
  lint: [],
  ...over,
});

const onSaved = vi.fn();
const open = async (file: Record<string, unknown>) => {
  const user = userEvent.setup();
  const view = render(<CompositeFromFileDialog id={ID} onClose={() => {}} onSaved={onSaved} />);
  const dialog = await screen.findByRole("dialog", { name: "Add a composite read from a file" });
  const picked = new File([JSON.stringify(file)], "blocker_fixes.json", { type: "application/json" });
  await user.upload(within(dialog).getByLabelText("Choose a file"), picked);
  return { user, dialog, view };
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("CompositeFromFileDialog", () => {
  // Fails when a file written for another namespace can be checked or saved into this one.
  it("keeps Save disabled for a file of another namespace", async () => {
    const { dialog } = await open({ ...DECLARATION, namespace: "ops" });
    expect(await within(dialog).findByRole("list", { name: "Problems" })).toHaveTextContent(wrongNamespace("ops"));
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "Check" })).toBeDisabled();
  });

  // Fails when the same file chosen again, as after an edit that fixes a listed problem,
  // is not read again: an input that keeps its value sends no change.
  it("reads a file chosen again", async () => {
    const picked = new File([JSON.stringify({ ...DECLARATION, namespace: "ops" })], "blocker_fixes.json", {
      type: "application/json",
    });
    const read = vi.spyOn(picked, "text");
    const user = userEvent.setup();
    render(<CompositeFromFileDialog id={ID} onClose={() => {}} onSaved={onSaved} />);
    const dialog = await screen.findByRole("dialog", { name: "Add a composite read from a file" });
    const input = within(dialog).getByLabelText("Choose a file");
    await user.upload(input, picked);
    expect(await within(dialog).findByRole("list", { name: "Problems" })).toBeInTheDocument();
    await user.upload(input, picked);
    await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  });

  // Fails when Check stores, or does not list each part's validation and the digest.
  it("checks with a dry run and lists each part", async () => {
    set.mockResolvedValueOnce(answer({ state: null, stored: false }));
    const { user, dialog, view } = await open({ ...DECLARATION, namespace: "eng", dry_run: false });
    await user.click(within(dialog).getByRole("button", { name: "Check" }));
    expect(await within(dialog).findByRole("list", { name: "Checked parts" })).toHaveTextContent(
      "blockers · search ok",
    );
    expect(within(dialog).getByText(DIGEST)).toBeInTheDocument();
    expect(set).toHaveBeenCalledWith(ID, DECLARATION, true);
    expect(onSaved).not.toHaveBeenCalled();
    expect(await axeViolations(view.baseElement)).toEqual([]);
  });

  // Fails when Save closes with a line that misstates what the server stored.
  it.each([
    [answer(), "Saved as pending approval, version c122e1712d68"],
    [
      answer({ stored: false, state: "approved" }),
      "Already approved: version c122e1712d68 is serving; nothing changed.",
    ],
    [answer({ stored: false, state: "pending" }), "Already pending approval: version c122e1712d68."],
  ])("closes a Save with what it stored (%#)", async (saved, line) => {
    set.mockResolvedValueOnce(saved);
    const { user, dialog } = await open(DECLARATION);
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalledWith(line));
    expect(set).toHaveBeenCalledWith(ID, DECLARATION, false);
  });
});
