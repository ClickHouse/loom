import { useState } from "react";
import { getMemoryById, type MemoryById } from "../api";
import type { RowRef } from "../api/upstream";
import { useAbortableEffect } from "./hooks";

/** A key alone can resolve to a different writer's memory. */
export function matchesMemoryId(
  row: MemoryById,
  namespace: string,
  memoryId: string,
  key?: string,
  agent?: string,
): row is MemoryById & { agent: string } {
  return (
    row.found &&
    row.namespace === namespace &&
    row.memory_id === memoryId &&
    typeof row.memory_key === "string" &&
    (key === undefined || row.memory_key === key) &&
    typeof row.agent === "string" &&
    (agent === undefined || row.agent === agent)
  );
}

type Owner = Pick<MemoryById, "user_id" | "session_id">;

// An empty user or session denotes the absent one. An empty agent is a distinct writer.
const ownerName = (name?: string) => (name === "" ? "-" : name);

export function sameMemoryOwner(a: Owner, b: Owner) {
  return ownerName(a.user_id) === ownerName(b.user_id) && ownerName(a.session_id) === ownerName(b.session_id);
}

/** Restoring a namespace can leave the same ID under a different namespace. */
export function matchesUpstream(row: MemoryById, namespace: string, ref: RowRef): boolean {
  return matchesMemoryId(row, namespace, ref.memory_id, ref.key, ref.agent) && sameMemoryOwner(row, ref);
}

export const upstreamIdentity = (org: string, namespace: string, ref: RowRef) =>
  JSON.stringify([org, namespace, ref.memory_id, ref.key, ref.agent, ref.user_id, ref.session_id]);

export interface MemoryByIdRead {
  /** Undefined while the read is out or no id is given; null when the id reads nothing, and
   *  after a failed read (`error` says which). */
  row: MemoryById | null | undefined;
  /** The failure of the last read, until `retry` reads again. */
  error: unknown;
  retry: () => void;
}

/** A memory read by its id while `memoryId` is set, for a card that shows it beside another.
 *  The answer never carries a high row's value: such a card shows it as read by key. */
export function useMemoryById(org: string, memoryId: string | undefined): MemoryByIdRead {
  const [answer, setAnswer] = useState<{ id: string; row: MemoryById | null; error: unknown } | null>(null);
  const [again, setAgain] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      if (!memoryId) return;
      setAnswer(null);
      getMemoryById(org, memoryId, { signal, omit_high_value: true })
        .then((r) => live() && setAnswer({ id: memoryId, row: r.found ? r : null, error: null }))
        .catch((error: unknown) => live() && setAnswer({ id: memoryId, row: null, error }));
    },
    [org, memoryId, again],
  );
  const now = memoryId && answer?.id === memoryId ? answer : null;
  return { row: now ? now.row : undefined, error: now?.error ?? null, retry: () => setAgain((n) => n + 1) };
}
