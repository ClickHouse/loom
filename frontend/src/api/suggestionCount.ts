// The Review queue's count of pending suggestions, which the page's `namespace.worklist`
// read leaves out (`REVIEW_KINDS`): `memory.suggestions` with `count_only`. Apart from
// `api/suggestions.ts`, so the page's count does not load the Suggestions tab's client.
import { post } from "../api";
import { isOpAbsent } from "../lib/opAbsent";

/** The namespace's pending suggestions; 0 from a server a release behind, which makes none.
 *  `fresh` counts with sequential consistency, as the count after a decision asks. */
export async function countSuggestions(scope: { org: string; namespace: string }, fresh = false): Promise<number> {
  try {
    const r = await post<{ total?: number }>("/v1/memory.suggestions", {
      org: scope.org,
      namespace: scope.namespace,
      count_only: true,
      ...(fresh ? { fresh: true } : {}),
    });
    return r.total ?? 0;
  } catch (e) {
    if (isOpAbsent(e)) return 0;
    throw e;
  }
}
