// The decision plane's reads a question's panel makes: earlier decisions like it, and the
// decision an answer recorded. Mirrors DecisionRow and DecisionPrecedentsInput in
// server/memory/api/models_decision.py and MemoryChainOutput's seed_decision in
// server/memory/api/models_chain.py; imported by path, so it rides in the Tasks chunk.
import { post, type DecisionOrigin } from "../api";
import { ApiError } from "../lib/errors";
import { isOpAbsent } from "../lib/opAbsent";
import type { Caller } from "./tasks";

export interface DecisionRow {
  memory_key: string;
  namespace?: string;
  scenario: string;
  outcome: string;
  reasoning: string;
  /** The rejected alternatives; absent from a server a release behind. */
  alternatives?: string[];
  decision_maker: string;
  /** When the decision was made: its valid_at (a meeting or chat decision's said time), else
   *  when it was recorded; a server a release behind serves the recorded time. */
  made_at: string;
  /** Where the decision came from; absent from a server a release behind. */
  origin?: DecisionOrigin;
  run_id?: string;
  /** Cosine similarity to the query, on a precedent. */
  similarity?: number;
  answered_via?: string;
  addressed_to?: string;
  /** The record version the row reads; absent from a server a release behind. */
  record_id?: string;
}

export type Precedent = DecisionRow & { similarity: number };

/** The decisions most like `query` in `namespaces` (each one the caller reads), the most
 *  similar first. A server a release behind searches `id.namespace` alone and names
 *  `namespaces` in `ignoredArgs`. */
export async function listPrecedents(
  id: Caller,
  q: { query: string; namespaces: readonly string[]; category: string; topK: number },
): Promise<{ precedents: Precedent[]; ignoredArgs: string[] }> {
  const others = q.namespaces.filter((ns) => ns !== id.namespace);
  const out = await post<{ precedents?: Precedent[]; ignored_args?: string[] }>("/v1/decision.precedents", {
    org: id.org,
    namespace: id.namespace,
    query: q.query,
    category: q.category,
    top_k: q.topK,
    // Sent only when it names another namespace: a server a release behind names it ignored.
    ...(others.length > 0 ? { namespaces: others } : {}),
  });
  return { precedents: out.precedents ?? [], ignoredArgs: out.ignored_args ?? [] };
}

/** memory.chain's answer for a key with no row the caller can read. */
const missing = (e: unknown) => e instanceof ApiError && e.code === "NOT_FOUND";

/** The decision recorded under `memoryKey`, as it reads now: the seed of its chain one edge
 *  deep. Null when there is none, or the caller may not read it. */
export async function readDecision(id: Caller, memoryKey: string): Promise<DecisionRow | null> {
  const read = () =>
    post<{ seed_decision?: DecisionRow | null }>("/v1/memory.chain", {
      org: id.org,
      namespace: id.namespace,
      memory_key: memoryKey,
      direction: "why",
      depth: 1,
    });
  try {
    // A replica a release behind serves no memory.chain, and its 404 carries no code: sent
    // again, the call may reach one that does.
    const out = await read().catch((e: unknown) => (isOpAbsent(e) && !missing(e) ? read() : Promise.reject(e)));
    return out.seed_decision ?? null;
  } catch (e) {
    // A key the caller cannot read answers as a missing one.
    if (missing(e)) return null;
    throw e;
  }
}
