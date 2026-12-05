// The conflict rows, their keys, the pairs allowed to differ and the decision on one,
// behind the `api.ts` barrel. The Review queue, the Memories page and the memory drawer call
// them; the count the sidebar polls (`countReview`) stays in `api.ts`.
import { post } from "../api";
import type { AllowlistRow, ConflictRow, Identity, RequestOpts, ResolveDecision } from "../api";

export async function listConflicts(
  id: Pick<Identity, "org" | "namespace">,
  opts: { limit?: number; before_version?: number } & RequestOpts = {},
): Promise<{ rows: ConflictRow[]; next_before_version: number | null }> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    limit: opts.limit || 50,
  };
  if (opts.before_version) body["before_version"] = opts.before_version;
  return post("/v1/conflicts.list", body, opts.signal);
}

/** The conflicted memory keys of a namespace, for the cards' chips
 *  — the same operation with `keys_only`, one FINAL read of the key columns and no value
 *  column. */
export async function conflictKeys(id: Pick<Identity, "org" | "namespace">, opts: RequestOpts = {}): Promise<string[]> {
  const r = await post<{ keys?: string[] | null }>(
    "/v1/conflicts.list",
    { org: id.org, namespace: id.namespace, keys_only: true },
    opts.signal,
  );
  return r.keys ?? [];
}

export async function listAllowlist(
  id: Pick<Identity, "org" | "namespace">,
  opts: { limit?: number } & RequestOpts = {},
): Promise<{ rows: AllowlistRow[] }> {
  return post(
    "/v1/conflicts.allowlist_list",
    {
      org: id.org,
      namespace: id.namespace,
      limit: opts.limit || 100,
    },
    opts.signal,
  );
}

export async function removeAllowlist(
  id: Pick<Identity, "org" | "namespace">,
  memory_key_a: string,
  memory_key_b: string,
  opts: { reason?: string; removed_by?: string } = {},
): Promise<{ removed: boolean }> {
  return post("/v1/conflicts.allowlist_remove", {
    org: id.org,
    namespace: id.namespace,
    memory_key_a,
    memory_key_b,
    reason: opts.reason ?? "",
    removed_by: opts.removed_by ?? "",
  });
}

export async function resolveConflict(
  id: Pick<Identity, "org" | "namespace">,
  memory_id: string,
  decision: ResolveDecision,
  opts: { peer_id?: string; reason?: string; resolved_by?: string } = {},
): Promise<{
  resolved: boolean;
  affected_memory_ids: string[];
  /** The namespace's conflicted count after the writes; absent from a server a release
   *  behind, null when nothing was resolved. */
  total?: number | null;
}> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    memory_id,
    decision,
    reason: opts.reason ?? "",
    resolved_by: opts.resolved_by ?? "",
  };
  if (opts.peer_id) body["peer_id"] = opts.peer_id;
  return post("/v1/conflicts.resolve", body);
}
