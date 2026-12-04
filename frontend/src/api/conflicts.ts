import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

export interface ResolverAcceptItem {
  memory_id: string;
  peer_id: string;
  memory_sha256: string;
  peer_sha256: string;
  suggestion_hash: string;
}

export interface ResolverAcceptResult {
  memory_id: string;
  peer_id: string;
  status: "resolved" | "stale" | "failed";
  reason?: string;
}

/** Accept a bounded batch of current resolver update suggestions. */
export async function acceptResolverSuggestions(
  id: Pick<Identity, "org" | "namespace">,
  items: ResolverAcceptItem[],
  opts: RequestOpts = {},
): Promise<{
  results: ResolverAcceptResult[];
  requested: number;
  resolved: number;
  stale: number;
  failed: number;
}> {
  return post("/v1/conflicts.bulk_accept", { org: id.org, namespace: id.namespace, items }, opts.signal);
}
