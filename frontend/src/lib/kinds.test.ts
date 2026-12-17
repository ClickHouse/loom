import { describe, expect, it } from "vitest";
import type { KindState, SetAside } from "../api/kinds";
import { isKind, kindLabel, pursuit, setAsideWords } from "./kinds";

// The cases of tests/unit/test_served_label.py: the dashboard prints the label the server's
// lines print for the same state.
const state = (kind: KindState["kind"], over: Partial<KindState> = {}): KindState => ({
  kind,
  status: "",
  status_by: "",
  status_on: "",
  ...over,
});
const aside = (reason: SetAside["reason"], note = "", on = "2026-12-15"): Pick<KindState, "set_aside"> => ({
  set_aside: { reason, note, on },
});
const refuted = { status: "refuted", status_by: "exp:latency-run", status_on: "2026-12-14" };

describe("kindLabel", () => {
  it("prints each label as the server does", () => {
    expect(kindLabel(state("hypothesis", refuted))).toBe("(refuted by exp:latency-run, 14 Dec)");
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: "writer" }))).toBe("(refuted by its writer, 14 Dec)");
    expect(kindLabel(state("experiment", { status: "done", ...aside("priority", "", "2026-12-14") }))).toBe(
      "(set aside: priorities changed, 14 Dec)",
    );
    expect(kindLabel(state("decision", { status: "decided", ...aside("constraint", "infra budget cut") }))).toBe(
      '(set aside: a constraint, "infra budget cut", 15 Dec)',
    );
    expect(kindLabel(state("requirement", aside("premise", "hyp:x")))).toBe(
      '(set aside: a premise changed, "hyp:x", 15 Dec)',
    );
  });

  it("prints the note's first words for reason other", () => {
    const note = 'the vendor (acme) dropped "support" for this whole product line';
    expect(kindLabel(state("requirement", aside("other", note)))).toBe(
      '(set aside: "the vendor acme dropped support for this…", 15 Dec)',
    );
    expect(kindLabel(state("requirement", aside("other", "out of budget", "")))).toBe('(set aside: "out of budget")');
    expect(kindLabel(state("requirement", aside("other", "x".repeat(50), "")))).toBe(
      `(set aside: "${"x".repeat(40)}…")`,
    );
    expect(kindLabel(state("hypothesis", { status: "open", ...aside("priority", note, "") }))).toBe(
      '(set aside: priorities changed, "the vendor acme dropped support for this…")',
    );
  });

  it("cuts a long key with an ellipsis", () => {
    const key = `exp:${"k".repeat(80)}`;
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: key }))).toBe(
      `(refuted by ${key.slice(0, 60)}…, 14 Dec)`,
    );
    const whole = `exp:${"k".repeat(56)}`;
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: whole }))).toBe(`(refuted by ${whole}, 14 Dec)`);
  });

  it("folds the whitespace Python's str.split() folds", () => {
    // U+FEFF is no space to Python, so it is dropped as a format character; U+001F is one.
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: "exp:a\ufeffb" }))).toBe(
      "(refuted by exp:ab, 14 Dec)",
    );
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: "exp:a\u001fb" }))).toBe(
      "(refuted by exp:a b, 14 Dec)",
    );
    expect(kindLabel(state("requirement", aside("other", "infra\u001fbudget\ufeffcut")))).toBe(
      '(set aside: "infra budgetcut", 15 Dec)',
    );
  });

  it("prints nothing for a row that is pursued, or of no kind", () => {
    expect(kindLabel(state("hypothesis", { status: "supported", status_by: "exp:a", status_on: "2026-12-14" }))).toBe(
      "",
    );
    expect(kindLabel(state("experiment", { status: "planned" }))).toBe("");
    expect(kindLabel(undefined)).toBe("");
  });
});

describe("setAsideWords", () => {
  it("reads a refuted row's set-aside, which the refuted label hides", () => {
    const both = state("hypothesis", { ...refuted, ...aside("scope") });
    expect(kindLabel(both)).toBe("(refuted by exp:latency-run, 14 Dec)");
    expect(setAsideWords(both)).toBe("set aside: out of scope, 15 Dec");
    expect(setAsideWords(state("hypothesis", refuted))).toBe("");
    expect(setAsideWords(null)).toBe("");
  });
});

describe("pursuit", () => {
  it("follows record_kinds.pursuit: refuted wins over set aside", () => {
    expect(pursuit(state("hypothesis", refuted))).toBe("refuted");
    expect(pursuit(state("hypothesis", { ...refuted, ...aside("scope") }))).toBe("refuted");
    expect(pursuit(state("hypothesis", { status: "open", ...aside("scope") }))).toBe("set_aside");
    expect(pursuit(state("decision", { status: "decided", ...aside("premise", "hyp:x") }))).toBe("set_aside");
    // Only a hypothesis is refuted; an experiment's status is planned or done.
    expect(pursuit(state("experiment", { status: "refuted" }))).toBe("");
    expect(pursuit(state("hypothesis", { status: "supported" }))).toBe("");
    expect(pursuit(undefined)).toBe("");
  });
});

describe("isKind", () => {
  it("takes the four kinds and no other type", () => {
    for (const kind of ["requirement", "hypothesis", "experiment", "decision"]) expect(isKind(kind)).toBe(true);
    for (const other of ["semantic", "definition", "", null, undefined]) expect(isKind(other)).toBe(false);
  });
});
