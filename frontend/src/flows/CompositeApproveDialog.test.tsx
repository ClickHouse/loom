// Approving a composite read: what the person publishes shows before the checkbox, the
// changes from the serving version show when one serves, Approve waits for the box, and a
// refusing lint finding keeps both disabled.
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { approveComposite, type CompositeEntry } from "../api/composites";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, within } from "../test/rtl";
import { approveLabel, CANNOT_PUBLISH, CompositeApproveDialog } from "./CompositeApproveDialog";

vi.mock("../api/composites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/composites")>()),
  approveComposite: vi.fn(),
}));

const approve = vi.mocked(approveComposite);
const ID = { org: "acme", namespace: "eng" };
const PENDING_DIGEST = "b".repeat(64);

const APPROVED: CompositeEntry = {
  name: "blocker_fixes",
  digest: "a".repeat(64),
  state: "approved",
  description: "Blocker issues matching a topic.",
  params: [{ name: "topic", type: "string", required: true, default: null, description: "Words the issues contain." }],
  parts: [
    {
      id: "blockers",
      kind: "search",
      op: "search.query",
      namespace: "eng",
      request: { top_k: 20 },
      bindings: [{ path: "query", param: "topic" }],
    },
  ],
  waves: [["blockers"]],
  example: { op: "eng/composite/blocker_fixes", params: { topic: "<topic>" } },
  lint: [],
};
const PENDING: CompositeEntry = {
  ...APPROVED,
  digest: PENDING_DIGEST,
  state: "pending",
  parts: [{ ...APPROVED.parts[0], request: { top_k: 50 } } as CompositeEntry["parts"][number]],
};

const onApproved = vi.fn();
const show = (entry: CompositeEntry, approved: CompositeEntry | null) =>
  render(
    <CompositeApproveDialog id={ID} entry={entry} approved={approved} onClose={() => {}} onApproved={onApproved} />,
  );

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("CompositeApproveDialog", () => {
  // Fails when the description, a parameter or a part's op, namespace, request or bindings
  // is not shown before the checkbox, or Approve sends before the box is ticked.
  it("shows what is published before the checkbox and approves once it is ticked", async () => {
    approve.mockResolvedValueOnce({ name: "blocker_fixes", digest: PENDING_DIGEST, state: "approved", changed: true });
    const user = userEvent.setup();
    const { baseElement } = show(PENDING, null);
    const dialog = await screen.findByRole("dialog", { name: "Approve blocker_fixes" });
    const box = within(dialog).getByRole("checkbox", { name: approveLabel(PENDING_DIGEST) });
    const shown = [
      within(dialog).getByText(PENDING.description),
      within(dialog).getByRole("table", { name: "Parameters of blocker_fixes" }),
      within(dialog).getByText("blockers · search · search.query · eng"),
      within(dialog).getByText(/"top_k": 50/),
    ];
    for (const el of shown) {
      expect(el.compareDocumentPosition(box) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    }
    expect(within(dialog).getByText(/"param": "topic"/)).toBeInTheDocument();
    expect(within(dialog).queryByText("Changes from the serving version")).toBeNull();
    const button = within(dialog).getByRole("button", { name: "Approve" });
    expect(button).toBeDisabled();
    await user.click(box);
    expect(button).toBeEnabled();
    await user.click(button);
    await vi.waitFor(() => expect(onApproved).toHaveBeenCalledTimes(1));
    expect(approve).toHaveBeenCalledWith(ID, "blocker_fixes", PENDING_DIGEST);
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when an approver of a change is not shown what it changes from the serving one.
  it("shows the changes from the serving version", async () => {
    show(PENDING, APPROVED);
    const dialog = await screen.findByRole("dialog", { name: "Approve blocker_fixes" });
    expect(within(dialog).getByRole("list", { name: "Changes from the serving version" })).toHaveTextContent(
      "Part blockers changed: request.top_k",
    );
  });

  // Fails when a description the server would refuse can be approved, or the person is not
  // told what to do instead.
  it("keeps the checkbox and Approve disabled on a refusing finding", async () => {
    const refused = { rule: "secret", action: "refuse", field: "description", detail: "token" } as const;
    show({ ...PENDING, lint: [{ ...refused, rule: "vague", action: "advise" }, refused] }, null);
    const dialog = await screen.findByRole("dialog", { name: "Approve blocker_fixes" });
    expect(within(dialog).getByText(CANNOT_PUBLISH)).toBeInTheDocument();
    const findings = within(within(dialog).getByRole("list", { name: "Lint findings" })).getAllByRole("listitem");
    expect(findings[0]).toHaveTextContent(/^Refused: description: secret/);
    expect(within(dialog).getByRole("checkbox", { name: approveLabel(PENDING_DIGEST) })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "Approve" })).toBeDisabled();
  });

  // Fails when a refusal of an agent's approve, or of a lint that changed since the list
  // was read, is not shown in the dialog.
  it("shows the server's refusal and the findings it names", async () => {
    approve.mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "The description holds a refusing lint finding.",
        detail: {
          reason: "description_lint",
          findings: [{ rule: "secret", action: "refuse", field: "description", detail: "token" }],
        },
      }),
    );
    const user = userEvent.setup();
    show(PENDING, null);
    const dialog = await screen.findByRole("dialog", { name: "Approve blocker_fixes" });
    await user.click(within(dialog).getByRole("checkbox", { name: approveLabel(PENDING_DIGEST) }));
    await user.click(within(dialog).getByRole("button", { name: "Approve" }));
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(within(dialog).getByRole("list", { name: "Refused findings" })).toHaveTextContent(
      'description: secret ("token")',
    );
    expect(onApproved).not.toHaveBeenCalled();
  });
});
