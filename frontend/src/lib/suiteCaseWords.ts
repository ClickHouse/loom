// A suite case's kind in words: the one table the Regression suites page, its case form
// and the Suite checks of a proposal's review read. It is apart from the case form, so a
// review does not load the form. Rollup may merge a module this small into the boot chunk,
// where no view module may run, so it is not under views/.
import type { SuiteCaseKind } from "../api/suites";

/** A case's kind in words, in the order the counts are read. */
export const KINDS: ReadonlyArray<[SuiteCaseKind, string]> = [
  ["expect", "Expected answer"],
  ["decline", "Should decline"],
  ["must_not_state", "Must not state"],
];
/** A kind this build does not hold shows under the server's name for it. */
export const kindLabel = (kind: string) => KINDS.find(([k]) => k === kind)?.[1] ?? kind;
