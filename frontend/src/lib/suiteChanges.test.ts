import { describe, expect, it } from "vitest";
import type { SuiteCase, SuiteDocument } from "../api/suites";
import {
  applyChanges,
  bothChanged,
  caseErrors,
  changeCount,
  documentProblem,
  NO_CHANGES,
  rebase,
  removeCase,
  saveCase,
  setName,
  type SuiteChanges,
} from "./suiteChanges";

// A suite's unpublished changes as a list: what they make of the revision they are sent
// on, which cases a newer revision also changed, and what the page refuses before it sends.

const make = (case_id: string, over: Partial<SuiteCase> = {}): SuiteCase => ({
  case_id,
  kind: "expect",
  prompt: `Prompt of ${case_id}`,
  expectation: `Answer of ${case_id}`,
  withdrawn: "",
  origin: [],
  ...over,
});

const BASE: SuiteDocument = {
  memory_keys: ["billing/refund-window"],
  memory_key_prefixes: ["billing/plans/"],
  cases: [make("a", { origin: [{ namespace: "team", run_id: "run-1" }] }), make("b"), make("c")],
};

const ids = (doc: SuiteDocument) => doc.cases.map((c) => c.case_id);

describe("suiteChanges", () => {
  // Fails if the document sent is not the head with exactly the changes: a case the list
  // does not name is touched, a name is added twice, or the order is not the server's.
  it("applies an add, an edit and a remove to the head", () => {
    let changes: SuiteChanges = NO_CHANGES;
    changes = saveCase(BASE, changes, make("d", { kind: "decline", expectation: "" }), null);
    changes = saveCase(BASE, changes, make("a", { prompt: "Reworded" }), "a");
    changes = removeCase(BASE, changes, "b");
    changes = { ...changes, keys: setName(BASE.memory_keys, changes.keys, "billing/invoice-day", true) };
    changes = { ...changes, prefixes: setName(BASE.memory_key_prefixes, changes.prefixes, "billing/plans/", false) };
    expect(changes.cases.map((c) => [c.case_id, c.change])).toEqual([
      ["d", "add"],
      ["a", "edit"],
      ["b", "remove"],
    ]);
    expect(changeCount(changes)).toBe(5);

    // A head someone else published since: it holds a case and a key the base did not.
    const head: SuiteDocument = {
      memory_keys: [...BASE.memory_keys, "billing/tax"],
      memory_key_prefixes: BASE.memory_key_prefixes,
      cases: [...BASE.cases, make("e")],
    };
    const sent = applyChanges(head, changes);
    expect(ids(sent)).toEqual(["a", "c", "d", "e"]);
    expect(sent.cases[0]).toEqual({ ...BASE.cases[0], prompt: "Reworded" });
    expect(sent.cases[1]).toBe(BASE.cases[2]);
    expect(sent.memory_keys).toEqual(["billing/invoice-day", "billing/refund-window", "billing/tax"]);
    expect(sent.memory_key_prefixes).toEqual([]);
    // The head and the list are not changed by applying one to the other.
    expect(ids(head)).toEqual(["a", "b", "c", "e"]);
    expect(applyChanges(BASE, NO_CHANGES)).toEqual(BASE);
  });

  // Fails if an edit sends back an origin other than the one the head was served with:
  // the server refuses an entry a stored case does not hold.
  it("an edited case keeps the origin the head serves", () => {
    const changes = saveCase(BASE, NO_CHANGES, make("a", { prompt: "Reworded", origin: [] }), "a");
    const head = { ...BASE, cases: [make("a", { origin: [{ namespace: "team", run_id: "run-9" }] })] };
    expect(applyChanges(head, changes).cases[0].origin).toEqual([{ namespace: "team", run_id: "run-9" }]);
  });

  // Fails if a concurrent edit of one case is merged silently: the case is not named, or
  // a case only one side changed is.
  it("names a case both sides changed", () => {
    let changes = saveCase(BASE, NO_CHANGES, make("a", { prompt: "Mine" }), "a");
    changes = saveCase(BASE, changes, make("b", { prompt: "Mine too" }), "b");
    changes = removeCase(BASE, changes, "c");
    changes = saveCase(BASE, changes, make("d"), null);
    const head: SuiteDocument = {
      ...BASE,
      cases: [make("a", { prompt: "Theirs" }), make("b"), make("c", { prompt: "Theirs" }), make("d", { prompt: "x" })],
    };
    // a: both edited. b: only this side. c: removed here, edited there. d: added on both
    // sides with different text.
    expect(bothChanged(BASE, head, changes)).toEqual(["a", "c", "d"]);
    expect(bothChanged(BASE, BASE, changes)).toEqual([]);
    // Two sides that made the same change have nothing to choose between.
    const same = { ...BASE, cases: [make("a", { prompt: "Mine" }), make("b"), make("d")] };
    expect(bothChanged(BASE, same, changes)).toEqual([]);
  });

  // Fails if a re-applied removal throws, or puts back a case the head no longer holds.
  it("drops a remove of a case the head no longer holds", () => {
    const changes = removeCase(BASE, NO_CHANGES, "b");
    const head = { ...BASE, cases: [make("a"), make("c")] };
    expect(ids(applyChanges(head, changes))).toEqual(["a", "c"]);
    expect(rebase(head, changes)).toEqual(NO_CHANGES);
  });

  // Fails if the changes shown after a conflict are not the ones the next publish makes:
  // a change the head already holds is still counted, or an add of an id the head holds
  // is still called an add.
  it("reads the changes again on a newer head", () => {
    let changes = saveCase(BASE, NO_CHANGES, make("d"), null);
    changes = saveCase(BASE, changes, make("b", { prompt: "Mine" }), "b");
    changes = { ...changes, keys: { added: ["billing/tax"], removed: ["billing/refund-window"] } };
    const head: SuiteDocument = {
      memory_keys: ["billing/tax"],
      memory_key_prefixes: [],
      cases: [make("a"), make("d", { prompt: "Theirs" })],
    };
    const again = rebase(head, changes);
    expect(again.cases.map((c) => [c.case_id, c.change])).toEqual([
      ["d", "edit"],
      ["b", "add"],
    ]);
    expect(again.keys).toEqual({ added: [], removed: [] });
    expect(applyChanges(head, again)).toEqual(applyChanges(head, changes));
  });

  // Fails if undoing a change leaves it counted: Publish would offer to send nothing.
  it("a change taken back is no change", () => {
    let changes = saveCase(BASE, NO_CHANGES, make("a", { prompt: "Reworded" }), "a");
    changes = saveCase(BASE, changes, BASE.cases[0], "a");
    expect(changes).toEqual(NO_CHANGES);
    changes = saveCase(BASE, changes, make("d"), null);
    // A case not published yet takes another id, and is then removed without a trace.
    changes = saveCase(BASE, changes, make("d2"), "d");
    expect(changes.cases.map((c) => c.case_id)).toEqual(["d2"]);
    expect(removeCase(BASE, changes, "d2")).toEqual(NO_CHANGES);
    const keys = setName(BASE.memory_keys, NO_CHANGES.keys, "billing/refund-window", false);
    expect(keys).toEqual({ added: [], removed: ["billing/refund-window"] });
    expect(setName(BASE.memory_keys, keys, "billing/refund-window", true)).toEqual(NO_CHANGES.keys);
  });

  // Fails if the page sends what the server refuses for a reason the page can see: a
  // malformed or repeated id, a kind without its field, or a covering suite with no case.
  it("refuses a case or a document the server would", () => {
    expect(caseErrors(make("ok.id:1-x"), ["a"])).toEqual({});
    expect(caseErrors(make("has space"), [])).toHaveProperty("case_id");
    expect(caseErrors(make(""), [])).toHaveProperty("case_id");
    expect(caseErrors(make("a"), ["a", "b"]).case_id).toBe("Another case of this suite has this id.");
    expect(caseErrors(make("x", { prompt: "  " }), [])).toHaveProperty("prompt");
    expect(caseErrors(make("x", { expectation: " " }), [])).toHaveProperty("expectation");
    expect(caseErrors(make("x", { kind: "decline", expectation: "" }), [])).toEqual({});
    expect(caseErrors(make("x", { kind: "must_not_state", expectation: "" }), [])).toEqual({
      withdrawn: "Enter the statement the answer must not make.",
    });
    expect(documentProblem({ ...BASE, cases: [] })).toBe("A suite that covers a key holds at least one case.");
    expect(documentProblem({ memory_keys: [], memory_key_prefixes: [], cases: [] })).toBeNull();
    expect(documentProblem(BASE)).toBeNull();
  });
});
