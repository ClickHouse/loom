// The lines an answer's scope gives: for one that abstains, what it searched and each leg
// of its coverage it did not search; for one that wrapped up, what it did not check. Every
// leg, state and reason word is the coverage vocabulary's (./coverageWords, generated from
// server/core/read_envelope.py), so this module only chooses legs.
// tests/fixtures/abstention_lines.json holds every client to the same lines.
import type { AnswerScope, CoverageLeg } from "../api/assistantChat";
import { legPhrase, NARROWING_REASONS } from "./coverageWords";

// A leg in one of these states served its read.
const SEARCHED: ReadonlySet<string> = new Set(["searched", "partial"]);
// A leg withheld from the reader: naming it would tell readers there is something they
// cannot read. `label` is a reason the server gives a withheld count, not a leg; it is here
// so that a leg carrying it is never named either.
const WITHHELD: ReadonlySet<string> = new Set(["audience", "label"]);

/** Whether an abstention lists `leg` as not searched: it served no read, the request did not
 *  narrow it away, and nothing was withheld from it. */
export function isNotSearched(leg: CoverageLeg): boolean {
  if (SEARCHED.has(leg.state) || WITHHELD.has(leg.reason)) return false;
  return !(leg.state === "skipped" && NARROWING_REASONS.has(leg.reason));
}

/** "Searched: a; b" (null when the answer searched nothing), and one "Not searched: <phrase>"
 *  per leg `isNotSearched` keeps, in coverage order. The phrase is the summary sentence's:
 *  "<leg words> (<state words>[: <reason words>])". */
export function abstentionLines(scope: AnswerScope): { searched: string | null; notSearched: string[] } {
  return {
    // Semicolons: an entry joins its sources with commas, and the filters in its
    // parentheses with semicolons, which the parentheses keep apart.
    searched: scope.searched.length > 0 ? `Searched: ${scope.searched.join("; ")}` : null,
    notSearched: scope.coverage
      .filter(isNotSearched)
      .map((l) => `Not searched: ${legPhrase(l.leg, l.state, l.reason)}`),
  };
}

/** "I stopped early; not checked: a; b." with each distinct label of the calls the answer was
 *  refused after it wrapped up, once and in call order, "I stopped early." with none, and null
 *  for an answer that did not wrap up. A label holds fixed words and catalogue names only. */
export function wrapUpLine(scope: AnswerScope): string | null {
  if (!scope.wrappedUp) return null;
  const labels = [...new Set(scope.notChecked.map((n) => n.label))];
  return labels.length > 0 ? `I stopped early; not checked: ${labels.join("; ")}.` : "I stopped early.";
}
