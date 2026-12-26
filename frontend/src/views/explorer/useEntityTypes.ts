import { useState } from "react";
import { entityTypes, type EntityTypes } from "../../api";
import { useAbortableEffect } from "../../lib/hooks";
import { treeOrder } from "../structure/treeOrder";

export interface EntityTypesRead {
  /** The accepted types in tree order, with their counts; null until the read lands. */
  read: EntityTypes | null;
  /** The failed read, null while none failed. */
  error: unknown;
  retry: () => void;
}

/** The namespace's accepted entity types, as the Type facet and the Inspector's type select
 *  offer them, with their counts when `counts` (the facet shows them, the select does not):
 *  read once `wanted` turns true (a first open), so a closed control reads nothing, and
 *  again on `retry` or a namespace switch. */
export function useEntityTypes(
  identity: { org: string; namespace: string },
  wanted: boolean,
  { counts }: { counts: boolean },
): EntityTypesRead {
  const [read, setRead] = useState<EntityTypes | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [attempt, setAttempt] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      if (!wanted) return;
      setRead(null);
      setError(null);
      try {
        const r = await entityTypes(identity, { counts, signal });
        if (live()) setRead({ ...r, types: treeOrder(r.types).map((p) => p.entry) });
      } catch (e) {
        if (live()) setError(e);
      }
    },
    [identity.org, identity.namespace, wanted, counts, attempt],
  );
  return { read, error, retry: () => setAttempt((n) => n + 1) };
}
