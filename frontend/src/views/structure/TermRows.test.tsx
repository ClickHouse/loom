/**
 * Settings → Structure → one term's row, rendered alone: the reason each of a decision
 * relation's actions is offered under is the one of the op it sends.
 */
import { render, screen } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { RELATION_DEFAULTS, type OntologyEntry } from "../../api/structure";
import { TermRow } from "./TermRows";

// A decision relation over the namespace's own row of its name, which keeps a copy of
// relation fields links ignore.
const shadowed: OntologyEntry = {
  kind: "relation_verb",
  name: "supersedes",
  status: "accepted",
  description: "",
  cardinality: "",
  created_by: "ana@acme.com",
  updated_at: "2026-11-02T10:00:00Z",
  usage_notes: "",
  code_refs: [],
  code_refs_declared: [],
  code_refs_hidden: 0,
  code_refs_unread: false,
  transitive: false,
  rejected: false,
  ...RELATION_DEFAULTS,
  inverse: "superseded_by",
  origin: "seed",
  reserved: true,
  shadowed: true,
  copy_of: "seed",
  memory_facts: true,
  memory_facts_own: true,
  sha256: "d".repeat(64),
};

// Fails if Drop this namespace's copy, which sends namespace.set_inherited_ontology, is
// offered or withheld on the register's reason.
it("offers Drop this namespace's copy under the reason of the op it sends", async () => {
  render(
    <ul>
      <TermRow
        scope={{ org: "acme", namespace: "team" }}
        entry={shadowed}
        namesakes={new Set()}
        decisions={new Set(["supersedes", "superseded_by"])}
        registerReason={null}
        confirmReason={null}
        inheritedReason="Needs the inherited-term role."
        busy={false}
        expanded={false}
        settled={null}
        onEdit={vi.fn()}
        onEditKind={vi.fn()}
        onAct={vi.fn()}
        onInherited={vi.fn()}
        onToggle={vi.fn()}
        onConfirmed={vi.fn()}
        onChanged={vi.fn()}
        onDropCopy={vi.fn()}
      />
    </ul>,
  );
  await userEvent.click(screen.getByRole("button", { name: "Actions for supersedes" }));
  const drop = await screen.findByRole("menuitem", { name: "Drop this namespace's copy" });
  expect(drop).toHaveAttribute("aria-disabled", "true");
  expect(drop).toHaveAccessibleDescription("Needs the inherited-term role.");
});

// Fails if a subtype's row names it without its parent type, whose indent the eye alone sees.
it("names a subtype with its parent type and indents it by the parent types above it", () => {
  const subtype: OntologyEntry = {
    ...shadowed,
    kind: "entity_type",
    name: "microservice",
    parent_type: "service",
    origin: "namespace",
    reserved: false,
    shadowed: false,
    copy_of: undefined,
    memory_facts: undefined,
    inverse: "",
  };
  render(
    <ul>
      <TermRow
        scope={{ org: "acme", namespace: "team" }}
        entry={subtype}
        depth={2}
        namesakes={new Set()}
        decisions={new Set()}
        registerReason={null}
        confirmReason={null}
        inheritedReason={null}
        busy={false}
        expanded={false}
        settled={null}
        onEdit={vi.fn()}
        onEditKind={vi.fn()}
        onAct={vi.fn()}
        onInherited={vi.fn()}
        onToggle={vi.fn()}
        onConfirmed={vi.fn()}
        onChanged={vi.fn()}
        onDropCopy={vi.fn()}
      />
    </ul>,
  );
  expect(screen.getByRole("button", { name: "Edit microservice, a kind of service" })).toBeInTheDocument();
  expect(screen.getByText("a kind of service")).toBeInTheDocument();
  // Indented by the components layer's class, a step per parent type above it.
  const row = screen.getByRole("listitem");
  expect(row).toHaveClass("term-depth");
  expect(row.style.getPropertyValue("--depth")).toBe("2");
});

/** An entity type's row in `scope`, every handler a spy. */
function typeRow(entry: OntologyEntry, scope = { org: "acme", namespace: "team" }) {
  const onAct = vi.fn();
  render(
    <ul>
      <TermRow
        scope={scope}
        entry={entry}
        namesakes={new Set()}
        decisions={new Set()}
        registerReason={null}
        confirmReason={null}
        inheritedReason={null}
        busy={false}
        expanded={false}
        settled={null}
        onEdit={vi.fn()}
        onEditKind={vi.fn()}
        onAct={onAct}
        onInherited={vi.fn()}
        onToggle={vi.fn()}
        onConfirmed={vi.fn()}
        onChanged={vi.fn()}
        onDropCopy={vi.fn()}
      />
    </ul>,
  );
  return onAct;
}

const invoice: OntologyEntry = {
  ...shadowed,
  kind: "entity_type",
  name: "invoice",
  origin: "namespace",
  reserved: false,
  shadowed: false,
  copy_of: undefined,
  memory_facts: undefined,
  inverse: "",
};

// Fails if the org scope offers an entity kind, which an org term never holds: each
// namespace sets its own, and the org's register refuses one.
it("offers no entity kind on an org term at the org scope", async () => {
  typeRow({ ...invoice, status: "pending" }, { org: "acme", namespace: "_org" });
  await userEvent.click(screen.getByRole("button", { name: "Actions for invoice" }));
  expect(await screen.findByRole("menuitem", { name: "Reject" })).toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: "Add entity kind" })).not.toBeInTheDocument();
});

// Fails if a list asked with reach does not say how many namespaces the term's change does
// not reach as it is, or says nothing when none copies, hides or shadows it.
it("counts the namespaces that copy, hide or shadow an org term listed with its reach", () => {
  const sample = (total: number) => ({ total, names: [] });
  typeRow(
    { ...invoice, copied_in: sample(2), hidden_in: sample(0), shadowed_in: sample(1) },
    { org: "acme", namespace: "_org" },
  );
  expect(screen.getByText("2 copied, 1 shadowed")).toBeInTheDocument();
});

it("says no namespace copies, hides or shadows an org term whose reach is all of them", () => {
  const none = { total: 0, names: [] };
  typeRow({ ...invoice, copied_in: none, hidden_in: none, shadowed_in: none }, { org: "acme", namespace: "_org" });
  expect(screen.getByText("No namespace copies, hides or shadows it")).toBeInTheDocument();
});

// Fails if a follow of a term the org retired offers no way to keep it: a save of it makes
// the org's last version the namespace's own term.
it("offers making a term the org retired the namespace's own", async () => {
  const onAct = typeRow({ ...invoice, origin: "org", status: "tombstoned", off_at_org: "retired" });
  await userEvent.click(screen.getByRole("button", { name: "Actions for invoice" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Make it team's own term" }));
  expect(onAct).toHaveBeenCalledWith(expect.objectContaining({ name: "invoice" }), "own");
});
