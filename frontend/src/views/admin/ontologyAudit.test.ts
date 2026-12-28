import { describe, expect, it } from "vitest";
import { repositoryText } from "../../test/opNames";
import { eventLabel } from "./auditGroups";
import { ontologySentence, parseTerm, termWords } from "./ontologyAudit";

// tests/fixtures/ontology_audit_rows.json: audit rows in their writers' subject shapes, and
// the sentence `loom audit term` (sdk/python/loom/cli_audit_terms.py) prints for them too.
type FixtureRow = { case: string; event_type: string; subject: Record<string, unknown>; sentence: string };
// null in a frontend-only checkout, which has no tests tree.
const text = await repositoryText("tests/fixtures", "ontology_audit_rows.json");
const rows = text === null ? [] : (JSON.parse(text) as { rows: FixtureRow[] }).rows;

describe("ontologySentence over the shared fixture", () => {
  it.each(rows.map((r) => [r.case, r] as const))("words %s as loom audit term does", (_, row) => {
    expect(ontologySentence(row.event_type, row.subject, "acme")).toBe(row.sentence);
  });

  it("has no sentence for a row of another event", () => {
    expect(ontologySentence("memory.set", { kind: "entity_type", name: "customer" })).toBeNull();
  });
});

describe("parseTerm", () => {
  it("splits at the first slash, so a name keeps its own", () => {
    expect(parseTerm("entity_type/customer")).toEqual({ kind: "entity_type", name: "customer" });
    expect(parseTerm("entity_type/Sales/Order")).toEqual({ kind: "entity_type", name: "Sales/Order" });
    expect(parseTerm("relation_verb/fixes")).toEqual({ kind: "relation_verb", name: "fixes" });
  });

  // term_name's max_length counts code points: 200 emoji are 400 UTF-16 units and still fit.
  it("takes a name of 200 characters", () => {
    for (const name of ["a".repeat(200), "😀".repeat(200)]) {
      expect(parseTerm(`entity_type/${name}`)).toEqual({ kind: "entity_type", name });
    }
  });

  // Fails when a value the server would refuse (422) or read as another filter is sent.
  it("reads no term from a missing kind, an unknown kind, an empty name or one over 200 characters", () => {
    const long = `entity_type/${"a".repeat(201)}`;
    for (const raw of [null, "", "customer", "/customer", "entity_type/", "column/customer", "constructor/x", long]) {
      expect(parseTerm(raw)).toBeNull();
    }
  });
});

describe("the term's words", () => {
  it("names the kind as the CLI does", () => {
    expect(termWords("entity_type", "customer")).toBe("customer (entity type)");
    expect(termWords("relation_verb", "fixes")).toBe("fixes (relation)");
    expect(termWords("attribute", "plan_tier")).toBe("plan_tier (attribute)");
  });

  // Fails when the event chip reads "Namespace register ontology".
  it("labels the term events by op, and leaves the other namespace events to their group", () => {
    expect(eventLabel("namespace.register_ontology")).toBe("Term saved");
    expect(eventLabel("namespace.confirm_ontology")).toBe("Term confirmed");
    expect(eventLabel("namespace.set_inherited_ontology")).toBe("Inherited term changed");
    expect(eventLabel("namespace.register")).toBe("Namespace register");
  });
});
