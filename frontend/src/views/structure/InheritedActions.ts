import type { InheritedAction, OntologyEntry, RelationFields } from "../../api/structure";

/**
 * The actions a row offers on a term the namespace inherits from the seed. A seed term is
 * never retired or rejected here: a hidden one is shown again, and a visible one can be
 * hidden, a copy can follow the seed again (a pending copy is dropped so), and a seed
 * relation's memory-facts use can be switched once it applies (a pending copy is accepted
 * by its row's register). While the org layer is in play (`orgLayer`), a namespace that
 * chose that use itself can also inherit it again; the org scope cannot, as it inherits from
 * the seed alone. An org term a namespace inherits offers the same, but memory-facts use,
 * which it has not. An own term offers none of them, nor does a seed relation the org hides
 * that the namespace keeps no copy of; a copy of one (`org_hidden`) keeps applying with
 * nothing to follow. The first action of a hidden term is its row's inline action; the
 * others go to the row's menu, in this order.
 */
export function inheritedActions(e: OntologyEntry, orgScope = false, orgLayer = false): InheritedAction[] {
  // At the org scope the org's own terms are its own: retired, not hidden.
  const org = e.origin === "org" && !orgScope;
  if (e.origin !== "seed" && !org) return [];
  // A seed relation the org hides applies nowhere here, and the server refuses every action
  // on it (`not_inherited`) until an org admin shows it.
  if (e.off_at_org === "hidden") return [];
  if (e.hidden) return ["show"];
  // A term the org retired applies nowhere here: only hiding it is left.
  if (e.off_at_org) return ["hide"];
  const out: InheritedAction[] = [];
  // Dropping a copy the org's hide stops at would leave the relation applying nowhere here,
  // and the server refuses it (`not_inherited`).
  if ((e.copy_of === "seed" && !e.org_hidden) || (org && e.copy_of === "org")) out.push("follow");
  if (e.status !== "pending" && typeof e.memory_facts === "boolean") {
    out.push(e.memory_facts ? "stop_using_for_memory_facts" : "use_for_memory_facts");
    if (e.memory_facts_own && orgLayer && !orgScope) out.push("inherit_memory_facts");
  }
  out.push("hide");
  return out;
}

/**
 * What an Undo of `action` sends, from the term as the answer's `previous` carried it: an
 * action, "copy" for a register of the copy's fields (`copyFields`), or null when nothing
 * gives that state back. Hide and show undo each other: a pending copy shown again is
 * pending again, and a decision relation, which is never hidden, has no undo of its show.
 * Use or Stop using undoes to the seed's default when the namespace had made no choice, else
 * to the choice it had; Inherit undoes to the choice it dropped. At the org scope (`orgScope`)
 * Use and Stop using undo each other: the org layer inherits from the seed alone, so no row
 * and a row of the seed's use read the same, and its op takes no Inherit. A follow is undone
 * by registering the copy again, except a pending copy's: over the followed row a register
 * refuses a pending status.
 */
export function undoOf(
  action: InheritedAction,
  previous: OntologyEntry,
  orgScope = false,
): InheritedAction | "copy" | null {
  const choice = previous.memory_facts ? "use_for_memory_facts" : "stop_using_for_memory_facts";
  switch (action) {
    case "hide":
      return "show";
    case "show":
      return previous.reserved ? null : "hide";
    case "follow":
      return previous.status === "pending" ? null : "copy";
    case "inherit_memory_facts":
      return choice;
    case "use_for_memory_facts":
      if (orgScope) return "stop_using_for_memory_facts";
      return previous.memory_facts_own ? choice : "inherit_memory_facts";
    case "stop_using_for_memory_facts":
      if (orgScope) return "use_for_memory_facts";
      return previous.memory_facts_own ? choice : "inherit_memory_facts";
  }
}

/** The relation fields of the copy a follow dropped, as `previous` served them: registered
 *  again, the fields that differ from the seed's make the copy again. */
export function copyFields(previous: OntologyEntry): RelationFields {
  const {
    inverse = "",
    direction = "",
    authority_class = "",
    from_types = [],
    to_types = [],
    attributes = [],
    aliases = [],
  } = previous;
  return { inverse, direction, authority_class, from_types, to_types, attributes, aliases };
}
