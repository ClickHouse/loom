// The Review queue's count of pending suggestions, which `namespace.worklist` does not
// count: `memory.suggestions` with `count_only`. Apart from `api/suggestions.ts`, so the
// page's count does not load the Suggestions tab's client.
import { post } from "../api";
import { isOpAbsent } from "../lib/opAbsent";

/** The namespace's pending suggestions; 0 from a server a release behind, which makes none. */
export async function countSuggestions(scope: { org: string; namespace: string }): Promise<number> {
  try {
    const r = await post<{ total?: number }>("/v1/memory.suggestions", {
      org: scope.org,
      namespace: scope.namespace,
      count_only: true,
    });
    return r.total ?? 0;
  } catch (e) {
    if (isOpAbsent(e)) return 0;
    throw e;
  }
}
