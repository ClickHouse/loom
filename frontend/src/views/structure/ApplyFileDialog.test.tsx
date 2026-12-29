/**
 * Settings → Structure → More → Apply file: a file planned and shown in the review table, the
 * controls that plan it again, the apply and its failures, and at the org scope the reach
 * above the table and its confirm before the apply.
 */
import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  applyOntology,
  ORG_LAYER,
  type OntologyApplied,
  type OntologyPlan,
  type PlanRow,
  planOntology,
} from "../../api/structure";
import * as ConfirmDialog from "../../components/ConfirmDialog";
import { ApiError, LOST_CONNECTION } from "../../lib/errors";
import { wait } from "../../lib/wait";
import { axeViolations } from "../../test/axe";
import { ApplyFileDialog } from "./ApplyFileDialog";
import { appliedWords, planSummary } from "./ReviewTable";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  planOntology: vi.fn(),
  applyOntology: vi.fn(),
}));
vi.mock("../../lib/wait", () => ({ wait: vi.fn(() => Promise.resolve()) }));

const scope = { org: "acme", namespace: "billing" };
const ORG = { org: "acme", namespace: ORG_LAYER };
const DOCUMENT = "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    name: invoice\n";
const SHA = "a".repeat(64);

const row = (name: string, action: PlanRow["action"], extra: Partial<PlanRow> = {}): PlanRow => ({
  kind: "entity_type",
  name,
  action,
  sha256: SHA,
  ...extra,
});
const ADD = row("invoice", "add", { consequence: "Extraction offers it within a minute.", type_delta: 1 });
const CHANGE = row("customer", "change", {
  consequence: "Applies the file's usage notes.",
  by: "ann",
  at: "2026-05-01T12:00:00Z",
  fields: [{ field: "usage_notes", loom: null, file: "Excludes test accounts." }],
});
const CONFLICT = row("deal", "conflict", {
  cause: "changed_in_loom",
  by: "ann",
  at: "2026-05-01T12:00:00Z",
  consequence: "Choose Loom's or the file's description.",
  fields: [{ field: "description", base: "A", loom: "B", file: "C", conflict: true }],
});
const REFUSED = row("incident", "refused", {
  refusal: { reason: "alias_taken", field: "aliases", text: "Not applied: its alias outage is taken." },
});
const SAME = row("owns", "same");

function plan(rows: PlanRow[], extra: Partial<OntologyPlan> = {}): OntologyPlan {
  return {
    rows,
    totals: {},
    plan_sha256: SHA,
    expect: rows.filter((r) => r.action !== "same").map((r) => ({ kind: r.kind, name: r.name, sha256: r.sha256 })),
    types_accepted: 3,
    offered_per_input: 20,
    ...extra,
  };
}

function show(applyReason: string | null = null, at = scope) {
  const onApplied = vi.fn();
  const onClose = vi.fn();
  render(
    <>
      <ApplyFileDialog scope={at} applyReason={applyReason} onApplied={onApplied} onClose={onClose} />
      <ConfirmDialog.ConfirmViewport />
    </>,
  );
  return { onApplied, onClose };
}

// A plan with no answer, which ends as a fetch does when its signal aborts.
const stalled: typeof planOntology = (_at, _r, opts) =>
  new Promise((_answer, fail) => opts?.signal?.addEventListener("abort", () => fail(opts.signal?.reason)));

async function upload(name = "ontology.yaml", text = DOCUMENT) {
  const input = screen.getByLabelText("loom-ontology/1 file", { selector: "input" });
  await userEvent.upload(input, new File([text], name));
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe("ApplyFileDialog", () => {
  it("plans the uploaded file and lists the rows an apply changes, with the plan's counts", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD, CHANGE, SAME]));
    show();
    await upload();
    await screen.findByRole("table");
    expect(vi.mocked(planOntology).mock.calls[0]).toEqual([
      scope,
      { document: DOCUMENT, format: "yaml", base: undefined, mode: "create_update", prune: false, retarget: false },
      { signal: expect.any(AbortSignal) },
    ]);
    expect(screen.getByRole("status", { name: "" }).textContent).toBe("Add 1 · Change 1 · Refused 0 · 1 same.");
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows.map((r) => r.getAttribute("data-row"))).toEqual(["entity_type/invoice", "entity_type/customer"]);
    expect(within(rows[1]).getByText(/Loom: none/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply 2 changes" })).toBeInTheDocument();
    expect(await axeViolations(screen.getByRole("dialog"))).toEqual([]);
  });

  it("sends a JSON file as JSON and says nothing changes when every term matches", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([SAME]));
    show();
    await upload("ontology.json", "{}");
    await screen.findByText("Nothing to change: every term in the file matches billing.");
    expect(vi.mocked(planOntology).mock.calls[0][1].format).toBe("json");
    expect(screen.queryByRole("button", { name: /^Apply/ })).toBeNull();
  });

  // Fails if terms only Loom holds keep the table, empty under its default filter, in place
  // of the sentence that says the file changes nothing.
  it("says nothing changes when every term in the file matches and Loom holds others", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([SAME, row("legacy", "untouched"), row("old", "untouched")]));
    show();
    await upload();
    expect(await screen.findByText("Nothing to change: every term in the file matches billing.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Apply/ })).toBeNull();
  });

  it("holds Apply back until each conflict is resolved, then sends the choice and the plan's expect", async () => {
    const p = plan([CONFLICT, CHANGE]);
    vi.mocked(planOntology).mockResolvedValue(p);
    vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 2, skipped: [] } });
    const { onApplied, onClose } = show();
    await upload();
    const apply = await screen.findByRole("button", { name: "Apply 2 changes" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(apply);
    expect(applyOntology).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "1 conflict to resolve: show it" }));
    const group = screen.getByRole("radiogroup", { name: "deal: description" });
    expect(group).toHaveAccessibleDescription("Applies to every listed field.");
    await userEvent.click(within(group).getByRole("radio", { name: "Use the file's" }));
    await userEvent.click(apply);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const [, sent, expect_] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent.takeFile).toEqual([{ kind: "entity_type", name: "deal" }]);
    expect(sent.keepLoom).toEqual([]);
    expect(sent.onRefusal).toBe("stop");
    expect(expect_).toEqual(p.expect);
    expect(onApplied).toHaveBeenCalledWith("Applied 2 changes.");
  });

  // Fails when a footer's "show it" leaves the focus on the button: the conflict's choice,
  // or the refused row, which holds no control, takes it.
  it("moves the focus from each show-it button to the first row it shows", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([CONFLICT, REFUSED, CHANGE]));
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "1 conflict to resolve: show it" }));
    const group = screen.getByRole("radiogroup", { name: "deal: description" });
    await waitFor(() => expect(within(group).getByRole("radio", { name: "Keep Loom's" })).toHaveFocus());
    await userEvent.click(screen.getByRole("button", { name: "1 refused: show it" }));
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows.map((r) => r.getAttribute("data-row"))).toEqual(["entity_type/incident"]);
    await waitFor(() => expect(rows[0]).toHaveFocus());
  });

  // Fails when the row's selector holds the term's name unescaped, which a double quote in
  // the name makes invalid, so the focus stays where it was.
  it("focuses the row of a term whose name holds a double quote", async () => {
    const conflict = { ...CONFLICT, name: 'de"al' };
    vi.mocked(planOntology).mockResolvedValue(plan([conflict, { ...REFUSED, name: 'inci"dent' }, CHANGE]));
    const moved = { ...conflict, cause: "changed_since_preview", sha256: "b".repeat(64) };
    vi.mocked(applyOntology).mockRejectedValue(
      new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }),
    );
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "1 conflict to resolve: show it" }));
    const keepLoom = () =>
      within(screen.getByRole("radiogroup", { name: 'de"al: description' })).getByRole("radio", {
        name: "Keep Loom's",
      });
    await waitFor(() => expect(keepLoom()).toHaveFocus());
    await userEvent.click(screen.getByRole("radio", { name: "Use the file's" }));
    await userEvent.click(screen.getByRole("button", { name: "1 refused: show it" }));
    await waitFor(() => expect(screen.getAllByRole("row")[1]).toHaveFocus());
    // an apply refused for the term changed since the preview focuses its conflict again
    await userEvent.click(screen.getByRole("button", { name: "Skip refused and apply" }));
    expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
    await waitFor(() => expect(keepLoom()).toHaveFocus());
  });

  it("names a conflict's fields and, for a term with no author, someone as who changed it", async () => {
    const fields = [
      { field: "description", base: "A", loom: "B", file: "C", conflict: true },
      { field: "aliases", base: [], loom: ["x"], file: ["y"], conflict: true },
      { field: "usage_notes", loom: "n", file: "m" },
    ];
    const conflict = row("deal", "conflict", { cause: "changed_in_loom", at: "2026-05-01T12:00:00Z", fields });
    vi.mocked(planOntology).mockResolvedValue(plan([conflict]));
    show();
    await upload();
    expect(
      await screen.findByText(/^description and aliases changed in Loom by someone .+, and this file changes it too$/),
    ).toBeInTheDocument();
    expect(screen.getByRole("radiogroup", { name: "deal: description and aliases" })).toBeInTheDocument();
  });

  it("keeps Loom's values of a change with no base when asked", async () => {
    const p = plan([CHANGE, ADD]);
    vi.mocked(planOntology).mockResolvedValue(p);
    vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 1, skipped: [] } });
    const { onClose } = show();
    await upload();
    expect(await screen.findByText(/Last changed in Loom by ann/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox", { name: "Keep Loom's customer" }));
    await userEvent.click(screen.getByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(vi.mocked(applyOntology).mock.calls[0][1].keepLoom).toEqual([{ kind: "entity_type", name: "customer" }]);
  });

  it("skips refused terms only when asked, and says which", async () => {
    const p = plan([REFUSED, ADD]);
    vi.mocked(planOntology).mockResolvedValue(p);
    const skipped = { kind: "entity_type" as const, name: "incident" };
    vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 1, skipped: [skipped] } });
    const { onApplied } = show();
    await upload();
    expect(await screen.findByRole("button", { name: "1 refused: show it" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply 1 change" })).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(screen.getByRole("button", { name: "Skip refused and apply" }));
    await waitFor(() => expect(onApplied).toHaveBeenCalledWith("Applied 1; skipped 1 refused: incident."));
    expect(vi.mocked(applyOntology).mock.calls[0][1].onRefusal).toBe("skip");
  });

  // Fails when Skip refused is offered over a plan whose only rows to review are refused:
  // skipping them applies nothing, and at the org scope the reach plan of that apply, which
  // writes nothing, plans the same table again at every press.
  it.each([
    ["a namespace", scope],
    ["the org", ORG],
  ])("offers neither Apply nor Skip refused in %s when every row to review is refused", async (_where, at) => {
    vi.mocked(planOntology).mockResolvedValue(plan([REFUSED, SAME]));
    show(null, at);
    await upload();
    expect(await screen.findByRole("button", { name: "1 refused: show it" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Skip refused and apply" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Apply/ })).toBeNull();
  });

  it("shows the first-types line and warns when accepted types pass what extraction offers", async () => {
    const types = Array.from({ length: 18 }, (_, i) => row(`t${i}`, "add", { type_delta: 1 }));
    vi.mocked(planOntology).mockResolvedValue(
      plan(types, { types_accepted: 3, first_types: "billing has no entity types yet." }),
    );
    show();
    await upload();
    expect(await screen.findByText("billing has no entity types yet.")).toBeInTheDocument();
    expect(
      screen.getByText(
        "After this, billing accepts 21 types; extraction offers 20 per input, those the input names first.",
      ),
    ).toBeInTheDocument();
  });

  it("leaves a refused new type out of the first-types line and the types count", async () => {
    const refusedType = { ...REFUSED, type_delta: 1 };
    const types = Array.from({ length: 17 }, (_, i) => row(`t${i}`, "add", { type_delta: 1 }));
    vi.mocked(planOntology).mockResolvedValue(plan([refusedType], { types_accepted: 0, first_types: "First." }));
    show();
    await upload();
    await screen.findByRole("table");
    expect(screen.queryByText("First.")).toBeNull();
    cleanup();
    vi.mocked(planOntology).mockResolvedValue(plan([...types, refusedType], { types_accepted: 3 }));
    show();
    await upload();
    await screen.findByRole("table");
    // 3 + 17 is what extraction offers: the refused 21st is never written
    expect(screen.queryByText(/After this, billing accepts/)).toBeNull();
  });

  it("shows a document fault at its line in the uploaded text", async () => {
    const text = "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    name: true\n";
    vi.mocked(planOntology).mockRejectedValue(
      new ApiError({
        status: 422,
        message: "Not applied: line 4: name must be a name, got a boolean",
        detail: { reason: "document_invalid", line: 4 },
      }),
    );
    show();
    await upload("ontology.yaml", text);
    expect(await screen.findByText("Not applied: line 4: name must be a name, got a boolean")).toBeInTheDocument();
    const lines = screen.getByRole("list", { name: "ontology.yaml" });
    const marked = within(lines)
      .getAllByRole("listitem")
      .find((li) => li.getAttribute("aria-current") === "location");
    expect(marked?.id).toBe("source-line-4");
    expect(marked?.textContent).toContain("name: true");
  });

  it("shows a fault in the earlier version at its line in that version's text", async () => {
    const base = "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    colour: red\n";
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          message: "Not applied: the base, line 4: colour is not a key of a term",
          detail: { reason: "document_invalid", line: 4, document: "base" },
        }),
      );
    show();
    await upload();
    await screen.findByRole("table");
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File([base], "base.yaml"));
    expect(await screen.findByText("Not applied: the base, line 4: colour is not a key of a term")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "ontology.yaml" })).toBeNull();
    const marked = within(screen.getByRole("list", { name: "base.yaml" }))
      .getAllByRole("listitem")
      .find((li) => li.getAttribute("aria-current") === "location");
    expect(marked?.textContent).toContain("colour: red");
  });

  it("drops the earlier version when the file is picked again in the other format", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File([DOCUMENT], "base.yaml"));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("button", { name: "Compared with base.yaml" })).toBeInTheDocument();
    await upload("ontology.yml", DOCUMENT);
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    expect(vi.mocked(planOntology).mock.calls[2][1]).toMatchObject({ format: "yaml", base: DOCUMENT });
    await upload("ontology.json", "{}");
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(4));
    expect(vi.mocked(planOntology).mock.calls[3][1]).toMatchObject({ format: "json", base: undefined });
    expect(screen.getByRole("button", { name: "Compare with an earlier version of the file" })).toBeInTheDocument();
  });

  // Fails when a plan that lost its connection shows the browser's words, or says a write
  // may have landed though only a plan ran.
  it("words a plan that lost its connection as a read that changed nothing", async () => {
    vi.mocked(planOntology).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    show();
    await upload();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not check the file.");
    expect(alert).toHaveTextContent("Lost connection to Loom.");
    expect(alert).not.toHaveTextContent(/Failed to fetch|may/);
  });

  it("tries a busy plan once more after the server's wait, then says so", async () => {
    const busy = new ApiError({ status: 429, code: "RATE_LIMITED", detail: { retry_after_s: 3 } });
    vi.mocked(planOntology)
      .mockRejectedValueOnce(busy)
      .mockResolvedValueOnce(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    expect(planOntology).toHaveBeenCalledTimes(2);
    cleanup();
    vi.mocked(planOntology).mockReset().mockRejectedValue(busy);
    show();
    await upload();
    expect(await screen.findByText("Too many file checks in billing right now; try again in 3 s")).toBeInTheDocument();
    expect(planOntology).toHaveBeenCalledTimes(2);
  });

  // Fails when a busy plan's second try runs after a change made during its wait: it takes
  // the table and the controls back to the request before that change, and Apply drops it.
  it("drops a busy plan's second try when Prune is ticked during the wait", async () => {
    const busy = new ApiError({ status: 429, code: "RATE_LIMITED", detail: { retry_after_s: 3 } });
    let resume: () => void = () => {};
    let pruned: (p: OntologyPlan) => void = () => {};
    vi.mocked(wait).mockReturnValueOnce(new Promise((resolve) => (resume = resolve)));
    vi.mocked(planOntology)
      .mockRejectedValueOnce(busy)
      .mockReturnValueOnce(new Promise((resolve) => (pruned = resolve)))
      .mockResolvedValue(plan([ADD]));
    vi.mocked(applyOntology).mockResolvedValue({ ...plan([ADD]), applied: { written: 1, skipped: [] } });
    show();
    await upload();
    await screen.findByText("Too many file checks in billing right now; trying again in 3 s.");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    await act(async () => pruned(plan([ADD])));
    await act(async () => resume());
    expect(planOntology).toHaveBeenCalledTimes(2);
    expect(vi.mocked(planOntology).mock.calls[1][1].prune).toBe(true);
    expect(prune).toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalled());
    expect(vi.mocked(applyOntology).mock.calls[0][1].prune).toBe(true);
  });

  it("sends a lease-busy apply once more after 1 s, then says another save holds the vocabulary", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    const busy = new ApiError({ status: 503, code: "OVERLOADED", detail: {} });
    vi.mocked(applyOntology).mockRejectedValue(busy);
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    expect(
      await screen.findByText(
        "Another change to billing's vocabulary is being saved; try again shortly. Nothing was changed.",
      ),
    ).toBeInTheDocument();
    expect(applyOntology).toHaveBeenCalledTimes(2);
  });

  it("clears Prune when Mode turns to create only, which never retires a term", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
    await userEvent.click(screen.getByRole("radio", { name: "Create only: never change a term Loom holds" }));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    expect(vi.mocked(planOntology).mock.calls[2][1]).toMatchObject({ mode: "create_only", prune: false });
    expect(prune).not.toBeChecked();
  });

  it("re-renders the rows of a term changed after the preview and focuses its conflict", async () => {
    const p = plan([CHANGE]);
    vi.mocked(planOntology).mockResolvedValue(p);
    const moved = { ...CHANGE, action: "conflict" as const, cause: "changed_since_preview" };
    vi.mocked(applyOntology).mockRejectedValue(
      new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }),
    );
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
    expect(screen.getByText(/Changed in Loom by ann .*, after this preview/)).toBeInTheDocument();
    expect(screen.getByRole("radiogroup", { name: "customer: usage_notes" })).toBeInTheDocument();
  });

  it("drops the moved terms' sentence once a new plan or a new apply replaces the refused one", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([CHANGE]));
    const moved = { ...CHANGE, action: "conflict" as const, cause: "changed_since_preview" };
    vi.mocked(applyOntology)
      .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }))
      .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }))
      .mockRejectedValueOnce(new ApiError({ status: 500, detail: {} }));
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("radio", { name: "Create only: never change a term Loom holds" }));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText(/changed in Loom after this preview/)).not.toBeInTheDocument());
    // refused again, then an apply that fails another way says nothing of moved terms
    await userEvent.click(screen.getByRole("radio", { name: "Create and update" }));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
    await userEvent.click(
      within(screen.getByRole("radiogroup", { name: "customer: usage_notes" })).getByRole("radio", {
        name: "Use the file's",
      }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalledTimes(3));
    expect(screen.queryByText(/changed in Loom after this preview/)).not.toBeInTheDocument();
  });

  // Fails when a re-plan that fails drops the moved terms' sentence though the table, and the
  // `expect` Apply sends, still hold the plan with those terms, or when a sentence of the
  // status line runs on into the next, which a screen reader then reads as one.
  it("keeps the moved terms' sentence when the plan that would replace the refused one fails", async () => {
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([CHANGE]))
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL" }));
    const moved = { ...CHANGE, action: "conflict" as const, cause: "changed_since_preview" };
    vi.mocked(applyOntology).mockRejectedValue(
      new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }),
    );
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    await screen.findByText(/1 term changed in Loom after this preview/);
    await userEvent.click(screen.getByRole("radio", { name: "Create only: never change a term Loom holds" }));
    await screen.findByRole("button", { name: "Retry" });
    // The table holds the refused plan, with the moved term as a conflict.
    const refused = planSummary(plan([moved]));
    expect(screen.getByRole("status", { name: "" }).textContent).toBe(
      `${refused} The options are back to those of this preview. 1 term changed in Loom after this preview.`,
    );
  });

  it("keeps every row through a refusal and applies a moved term as chosen, with Loom's digest of it now", async () => {
    const p = plan([CHANGE, ADD]);
    vi.mocked(planOntology).mockResolvedValue(p);
    const now = "b".repeat(64);
    const moved = { ...CHANGE, action: "conflict" as const, cause: "changed_since_preview", sha256: now };
    vi.mocked(applyOntology)
      .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }))
      .mockResolvedValueOnce({ ...p, applied: { written: 2, skipped: [] } });
    const { onClose } = show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 2 changes" }));
    const group = await screen.findByRole("radiogroup", { name: "customer: usage_notes" });
    // invoice, which the refusal did not name, is still written
    const apply = screen.getByRole("button", { name: "Apply 2 changes" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(within(group).getByRole("radio", { name: "Use the file's" }));
    await userEvent.click(apply);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[1];
    expect(sent.takeFile).toEqual([{ kind: "entity_type", name: "customer" }]);
    expect(expected).toEqual([
      { kind: "entity_type", name: "invoice", sha256: SHA },
      { kind: "entity_type", name: "customer", sha256: now },
    ]);
  });

  // Fails if an apply refused for a term the preview passed shows the server's words and
  // leaves the preview's rows, so Apply meets the same refusal again.
  it("puts a term refused only when applied into the table, to be shown or skipped", async () => {
    const p = plan([ADD, CHANGE]);
    vi.mocked(planOntology).mockResolvedValue(p);
    const refused = row("invoice", "refused", {
      refusal: { reason: "alias_taken", field: "aliases", text: "Not applied: its alias bill is taken." },
    });
    vi.mocked(applyOntology)
      .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [refused] } }))
      .mockResolvedValueOnce({ ...p, applied: { written: 1, skipped: [{ kind: "entity_type", name: "invoice" }] } });
    const { onClose } = show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 2 changes" }));
    await userEvent.click(await screen.findByRole("button", { name: "1 refused: show it" }));
    expect(screen.getByText("Not applied: its alias bill is taken.")).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "" }).textContent).toContain("Change 1 · Refused 1");
    expect(screen.queryByText(/changed in Loom after this preview/)).toBeNull();
    expect(screen.queryByText("Could not apply the file.")).toBeNull();
    expect(screen.getByRole("button", { name: "Apply 1 change" })).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(screen.getByRole("button", { name: "Skip refused and apply" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(vi.mocked(applyOntology).mock.calls[1][1].onRefusal).toBe("skip");
  });

  it("asks again for a conflict chosen before its term changed in Loom", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([CONFLICT]));
    const moved = { ...CONFLICT, cause: "changed_since_preview", sha256: "b".repeat(64) };
    vi.mocked(applyOntology).mockRejectedValue(
      new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }),
    );
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "1 conflict to resolve: show it" }));
    const file = screen.getByRole("radio", { name: "Use the file's" });
    await userEvent.click(file);
    await userEvent.click(screen.getByRole("button", { name: "Apply 1 change" }));
    expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Use the file's" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Apply 1 change" })).toHaveAttribute("aria-disabled", "true");
  });

  it("refuses an earlier version past 2 MiB in its own words, before another plan", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File(["#".repeat(2 * 1024 * 1024 + 1)], "base.yaml"));
    expect(
      await screen.findByText(
        "base.yaml is 2.1 MiB; the limit is 2 MiB. Pick an earlier version that holds only the terms the file holds.",
      ),
    ).toBeInTheDocument();
    expect(planOntology).toHaveBeenCalledTimes(1);
  });

  it("refuses an earlier version in another format than the file, before any plan", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    expect(input).toHaveAttribute("accept", ".yaml,.yml,application/yaml,text/yaml");
    // a picker that lists every file still lets one of the other format through
    await userEvent.setup({ applyAccept: false }).upload(input, new File(["{}"], "base.json"));
    expect(
      await screen.findByText("base.json is JSON, and the file is YAML: pick the earlier version in YAML."),
    ).toBeInTheDocument();
    expect(planOntology).toHaveBeenCalledTimes(1);
  });

  it("refuses a file past 2 MiB before any plan, its size rounded up", async () => {
    show();
    await upload("ontology.yaml", "#".repeat(2 * 1024 * 1024 + 1));
    // one byte past the limit never reads as the limit
    expect(
      await screen.findByText(
        "ontology.yaml is 2.1 MiB; the limit is 2 MiB. Split it into parts and apply each without retiring terms not in the file, or each with its own earlier version.",
      ),
    ).toBeInTheDocument();
    expect(planOntology).not.toHaveBeenCalled();
  });

  // Fails when a picked earlier version refused for its size puts the controls back to the
  // plan in the table while a later plan runs, as a failed plan does, so Prune reads unticked
  // over the plan that sends it, or offers a Retry that plans no pick.
  it("keeps the controls on the running plan when an earlier version is refused for its size", async () => {
    let pruned: (p: OntologyPlan) => void = () => {};
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockReturnValueOnce(new Promise((resolve) => (pruned = resolve)));
    show();
    await upload();
    await screen.findByRole("table");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File(["#".repeat(2 * 1024 * 1024 + 1)], "base.yaml"));
    const refusal = await screen.findByText(/^base\.yaml is 2\.1 MiB/);
    expect(prune).toBeChecked();
    expect(screen.queryByText(/The options are back/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    await act(async () => pruned(plan([ADD])));
    expect(prune).toBeChecked();
    expect(refusal).toBeInTheDocument();
  });

  it("lets a viewer preview, with Apply unavailable and why", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show("Needs admin on billing. An admin of it can grant that.");
    await upload();
    const apply = await screen.findByRole("button", { name: "Apply 1 change" });
    await userEvent.click(apply);
    expect(applyOntology).not.toHaveBeenCalled();
  });

  it("asks before a prune retires terms, and unticks it on cancel", async () => {
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(plan([ADD, row("deal", "retire")]))
      .mockResolvedValueOnce(plan([ADD]));
    const confirm = vi.spyOn(await import("../../components/ConfirmDialog"), "confirmAction").mockResolvedValue(false);
    show();
    await upload();
    await screen.findByRole("table");
    await userEvent.click(screen.getByRole("checkbox", { name: "Also retire terms not in the file" }));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    expect(confirm.mock.calls[0][0].title).toBe("Retire 1 term not in the file?");
    expect(confirm.mock.calls[0][0].message).toContain("With no earlier version to compare with");
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    expect(vi.mocked(planOntology).mock.calls[1][1].prune).toBe(true);
    expect(vi.mocked(planOntology).mock.calls[2][1].prune).toBe(false);
  });

  // Fails when a file or an earlier version picked after the prune confirm retires more
  // terms than the person agreed to without asking, or when a no there leaves Prune ticked.
  it("asks the count again when a re-plan with Prune ticked retires more, and unticks Prune on a no", async () => {
    const retire = (name: string) => row(name, "retire");
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(plan([ADD, retire("deal")]))
      .mockResolvedValueOnce(plan([ADD, retire("deal")]))
      .mockResolvedValueOnce(plan([ADD, retire("deal"), retire("old")]))
      .mockResolvedValueOnce(plan([ADD]));
    const confirm = vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValueOnce(true).mockResolvedValueOnce(false);
    show();
    await upload();
    await screen.findByRole("table");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    // an earlier version that retires as many asks nothing
    const base = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(base, new File([DOCUMENT], "base.yaml"));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(prune).toBeChecked();
    // another file that retires one more asks again, and a no unticks Prune
    await upload("next.yaml");
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(5));
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(confirm.mock.calls[1][0].title).toBe("Retire 2 terms not in the file?");
    expect(confirm.mock.calls[1][0].message).toContain("Only terms the earlier version held are retired");
    expect(vi.mocked(planOntology).mock.calls[3][1]).toMatchObject({ prune: true, base: DOCUMENT });
    expect(vi.mocked(planOntology).mock.calls[4][1]).toMatchObject({ prune: false, base: DOCUMENT });
    expect(prune).not.toBeChecked();
    expect(screen.queryByText("old")).toBeNull();
  });

  // Fails when Apply turns idle while the plan a no to Prune starts still runs, as it would
  // if the plan that asked ended the hold before the plan it started.
  it("keeps Apply busy through the plan a no to Prune starts", async () => {
    let unpruned: (plan: OntologyPlan) => void = () => {};
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(plan([ADD, row("deal", "retire")]))
      .mockReturnValueOnce(new Promise((resolve) => (unpruned = resolve)));
    vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(false);
    show();
    await upload();
    await screen.findByRole("table");
    await userEvent.click(screen.getByRole("checkbox", { name: "Also retire terms not in the file" }));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    // The table keeps the plan before the refused one.
    const apply = screen.getByRole("button", { name: "Apply 1 change" });
    expect(apply).toHaveAttribute("aria-busy", "true");
    await act(async () => unpruned(plan([ADD])));
    expect(apply).not.toHaveAttribute("aria-busy");
  });

  // Fails when a plan without Prune that fails leaves Prune unticked over a table that still
  // retires its terms, so Apply retires what the checkbox says it will not.
  it("ticks Prune again and applies the plan shown when the plan without Prune fails", async () => {
    const pruned = plan([ADD, row("deal", "retire")]);
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(pruned)
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL" }));
    vi.mocked(applyOntology).mockResolvedValue({ ...pruned, applied: { written: 2, skipped: [] } });
    const confirm = vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
    show();
    await upload();
    await screen.findByRole("table");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    await screen.findByText("deal");
    await userEvent.click(prune);
    expect(await screen.findByText("Could not check the file.")).toBeInTheDocument();
    expect(prune).toBeChecked();
    expect(screen.getByRole("status", { name: "" }).textContent).toBe(
      `${planSummary(pruned)} The options are back to those of this preview.`,
    );
    await userEvent.click(screen.getByRole("button", { name: "Apply 2 changes" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalled());
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent.prune).toBe(true);
    expect(expected).toEqual(pruned.expect);
    expect(confirm).toHaveBeenCalledTimes(1);
  });

  // Fails when Create only stays picked over the plan made with Create and update after its
  // plan failed, so Apply changes terms Loom holds though Mode says it never does, or when
  // Retry plans the controls on screen rather than the change that failed.
  it("puts Mode back when its plan fails, and Retry plans that change again", async () => {
    const p = plan([ADD, CHANGE]);
    const failed = new ApiError({ status: 500, code: "INTERNAL" });
    vi.mocked(planOntology).mockResolvedValueOnce(p).mockRejectedValueOnce(failed).mockRejectedValueOnce(failed);
    vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 2, skipped: [] } });
    show();
    await upload();
    await screen.findByRole("table");
    await userEvent.click(screen.getByRole("radio", { name: "Create only: never change a term Loom holds" }));
    expect(await screen.findByText("Could not check the file.")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Create and update" })).toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    expect(vi.mocked(planOntology).mock.calls[2][1].mode).toBe("create_only");
    await screen.findByText("Could not check the file.");
    expect(screen.getByRole("radio", { name: "Create and update" })).toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: "Apply 2 changes" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalled());
    expect(vi.mocked(applyOntology).mock.calls[0][1].mode).toBe("create_update");
  });

  // Fails when a failed plan drops the sentence of the plan still shown, or the sentence that
  // follows it names a table and an Apply that a plan which changes nothing does not draw.
  it("keeps the sentence of a plan that changes nothing when a later plan fails", async () => {
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([SAME]))
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL" }));
    show();
    await upload();
    await screen.findByText("Nothing to change: every term in the file matches billing.");
    await userEvent.click(screen.getByRole("radio", { name: "Create only: never change a term Loom holds" }));
    expect(await screen.findByText("Could not check the file.")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Create and update" })).toBeChecked();
    expect(screen.getByRole("status", { name: "" })).toHaveTextContent(
      "Nothing to change: every term in the file matches billing. The options are back to those of this preview.",
    );
  });

  // Fails when an earlier plan's answer that lands after a later plan was asked for is asked
  // about or shown, so its retire count stands for the later plan's, or when a no to the
  // latest plan's count plans an earlier request, which drops the earlier version picked
  // after it.
  it("asks the prune count of the latest plan only, and a no plans the controls on screen", async () => {
    let earlier: (p: OntologyPlan) => void = () => {};
    let latest: (p: OntologyPlan) => void = () => {};
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockReturnValueOnce(new Promise((resolve) => (earlier = resolve)))
      .mockReturnValueOnce(new Promise((resolve) => (latest = resolve)))
      .mockResolvedValueOnce(plan([ADD]));
    const confirm = vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(false);
    show();
    await upload();
    await screen.findByRole("table");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File([DOCUMENT], "base.yaml"));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    await act(async () => earlier(plan([ADD, row("deal", "retire"), row("old", "retire")])));
    expect(confirm).not.toHaveBeenCalled();
    expect(screen.queryByText("old")).toBeNull();
    await act(async () => latest(plan([ADD, row("deal", "retire")])));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(4));
    expect(confirm.mock.calls.map(([c]) => c.title)).toEqual(["Retire 1 term not in the file?"]);
    expect(vi.mocked(planOntology).mock.calls[3][1]).toMatchObject({ prune: false, base: DOCUMENT });
    expect(prune).not.toBeChecked();
  });

  // Fails when the prune confirm of an earlier plan, which closes as the later plan is asked,
  // takes the later plan's Retire rows from behind its question.
  it("lists the latest plan's Retire rows behind its prune confirm when it replaces an earlier one", async () => {
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(plan([ADD, row("deal", "retire")]))
      .mockResolvedValueOnce(plan([ADD, row("deal", "retire"), row("old", "retire")]));
    show();
    await upload();
    await screen.findByRole("table");
    await userEvent.click(screen.getByRole("checkbox", { name: "Also retire terms not in the file" }));
    await screen.findByRole("dialog", { name: "Retire 1 term not in the file?" });
    // A file picker opened before that plan answered picks under its confirm.
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    fireEvent.change(input, { target: { files: [new File([DOCUMENT], "base.yaml")] } });
    await screen.findByRole("dialog", { name: "Retire 2 terms not in the file?" });
    await act(async () => {});
    const listed = screen
      .getAllByRole("row", { hidden: true })
      .slice(1)
      .map((r) => r.getAttribute("data-row"));
    expect(listed).toEqual(["entity_type/deal", "entity_type/old"]);
  });

  // Fails when an earlier plan's prune confirm stays open after a later plan is asked, so a
  // later plan shown with no question of its own sits behind the earlier plan's Retire rows,
  // and a Cancel there, dropped as stale, leaves Prune ticked.
  it("closes an earlier plan's prune confirm as a later plan is asked, and shows that plan", async () => {
    let compared: (p: OntologyPlan) => void = () => {};
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(plan([ADD, row("deal", "retire")]))
      .mockReturnValueOnce(new Promise((resolve) => (compared = resolve)));
    show();
    await upload();
    await screen.findByRole("table");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    await screen.findByRole("dialog", { name: "Retire 1 term not in the file?" });
    // A file picker opened before that plan answered picks under its confirm.
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    fireEvent.change(input, { target: { files: [new File([DOCUMENT], "base.yaml")] } });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: /^Retire/ })).toBeNull());
    // While the later plan runs, the table keeps the plan shown before the question.
    expect(screen.getByRole("button", { name: "Apply 1 change" })).toHaveAttribute("aria-busy", "true");
    const later = plan([ADD, CHANGE]);
    await act(async () => compared(later));
    const listed = screen
      .getAllByRole("row")
      .slice(1)
      .map((r) => r.getAttribute("data-row"));
    expect(listed).toEqual(["entity_type/invoice", "entity_type/customer"]);
    expect(screen.getByRole("status", { name: "" })).toHaveTextContent(planSummary(later));
    expect(screen.getByRole("button", { name: "Apply 2 changes" })).not.toHaveAttribute("aria-busy");
    expect(prune).toBeChecked();
    expect(vi.mocked(planOntology).mock.calls[2][1]).toMatchObject({ prune: true, base: DOCUMENT });
    expect(planOntology).toHaveBeenCalledTimes(3);
  });

  // Fails when an earlier plan's answer that lands last replaces the table and the request
  // Apply sends, though the controls show the change made after it.
  it("keeps the latest plan when an earlier one answers last", async () => {
    let earlier: (p: OntologyPlan) => void = () => {};
    let latest: (p: OntologyPlan) => void = () => {};
    const compared = plan([ADD, { ...CHANGE, action: "kept" }]);
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD, CHANGE]))
      .mockReturnValueOnce(new Promise((resolve) => (earlier = resolve)))
      .mockReturnValueOnce(new Promise((resolve) => (latest = resolve)));
    vi.mocked(applyOntology).mockResolvedValue({ ...compared, applied: { written: 1, skipped: [] } });
    show();
    await upload();
    await screen.findByRole("table");
    await userEvent.click(screen.getByRole("radio", { name: "Create only: never change a term Loom holds" }));
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File([DOCUMENT], "base.yaml"));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    await act(async () => latest(compared));
    await act(async () => earlier(plan([ADD, CHANGE])));
    expect(screen.getByRole("button", { name: "Compared with base.yaml" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalled());
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent).toMatchObject({ mode: "create_only", base: DOCUMENT });
    expect(expected).toEqual(compared.expect);
  });

  // Fails when a plan that a later change replaces, or that is running as the dialog closes,
  // keeps its request open: the browser keeps sending a document of up to 2 MiB and waits for
  // an answer the dialog drops.
  it("cancels the request of a plan a later change replaces, and of the latest one as the dialog goes", async () => {
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockImplementationOnce(stalled)
      .mockImplementationOnce(stalled);
    const dialog = (open: boolean) => (
      <>{open && <ApplyFileDialog scope={scope} applyReason={null} onApplied={vi.fn()} onClose={vi.fn()} />}</>
    );
    const { rerender } = render(dialog(true));
    await upload();
    await screen.findByRole("table");
    await userEvent.click(screen.getByRole("radio", { name: "Create only: never change a term Loom holds" }));
    await userEvent.click(screen.getByRole("radio", { name: "Create and update" }));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    const signal = (call: number) => vi.mocked(planOntology).mock.calls[call][2]?.signal;
    expect(signal(1)?.aborted).toBe(true);
    expect(signal(2)?.aborted).toBe(false);
    // The cancelled plan's failure is dropped: the latest plan still runs.
    expect(screen.queryByText("Could not check the file.")).toBeNull();
    rerender(dialog(false));
    expect(signal(2)?.aborted).toBe(true);
  });

  // Fails when a plan's request carries only the dialog's own signal, which drops the 60 s
  // bound every read ends in, so a stalled server leaves the dialog on "Checking …". jsdom
  // runs `AbortSignal.timeout` on its window's clock, which fake timers do not reach, so the
  // bound is stubbed.
  it("ends a plan that stalls after 60 s and says the file could not be checked", async () => {
    vi.mocked(planOntology).mockImplementation(stalled);
    const deadline = new AbortController();
    const timeout = vi.spyOn(AbortSignal, "timeout").mockReturnValue(deadline.signal);
    show();
    await upload();
    await waitFor(() => expect(planOntology).toHaveBeenCalled());
    expect(timeout).toHaveBeenCalledWith(60_000);
    const status = screen.getByRole("status", { name: "" });
    expect(status.textContent).toBe("Checking ontology.yaml…");
    act(() => deadline.abort(new DOMException("signal timed out", "TimeoutError")));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not check the file.");
    expect(alert).toHaveTextContent("Loom didn't answer in time.");
    expect(status.textContent).toBe("");
  });

  // Fails when the prune count is asked over a table whose Retire rows sort below the rows
  // in view, or past the first 100, so the question counts terms the person cannot see, when
  // the confirm names none of them for a screen reader, which cannot reach the table behind
  // it, or when Apply can be pressed before they answer.
  it("lists the Retire rows behind the prune confirm, names the first five in it, and holds Apply until it is answered", async () => {
    const changed = Array.from({ length: 30 }, (_, i) => row(`c${String(i).padStart(2, "0")}`, "change"));
    const retired = Array.from({ length: 7 }, (_, i) => row(`old${i}`, "retire"));
    const pruned = plan([ADD, ...changed, ...retired]);
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD, ...changed]))
      .mockResolvedValueOnce(pruned);
    vi.mocked(applyOntology).mockResolvedValue({ ...pruned, applied: { written: 38, skipped: [] } });
    show();
    await upload();
    await screen.findByRole("table");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    const confirm = await screen.findByRole("dialog", { name: "Retire 7 terms not in the file?" });
    expect(confirm).toHaveAccessibleDescription(
      "Retires old0, old1, old2, old3, old4 and 2 more. With no earlier version to compare with, every term not in the file is retired, terms added in Loom included.",
    );
    const listed = () =>
      screen
        .getAllByRole("row", { hidden: true })
        .slice(1)
        .map((r) => r.getAttribute("data-row"));
    expect(listed()).toEqual(retired.map((r) => `entity_type/${r.name}`));
    const apply = screen.getByRole("button", { name: "Apply 38 changes", hidden: true });
    expect(apply).toHaveAttribute("aria-busy", "true");
    await userEvent.click(within(confirm).getByRole("button", { name: "Retire them" }));
    await waitFor(() => expect(apply).not.toHaveAttribute("aria-busy"));
    // The answer puts back the rows the table listed before.
    expect(listed()).toHaveLength(38);
    expect(prune).toBeChecked();
    await userEvent.click(apply);
    await waitFor(() => expect(applyOntology).toHaveBeenCalled());
    expect(vi.mocked(applyOntology).mock.calls[0][1].prune).toBe(true);
  });

  // Fails when the prune confirm stays open over the page that replaced the dialog, or the
  // dialog plans again once it has gone.
  it("closes the prune confirm once the dialog has gone", async () => {
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(plan([ADD, row("deal", "retire")]));
    const dialog = (open: boolean) => (
      <>
        {open && <ApplyFileDialog scope={scope} applyReason={null} onApplied={vi.fn()} onClose={vi.fn()} />}
        <ConfirmDialog.ConfirmViewport />
      </>
    );
    const { rerender } = render(dialog(true));
    await upload();
    await screen.findByRole("table");
    await userEvent.click(screen.getByRole("checkbox", { name: "Also retire terms not in the file" }));
    await screen.findByRole("dialog", { name: "Retire 1 term not in the file?" });
    rerender(dialog(false));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(planOntology).toHaveBeenCalledTimes(2);
  });

  // Fails when a file whose read ends after the dialog went is still planned, whose prune
  // confirm could then open over the page that replaced the dialog.
  it("plans no file whose read ends after the dialog has gone", async () => {
    const file = new File([DOCUMENT], "ontology.yaml");
    let read: (text: string) => void = () => {};
    file.text = () => new Promise((resolve) => (read = resolve));
    const dialog = (open: boolean) => (
      <>{open && <ApplyFileDialog scope={scope} applyReason={null} onApplied={vi.fn()} onClose={vi.fn()} />}</>
    );
    const { rerender } = render(dialog(true));
    fireEvent.change(screen.getByLabelText("loom-ontology/1 file", { selector: "input" }), {
      target: { files: [file] },
    });
    rerender(dialog(false));
    await act(async () => read(DOCUMENT));
    expect(planOntology).not.toHaveBeenCalled();
  });

  // Fails when a picked earlier version cannot be dropped, when Remove leaves it in the next
  // plan or leaves the focus on the page as its button goes, or when a prune without it
  // retires more terms unasked.
  it("removes a picked earlier version and plans without it, asking again when a prune then retires more", async () => {
    let replanned: (p: OntologyPlan) => void = () => {};
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(plan([ADD, row("deal", "retire")]))
      .mockReturnValueOnce(new Promise((resolve) => (replanned = resolve)));
    const confirm = vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
    show();
    await upload();
    await screen.findByRole("table");
    expect(screen.queryByRole("button", { name: /^Remove/ })).toBeNull();
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File([DOCUMENT], "base.yaml"));
    const remove = await screen.findByRole("button", { name: "Remove the earlier version base.yaml" });
    expect(remove).toHaveTextContent(/^Remove$/);
    await userEvent.click(screen.getByRole("checkbox", { name: "Also retire terms not in the file" }));
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    await userEvent.click(remove);
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(4));
    expect(vi.mocked(planOntology).mock.calls[3][1]).toMatchObject({
      document: DOCUMENT,
      base: undefined,
      prune: true,
    });
    // While that plan runs: once it answers, the summary takes the focus.
    expect(screen.getByRole("button", { name: "Compare with an earlier version of the file" })).toHaveFocus();
    expect(screen.queryByRole("button", { name: /^Remove/ })).toBeNull();
    await act(async () => replanned(plan([ADD, row("deal", "retire"), row("old", "retire")])));
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(2));
    expect(confirm.mock.calls[1][0].title).toBe("Retire 2 terms not in the file?");
    expect(confirm.mock.calls[1][0].message).toContain("With no earlier version to compare with");
  });

  // Fails when Apply, after a re-plan that failed, sends the controls' new values with the
  // `expect` of the plan the table still shows, which drops Loom's side of a term the
  // earlier version merged, when the table then offers Keep Loom's, which a plan with a base
  // does not, or when the picker says no earlier version is compared while Apply sends one.
  it("sends the plan the table shows when the plan without the earlier version fails", async () => {
    const base = "format: loom-ontology/1\nterms: []\n";
    const compared = plan([ADD, CHANGE]);
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(compared)
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL" }));
    vi.mocked(applyOntology).mockResolvedValue({ ...compared, applied: { written: 2, skipped: [] } });
    show();
    await upload();
    await screen.findByRole("table");
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File([base], "base.yaml"));
    await userEvent.click(await screen.findByRole("button", { name: "Remove the earlier version base.yaml" }));
    expect(await screen.findByText("Could not check the file.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Compared with base.yaml" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove the earlier version base.yaml" })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "Keep Loom's customer" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Apply 2 changes" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalled());
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent).toMatchObject({ document: DOCUMENT, base, prune: false });
    expect(expected).toEqual(compared.expect);
  });

  // Fails when the plan a no to Prune refused stays shown, or is sent, once the plan without
  // Prune fails: Apply would retire the terms the person said no to.
  it("drops a plan whose retiring was refused and sends the one before it when the plan without Prune fails", async () => {
    const first = plan([ADD]);
    vi.mocked(planOntology)
      .mockResolvedValueOnce(first)
      .mockResolvedValueOnce(plan([ADD, row("deal", "retire")]))
      .mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL" }));
    vi.mocked(applyOntology).mockResolvedValue({ ...first, applied: { written: 1, skipped: [] } });
    vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(false);
    show();
    await upload();
    await screen.findByRole("table");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    expect(await screen.findByText("Could not check the file.")).toBeInTheDocument();
    expect(screen.queryByText("deal")).toBeNull();
    expect(prune).not.toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalled());
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent.prune).toBe(false);
    expect(expected).toEqual(first.expect);
  });

  // Fails when Cancel, Close or Escape closes the dialog while the apply runs, so its answer
  // never reaches the page's status line and list, when Cancel or Close looks pressable
  // then, or when the file or the earlier version can change under it.
  it.each([
    ["billing", scope],
    ["the org", ORG],
  ])("keeps %s's dialog open through a running apply and says its answer", async (_name, at) => {
    const p = plan([ADD], {
      reach: { namespaces: 2, copied: { total: 0, names: [] }, hidden: { total: 0, names: [] }, lines: [] },
    });
    vi.mocked(planOntology).mockResolvedValue(p);
    let answer: (a: OntologyApplied) => void = () => {};
    vi.mocked(applyOntology).mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
    const { onApplied, onClose } = show(null, at);
    await upload();
    const base = await screen.findByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(base, new File([DOCUMENT], "base.yaml"));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
    for (const name of ["ontology.yaml", "Compared with base.yaml", "Remove the earlier version base.yaml"])
      expect(screen.getByRole("button", { name })).toBeDisabled();
    await userEvent.keyboard("{Escape}");
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Apply file" })).toBeInTheDocument();
    await act(async () => answer({ ...p, applied: { written: 1, skipped: [] } }));
    expect(onApplied).toHaveBeenCalledWith("Applied 1 change. Extraction uses the new terms within a minute.");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  // Fails when a namespace's apply asks for a reach, which only an org change has.
  it("applies a namespace's file with no reach confirm", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    vi.mocked(applyOntology).mockResolvedValue({ ...plan([ADD]), applied: { written: 1, skipped: [] } });
    const confirm = vi.spyOn(ConfirmDialog, "confirmAction");
    const { onClose } = show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(confirm).not.toHaveBeenCalled();
    expect(screen.queryByText(/^Reaches /)).toBeNull();
  });

  describe("at the org scope", () => {
    const REACH = {
      namespaces: 14,
      copied: { total: 1, names: [{ namespace: "payments", can_open: true }] },
      hidden: { total: 0, names: [] },
      lines: ["Copied in payments.", "Extraction offers it in 13 namespaces."],
    };
    const orgPlan = () =>
      plan(
        [
          { ...ADD, reach_lines: ["Extraction offers it in 13 namespaces."] },
          { ...CHANGE, reach_lines: ["Copied in payments."] },
        ],
        {
          reach: REACH,
        },
      );

    // Fails when an org apply writes before the admin saw where it reaches, when Cancel there
    // writes or leaves the focus off the primary, or when the confirm names another count.
    it("shows the reach above the table and confirms with it before the apply", async () => {
      const p = orgPlan();
      vi.mocked(planOntology).mockResolvedValue(p);
      vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 2, skipped: [] } });
      const { onApplied } = show(null, ORG);
      await upload();
      expect(await screen.findByText("Reaches 14 namespaces.")).toBeInTheDocument();
      expect(vi.mocked(planOntology).mock.calls[0][0]).toEqual(ORG);
      const apply = screen.getByRole("button", { name: "Apply 2 changes" });
      await userEvent.click(apply);
      const confirm = await screen.findByRole("dialog", { name: "Apply 2 changes for 14 namespaces?" });
      expect(confirm).toHaveAccessibleDescription(/Copied in payments\.\s+Extraction offers it in 13 namespaces\./);
      await userEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(apply).toHaveFocus());
      expect(applyOntology).not.toHaveBeenCalled();
      expect(onApplied).not.toHaveBeenCalled();
      await userEvent.click(apply);
      const again = await screen.findByRole("dialog", { name: "Apply 2 changes for 14 namespaces?" });
      await userEvent.click(within(again).getByRole("button", { name: "Apply 2 changes" }));
      await waitFor(() =>
        expect(onApplied).toHaveBeenCalledWith("Applied 2 changes. Extraction uses the new terms within a minute."),
      );
      const [at, , expected] = vi.mocked(applyOntology).mock.calls[0];
      expect(at).toEqual(ORG);
      expect(expected).toEqual(p.expect);
    });

    // Fails when the confirm takes the reach of the whole plan, which counts a change kept as
    // Loom's, when Apply is not busy while the reach is read, when Cancel or Close cannot
    // close the dialog then, when the dialog's status line does not say so then or keeps
    // saying it once the reach is read, or when the apply sends the reach plan's `expect`
    // rather than the table's.
    it("confirms with the reach of the rows it writes, read while Apply is busy", async () => {
      const p = orgPlan();
      const kept = plan([ADD, { ...CHANGE, action: "kept" }], {
        reach: { ...REACH, namespaces: 13, copied: { total: 0, names: [] }, lines: [REACH.lines[1]] },
      });
      let reached: (plan: OntologyPlan) => void = () => {};
      vi.mocked(planOntology).mockImplementation((_at, r) =>
        r.keepLoom?.length ? new Promise((resolve) => (reached = resolve)) : Promise.resolve(p),
      );
      vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 1, skipped: [] } });
      show(null, ORG);
      await upload();
      await userEvent.click(await screen.findByRole("checkbox", { name: "Keep Loom's customer" }));
      const apply = screen.getByRole("button", { name: "Apply 1 change" });
      await userEvent.click(apply);
      await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
      expect(vi.mocked(planOntology).mock.calls[1][0]).toEqual(ORG);
      expect(vi.mocked(planOntology).mock.calls[1][1]).toMatchObject({
        document: DOCUMENT,
        keepLoom: [{ kind: "entity_type", name: "customer" }],
        onRefusal: "stop",
      });
      expect(apply).toHaveAttribute("aria-busy", "true");
      expect(apply).toHaveFocus();
      expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Close" })).toBeEnabled();
      const summary = screen.getByText("Checking where the changes reach…");
      expect(summary).toHaveAttribute("role", "status");
      expect(screen.getByRole("dialog", { name: "Apply file" })).toContainElement(summary);
      await act(async () => reached(kept));
      const confirm = await screen.findByRole("dialog", { name: "Apply 1 change for 13 namespaces?" });
      expect(summary).toHaveTextContent(planSummary(p));
      expect(confirm).toHaveAccessibleDescription("Extraction offers it in 13 namespaces.");
      await userEvent.click(within(confirm).getByRole("button", { name: "Apply 1 change" }));
      await waitFor(() => expect(applyOntology).toHaveBeenCalled());
      const [, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
      expect(sent.keepLoom).toEqual([{ kind: "entity_type", name: "customer" }]);
      expect(expected).toEqual(p.expect);
    });

    // Fails when the confirm counts the table's changes rather than those the plan of what
    // Apply sends still makes, as after Loom changed a term to match the file.
    it("counts the changes the plan of what it sends still makes", async () => {
      vi.mocked(planOntology)
        .mockResolvedValueOnce(orgPlan())
        .mockResolvedValueOnce(plan([ADD, { ...CHANGE, action: "same" }], { reach: REACH }));
      const confirm = vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(false);
      show(null, ORG);
      await upload();
      await userEvent.click(await screen.findByRole("button", { name: "Apply 2 changes" }));
      await waitFor(() => expect(confirm).toHaveBeenCalled());
      expect(confirm.mock.calls[0][0]).toMatchObject({
        title: "Apply 1 change for 14 namespaces?",
        confirmLabel: "Apply 1 change",
      });
      expect(applyOntology).not.toHaveBeenCalled();
    });

    // Fails when Apply asks to apply changes over a plan of what it sends that changes no
    // term now, under a sentence about one term, or leaves the table showing changes Loom no
    // longer plans.
    it("plans again and asks nothing when what it sends changes no term now", async () => {
      const matched = plan([
        { ...ADD, action: "same" },
        { ...CHANGE, action: "same" },
      ]);
      vi.mocked(planOntology)
        .mockResolvedValueOnce(orgPlan())
        .mockResolvedValueOnce(matched)
        .mockResolvedValueOnce(matched);
      const confirm = vi.spyOn(ConfirmDialog, "confirmAction");
      show(null, ORG);
      await upload();
      await userEvent.click(await screen.findByRole("button", { name: "Apply 2 changes" }));
      expect(
        await screen.findByText("Nothing to change: every term in the file matches org acme."),
      ).toBeInTheDocument();
      expect(vi.mocked(planOntology).mock.calls[2][1]).toEqual(vi.mocked(planOntology).mock.calls[0][1]);
      expect(screen.queryByRole("button", { name: /^Apply/ })).toBeNull();
      expect(confirm).not.toHaveBeenCalled();
      expect(applyOntology).not.toHaveBeenCalled();
    });

    // Fails when an org apply writes, or asks, after the plan of its reach failed, or when
    // its failure reads as a write's, which may have landed, though only that plan ran.
    it.each([
      [
        "busy",
        new ApiError({ status: 429, code: "RATE_LIMITED", detail: { retry_after_s: 3 } }),
        "Too many file checks in org acme right now; try again in 3 s",
      ],
      ["a server error", new ApiError({ status: 500, code: "INTERNAL" }), "error code INTERNAL."],
      ["a lost connection", new TypeError("Failed to fetch"), "Lost connection to Loom."],
    ])("writes nothing and says so when the reach cannot be read: %s", async (_case, err, line) => {
      vi.mocked(planOntology).mockResolvedValueOnce(orgPlan()).mockRejectedValueOnce(err);
      const confirm = vi.spyOn(ConfirmDialog, "confirmAction");
      show(null, ORG);
      await upload();
      const apply = await screen.findByRole("button", { name: "Apply 2 changes" });
      await userEvent.click(apply);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Could not check where the changes reach. Nothing was applied.");
      expect(alert).toHaveTextContent(line);
      expect(alert).not.toHaveTextContent(/may/);
      expect(confirm).not.toHaveBeenCalled();
      expect(applyOntology).not.toHaveBeenCalled();
      expect(apply).not.toHaveAttribute("aria-busy");
      expect(apply).toHaveFocus();
    });

    // Fails when a row the org apply refused loses the reach its preview read (the refusal
    // reads none), or when a row refused now, which writes nothing, keeps one.
    it("keeps the previewed reach of a term moved since the preview, and drops a refused term's", async () => {
      vi.mocked(planOntology).mockResolvedValue(orgPlan());
      const moved = { ...CHANGE, action: "conflict" as const, cause: "changed_since_preview" };
      const refused = row("invoice", "refused", {
        refusal: { reason: "alias_taken", field: "aliases", text: "Not applied: its alias bill is taken." },
      });
      vi.mocked(applyOntology).mockRejectedValue(
        new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved, refused] } }),
      );
      vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
      show(null, ORG);
      await upload();
      await userEvent.click(await screen.findByRole("button", { name: "Apply 2 changes" }));
      await screen.findByText(/1 term changed in Loom after this preview/);
      const consequence = (name: string) => {
        const shown = screen.getAllByRole("row").find((r) => r.getAttribute("data-row") === `entity_type/${name}`);
        const cells = within(shown as HTMLElement).getAllByRole("cell");
        return [...(cells.at(-1)?.querySelectorAll("p") ?? [])].map((p) => p.textContent);
      };
      expect(consequence("customer").at(-1)).toBe("Copied in payments.");
      expect(consequence("invoice")).not.toContain("Extraction offers it in 13 namespaces.");
    });

    // Fails when a failure after the confirmed apply was sent reads as the reach plan's, which
    // applied nothing, though the apply may have landed in every namespace that follows the org.
    it("words a lost connection after the confirmed apply as a write that may have landed", async () => {
      vi.mocked(planOntology).mockResolvedValue(orgPlan());
      vi.mocked(applyOntology).mockRejectedValue(new TypeError("Failed to fetch"));
      vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
      show(null, ORG);
      await upload();
      await userEvent.click(await screen.findByRole("button", { name: "Apply 2 changes" }));
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Could not apply the file.");
      expect(alert).toHaveTextContent(LOST_CONNECTION);
      expect(alert).not.toHaveTextContent("Nothing was applied.");
      expect(applyOntology).toHaveBeenCalledTimes(1);
    });

    // Fails when Apply or Skip refused can be pressed while a re-plan runs: the press would
    // send the new Prune with the old table's `expect` and count, and the plan landing during
    // the apply would swap the table and open its Prune confirm against the reach confirm.
    it.each([
      ["Apply", [], "Apply 2 changes", "Apply 3 changes"],
      ["Skip refused", [REFUSED], "Skip refused and apply", "Skip refused and apply"],
    ])("holds %s while a re-plan runs, then sends the plan it shows", async (_case, extra, name, after) => {
      const p = plan([ADD, CHANGE, ...extra], { reach: REACH });
      const pruned = plan([ADD, CHANGE, row("deal", "retire"), ...extra], { reach: REACH });
      let planned: (plan: OntologyPlan) => void = () => {};
      vi.mocked(planOntology).mockImplementation((_at, r) =>
        r.onRefusal
          ? Promise.resolve(pruned)
          : r.prune
            ? new Promise((resolve) => (planned = resolve))
            : Promise.resolve(p),
      );
      vi.mocked(applyOntology).mockResolvedValue({ ...pruned, applied: { written: 3, skipped: [] } });
      const confirm = vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
      show(null, ORG);
      await upload();
      await userEvent.click(await screen.findByRole("checkbox", { name: "Also retire terms not in the file" }));
      await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
      const held = screen.getByRole("button", { name });
      expect(held).toHaveAttribute("aria-busy", "true");
      await userEvent.click(held);
      expect(confirm).not.toHaveBeenCalled();
      expect(planOntology).toHaveBeenCalledTimes(2);
      await act(async () => planned(pruned));
      const press = screen.getByRole("button", { name: after });
      await waitFor(() => expect(press).not.toHaveAttribute("aria-busy"));
      await userEvent.click(press);
      await waitFor(() => expect(applyOntology).toHaveBeenCalled());
      expect(confirm.mock.calls.map(([c]) => c.title)).toEqual([
        "Retire 1 term not in the file?",
        "Apply 3 changes for 14 namespaces?",
      ]);
      expect(vi.mocked(planOntology).mock.calls[2][1]).toMatchObject({ prune: true });
      expect(vi.mocked(applyOntology).mock.calls[0][2]).toEqual(pruned.expect);
    });

    // Fails when a reach read that stalls keeps Apply busy and the pickers held past the 60 s
    // every read ends in.
    it("ends a reach read that stalls after 60 s and says nothing was applied", async () => {
      const p = orgPlan();
      vi.mocked(planOntology).mockImplementation((_at, r, opts) =>
        r.onRefusal
          ? new Promise((_resolve, reject) =>
              opts?.signal?.addEventListener("abort", () => reject(opts.signal?.reason)),
            )
          : Promise.resolve(p),
      );
      const deadline = new AbortController();
      const timeout = vi.spyOn(AbortSignal, "timeout").mockReturnValue(deadline.signal);
      show(null, ORG);
      await upload();
      const apply = await screen.findByRole("button", { name: "Apply 2 changes" });
      await userEvent.click(apply);
      await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
      expect(timeout).toHaveBeenCalledWith(60_000);
      expect(screen.getByRole("button", { name: "ontology.yaml" })).toBeDisabled();
      act(() => deadline.abort(new DOMException("signal timed out", "TimeoutError")));
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Could not check where the changes reach. Nothing was applied.");
      expect(alert).toHaveTextContent("Loom didn't answer in time.");
      expect(apply).not.toHaveAttribute("aria-busy");
      expect(screen.getByRole("button", { name: "ontology.yaml" })).toBeEnabled();
      expect(applyOntology).not.toHaveBeenCalled();
    });

    // Fails when a pick, Mode, Prune, Retry, Apply anyway or a choice can change what the
    // dialog shows while the reach of an org apply is read, so the confirm asks about one
    // request after the dialog shows another.
    it("holds every control that changes what Apply sends while the reach is read", async () => {
      const p = orgPlan();
      p.scope_mismatch = "The file names billing.";
      let reached: (plan: OntologyPlan) => void = () => {};
      vi.mocked(planOntology).mockImplementation((_at, r) =>
        r.onRefusal
          ? new Promise((resolve) => (reached = resolve))
          : r.retarget
            ? Promise.reject(new ApiError({ status: 500, code: "INTERNAL" }))
            : Promise.resolve(p),
      );
      vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 2, skipped: [] } });
      show(null, ORG);
      await upload();
      // Prune shows Apply anyway, whose failed plan leaves Retry and the table's plan shown.
      await userEvent.click(await screen.findByRole("checkbox", { name: "Also retire terms not in the file" }));
      await userEvent.click(await screen.findByRole("checkbox", { name: "Apply to org acme anyway" }));
      await screen.findByRole("button", { name: "Retry" });
      expect(screen.getByRole("checkbox", { name: "Apply to org acme anyway" })).not.toBeChecked();
      await userEvent.click(screen.getByRole("button", { name: "Apply 2 changes" }));
      await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(4));
      for (const name of ["ontology.yaml", "Compare with an earlier version of the file", "Retry"])
        expect(screen.getByRole("button", { name })).toBeDisabled();
      expect(screen.getByRole("radio", { name: /^Create only/ })).toBeDisabled();
      for (const name of ["Also retire terms not in the file", "Apply to org acme anyway"])
        expect(screen.getByRole("checkbox", { name })).toBeDisabled();
      const keep = screen.getByRole("checkbox", { name: "Keep Loom's customer" });
      expect(keep).toBeDisabled();
      await userEvent.click(keep);
      expect(keep).not.toBeChecked();
      await act(async () => reached(p));
      const confirm = await screen.findByRole("dialog", { name: "Apply 2 changes for 14 namespaces?" });
      await userEvent.click(within(confirm).getByRole("button", { name: "Apply 2 changes" }));
      await waitFor(() => expect(applyOntology).toHaveBeenCalled());
      // Both send the request of the plan the table shows, not the Apply anyway ticked since.
      expect(vi.mocked(planOntology).mock.calls[3][1]).toMatchObject({ prune: true, retarget: false });
      expect(vi.mocked(applyOntology).mock.calls[0][1]).toMatchObject({ prune: true, retarget: false, keepLoom: [] });
    });

    // Fails when Apply clears the moved terms' sentence or the previous failure before the
    // reach confirm answers: a Cancel there sends nothing, and the moved rows are still listed.
    it("keeps the moved terms' sentence and the previous failure when the reach confirm is cancelled", async () => {
      vi.mocked(planOntology).mockResolvedValue(orgPlan());
      const moved = { ...CHANGE, action: "conflict" as const, cause: "changed_since_preview" };
      vi.mocked(applyOntology)
        .mockRejectedValueOnce(new TypeError("Failed to fetch"))
        .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }));
      vi.spyOn(ConfirmDialog, "confirmAction")
        .mockResolvedValueOnce(true)
        .mockResolvedValueOnce(false)
        .mockResolvedValueOnce(true)
        .mockResolvedValueOnce(false);
      show(null, ORG);
      await upload();
      const apply = await screen.findByRole("button", { name: "Apply 2 changes" });
      await userEvent.click(apply);
      expect(await screen.findByText("Could not apply the file.")).toBeInTheDocument();
      await userEvent.click(apply);
      await waitFor(() => expect(apply).not.toHaveAttribute("aria-busy"));
      expect(screen.getByText("Could not apply the file.")).toBeInTheDocument();
      // A sent apply clears it; its refusal lists the moved term.
      await userEvent.click(apply);
      expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
      expect(screen.queryByText("Could not apply the file.")).toBeNull();
      const group = screen.getByRole("radiogroup", { name: "customer: usage_notes" });
      await userEvent.click(within(group).getByRole("radio", { name: "Use the file's" }));
      await userEvent.click(apply);
      await waitFor(() => expect(apply).not.toHaveAttribute("aria-busy"));
      expect(screen.getByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
      expect(applyOntology).toHaveBeenCalledTimes(2);
    });

    // Fails when Cancel, Close or Escape cannot close the dialog while the reach of an org
    // apply is read, which writes nothing, or when that read keeps running, or opens its
    // confirm over the page, once the dialog has gone.
    it.each(["Cancel", "Close", "Escape"])(
      "closes on %s while the reach is read, ending that read and asking nothing",
      async (how) => {
        const p = orgPlan();
        let reached: (plan: OntologyPlan) => void = () => {};
        vi.mocked(planOntology).mockImplementation((_at, r) =>
          r.onRefusal ? new Promise((resolve) => (reached = resolve)) : Promise.resolve(p),
        );
        function Page() {
          const [open, setOpen] = useState(true);
          return (
            <>
              {open && (
                <ApplyFileDialog scope={ORG} applyReason={null} onApplied={vi.fn()} onClose={() => setOpen(false)} />
              )}
              <ConfirmDialog.ConfirmViewport />
            </>
          );
        }
        render(<Page />);
        await upload();
        await userEvent.click(await screen.findByRole("button", { name: "Apply 2 changes" }));
        await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
        const signal = vi.mocked(planOntology).mock.calls[1][2]?.signal;
        if (how === "Escape") await userEvent.keyboard("{Escape}");
        else await userEvent.click(screen.getByRole("button", { name: how }));
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(signal?.aborted).toBe(true);
        await act(async () => reached(p));
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(applyOntology).not.toHaveBeenCalled();
      },
    );

    // Fails when Skip refused writes before the reach is confirmed, or counts the refused row.
    it("confirms Skip refused with the reach too, counting the changes it writes", async () => {
      const p = plan([ADD, REFUSED], { reach: REACH });
      vi.mocked(planOntology).mockResolvedValue(p);
      vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 1, skipped: [] } });
      const confirm = vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(false);
      show(null, ORG);
      await upload();
      await userEvent.click(await screen.findByRole("button", { name: "Skip refused and apply" }));
      await waitFor(() => expect(confirm).toHaveBeenCalled());
      expect(confirm.mock.calls[0][0]).toEqual({
        title: "Apply 1 change for 14 namespaces?",
        message: "Copied in payments.\nExtraction offers it in 13 namespaces.",
        confirmLabel: "Apply 1 change",
        signal: expect.any(AbortSignal),
      });
      expect(applyOntology).not.toHaveBeenCalled();
    });

    // Fails when a sentence names the org scope by its reserved namespace.
    it("names the scope as org acme, never by its reserved namespace", async () => {
      vi.mocked(planOntology).mockResolvedValueOnce(plan([SAME]));
      show(null, ORG);
      await upload();
      expect(
        await screen.findByText("Nothing to change: every term in the file matches org acme."),
      ).toBeInTheDocument();
      cleanup();
      const types = Array.from({ length: 18 }, (_, i) => row(`t${i}`, "add", { type_delta: 1 }));
      vi.mocked(planOntology).mockResolvedValue(plan(types, { reach: REACH }));
      vi.mocked(applyOntology).mockRejectedValue(new ApiError({ status: 503, code: "OVERLOADED", detail: {} }));
      vi.spyOn(ConfirmDialog, "confirmAction").mockResolvedValue(true);
      show(null, ORG);
      await upload();
      expect(
        await screen.findByText(
          "After this, org acme accepts 21 types; extraction offers 20 per input, those the input names first.",
        ),
      ).toBeInTheDocument();
      await userEvent.click(screen.getByRole("button", { name: "Apply 18 changes" }));
      expect(
        await screen.findByText(
          "Another change to org acme's vocabulary is being saved; try again shortly. Nothing was changed.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("dialog", { name: "Apply file" }).textContent).not.toContain(ORG_LAYER);
    });
  });
});

describe("planSummary and appliedWords", () => {
  it("count every action and say what an apply changed", () => {
    expect(planSummary(plan([REFUSED, ADD, SAME, SAME]))).toBe("Add 1 · Refused 1 · 2 same.");
    const notes = { field: "usage_notes", result: "x" };
    expect(
      appliedWords({ rows: [ADD, { ...CHANGE, fields: [notes] }], applied: { written: 2, skipped: [] } }, "billing"),
    ).toBe(
      "Applied 2 changes. Extraction uses the new terms within a minute; 1 term with usage notes reaches agents in new sessions.",
    );
    expect(appliedWords({ rows: [SAME], applied: { written: 0, skipped: [] } }, "billing")).toBe(
      "Nothing to change: every term in the file matches billing.",
    );
    const pending = { ...ADD, fields: [{ field: "status", result: "pending" }] };
    expect(appliedWords({ rows: [pending], applied: { written: 1, skipped: [] } }, "billing")).toBe(
      "Applied 1 change.",
    );
  });
});
