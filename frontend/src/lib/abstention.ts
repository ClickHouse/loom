// The lines an answer that abstains lists: what it searched, and each leg of its coverage
// it did not search. Every leg, state and reason word is the coverage vocabulary's
// (./coverageWords, generated from server/core/read_envelope.py), so this module only
// chooses legs. tests/fixtures/abstention_lines.json holds every client to the same lines.
import type { AnswerScope, CoverageLeg } from "../api/assistantChat";
import { legPhrase, NARROWING_REASONS } from "./coverageWords";

// A leg in one of these states served its read.
const SEARCHED: ReadonlySet<string> = new Set(["searched", "partial"]);
// A leg the audience or a label withheld: naming it would tell readers there is something
// they cannot read.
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
    // Semicolons: a source's name may hold a comma.
    searched: scope.searched.length > 0 ? `Searched: ${scope.searched.join("; ")}` : null,
    notSearched: scope.coverage
      .filter(isNotSearched)
      .map((l) => `Not searched: ${legPhrase(l.leg, l.state, l.reason)}`),
  };
}
