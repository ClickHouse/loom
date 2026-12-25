// The page can count both kinds together. The sidebar leaves them out of its badge.
import { post } from "../api";

export const SUGGESTION_KIND = "link_suggestion";
export const ENTITY_SUGGESTION_KIND = "entity_suggestion";
export type SuggestionCounts = { links: number | null; entities: number | null };

/** An older server that does not know the kind makes none. An omitted answer is unknown. */
export async function countSuggestions(
  scope: { org: string; namespace: string },
  fresh: boolean,
  entityAdmin: boolean,
): Promise<SuggestionCounts> {
  const r = await post<{
    kinds?: { kind: string; total: number; open_total?: number | null }[];
    unknown_kinds?: string[];
  }>("/v1/namespace.worklist", {
    org: scope.org,
    namespace: scope.namespace,
    kinds: entityAdmin ? [SUGGESTION_KIND, ENTITY_SUGGESTION_KIND] : [SUGGESTION_KIND],
    count_only: true,
    ...(fresh ? { fresh: true } : {}),
  });
  const count = (kind: string) => {
    if (r.unknown_kinds?.includes(kind)) return 0;
    const row = r.kinds?.find((k) => k.kind === kind);
    if (!row) return null;
    return kind === ENTITY_SUGGESTION_KIND ? (row.open_total ?? row.total) : row.total;
  };
  return { links: count(SUGGESTION_KIND), entities: entityAdmin ? count(ENTITY_SUGGESTION_KIND) : null };
}
