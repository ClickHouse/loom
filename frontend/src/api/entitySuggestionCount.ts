// The Review queue's count of open entity suggestions: a `count_only` namespace.worklist read
// of their kind alone, made for a namespace admin, the one role the kind is shown to. The
// page's other worklist read (`REVIEW_KINDS`) leaves it out, as it leaves out the pending
// link suggestions (`api/suggestionCount.ts`). Apart from the tab's client
// (`api/entity.ts`), so only the page loads it.
import { post } from "../api";

/** The entity suggestions' worklist kind, and the Review queue's name for their count. */
export const ENTITY_SUGGESTION_KIND = "entity_suggestion";

/** The namespace's open entity suggestions across its entity kinds: 0 from a server a
 *  release behind, which names the kind in `unknown_kinds`, and null when the kind was not
 *  counted. `fresh` counts with sequential consistency, as the count after a decision asks. */
export async function countEntitySuggestions(
  scope: { org: string; namespace: string },
  fresh = false,
): Promise<number | null> {
  const r = await post<{
    kinds?: { kind: string; total: number; open_total?: number | null }[];
    unknown_kinds?: string[];
  }>("/v1/namespace.worklist", {
    org: scope.org,
    namespace: scope.namespace,
    kinds: [ENTITY_SUGGESTION_KIND],
    count_only: true,
    ...(fresh ? { fresh: true } : {}),
  });
  if (r.unknown_kinds?.includes(ENTITY_SUGGESTION_KIND)) return 0;
  const kind = r.kinds?.find((k) => k.kind === ENTITY_SUGGESTION_KIND);
  return kind ? (kind.open_total ?? kind.total) : null;
}
