/**
 * The review table of a plan: an org plan's reach above the table, counting the namespaces
 * it reaches, and each row's Consequence cell ending with where that row's change reaches;
 * a namespace plan, which carries no reach, draws neither. `disabled` holds every tick and
 * choice while the filter chips stay usable.
 */
import { cleanup, render, screen, within } from "../../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import type { OntologyPlan, PlanRow, Reach } from "../../api/structure";
import { axeViolations } from "../../test/axe";
import { ReviewTable } from "./ReviewTable";

const SHA = "a".repeat(64);
const ADD: PlanRow = {
  kind: "entity_type",
  name: "invoice",
  action: "add",
  sha256: SHA,
  consequence: "Extraction offers it within a minute.",
};
const CONFLICT: PlanRow = {
  kind: "entity_type",
  name: "deal",
  action: "conflict",
  cause: "changed_in_loom",
  by: "ann",
  at: "2026-05-01T12:00:00Z",
  sha256: SHA,
  consequence: "Choose Loom's or the file's description.",
  fields: [{ field: "description", base: "A", loom: "B", file: "C", conflict: true }],
};
const REACH: Reach = {
  namespaces: 14,
  copied: { total: 1, names: [{ namespace: "payments", can_open: true }] },
  hidden: { total: 0, names: [] },
  lines: ["Copied in payments.", "Extraction offers it in 13 namespaces."],
};

const plan = (rows: PlanRow[], reach?: Reach): OntologyPlan => ({
  rows,
  totals: {},
  plan_sha256: SHA,
  expect: rows.map(({ kind, name, sha256 }) => ({ kind, name, sha256 })),
  ...(reach ? { reach } : {}),
});

function show(p: OntologyPlan) {
  return render(
    <ReviewTable plan={p} base={false} choices={new Map()} onChoices={() => {}} filter={null} onFilter={() => {}} />,
  );
}

/** The text of each paragraph in a row's Consequence cell, in order. */
const consequenceOf = (name: string) => {
  const row = screen.getAllByRole("row").find((r) => r.getAttribute("data-row") === `entity_type/${name}`);
  const cells = within(row as HTMLElement).getAllByRole("cell");
  return [...(cells.at(-1)?.querySelectorAll("p") ?? [])].map((p) => p.textContent);
};

afterEach(cleanup);

describe("ReviewTable", () => {
  // Fails when an org plan writes in every namespace that follows the org with no word of
  // where, or when the reach stands below the rows it covers.
  it("shows an org plan's reach above the table and each row's reach at the end of its consequence", async () => {
    const view = show(
      plan(
        [
          { ...ADD, reach_lines: ["No namespace copies or hides it.", "Extraction offers it in 13 namespaces."] },
          { ...CONFLICT, reach_lines: ["Copied in payments."] },
        ],
        REACH,
      ),
    );
    const reach = screen.getByText("Reaches 14 namespaces.");
    expect([...(reach.parentElement?.children ?? [])].map((p) => p.textContent)).toEqual([
      "Reaches 14 namespaces.",
      "Copied in payments.",
      "Extraction offers it in 13 namespaces.",
    ]);
    // above the table: the reach comes first in the reading order
    expect(reach.compareDocumentPosition(screen.getByRole("table")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(consequenceOf("invoice")).toEqual([
      "Extraction offers it within a minute.",
      "No namespace copies or hides it.",
      "Extraction offers it in 13 namespaces.",
    ]);
    // after the conflict's cause and choice, as the cell's last lines
    expect(consequenceOf("deal").at(-1)).toBe("Copied in payments.");
    expect(await axeViolations(view.container)).toEqual([]);
  });

  it("counts one namespace in the singular", () => {
    show(plan([{ ...ADD, reach_lines: [] }], { ...REACH, namespaces: 1 }));
    expect(screen.getByText("Reaches 1 namespace.")).toBeInTheDocument();
  });

  // Fails when a namespace plan, which no other namespace reads, grows a reach block.
  it("draws no reach for a namespace plan", () => {
    show(plan([ADD, CONFLICT]));
    expect(screen.queryByText(/^Reaches /)).toBeNull();
    expect(consequenceOf("invoice")).toEqual(["Extraction offers it within a minute."]);
  });

  // Fails when a tick, a conflict's choice or Keep Loom's can change while an apply that
  // sent them runs.
  it("holds every tick and choice while disabled, and leaves the chips usable", () => {
    const change: PlanRow = { ...ADD, name: "customer", action: "change", by: "ann", at: CONFLICT.at };
    render(
      <ReviewTable
        plan={plan([ADD, CONFLICT, change])}
        base={false}
        choices={new Map()}
        onChoices={() => {}}
        filter={null}
        onFilter={() => {}}
        ticks={{ off: new Set(), onChange: () => {} }}
        disabled
      />,
    );
    expect(screen.getByRole("checkbox", { name: "Add invoice" })).toBeDisabled();
    for (const radio of screen.getAllByRole("radio")) expect(radio).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "Keep Loom's customer" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add, 1 terms" })).toBeEnabled();
  });
});
