// The Review queue badge's count of labelled outputs: a `count_only` namespace.worklist read
// of their kind alone, for a caller whose whoami says it reviews some
// (`WhoAmI.declassifies`). Apart from `api/labels.ts`: the badge loads at boot, and the
// Labelled outputs tab's client loads with the tab.
import { post } from "../api";

/** The labelled outputs' worklist kind. */
export const LABELLED_KIND = "labelled_output";

/** The labelled outputs waiting for the caller's review that the namespace's worklist
 *  counts; null when the kind was not counted, or by a server a release behind, which
 *  names it in `unknown_kinds`. */
export async function countLabelledOutputs(scope: { org: string; namespace: string }): Promise<number | null> {
  const r = await post<{ kinds?: { kind: string; total: number }[]; unknown_kinds?: string[] }>(
    "/v1/namespace.worklist",
    { org: scope.org, namespace: scope.namespace, kinds: [LABELLED_KIND], limit: 1, count_only: true },
  );
  if (r.unknown_kinds?.includes(LABELLED_KIND)) return null;
  return r.kinds?.find((k) => k.kind === LABELLED_KIND)?.total ?? null;
}
