// The decision plane's reads a question's panel makes: earlier decisions like it, and the
// decision an answer recorded, read as its memory.chain seed. Mirrors DecisionRow and
// DecisionPrecedentsInput in server/memory/api/models_decision.py; imported by path, so it
// rides in the Tasks chunk.
import { post, type DecisionOrigin, type DecisionPeople, type MemoryById } from "../api";
import { ApiError } from "../lib/errors";
import { isOpAbsent } from "../lib/opAbsent";
import { readChain } from "./chain";
import { getMemoryById } from "./memory";
import type { Caller } from "./tasks";

/** A decision as `DecisionRow` serves it; its people fields beside `decision_maker` are
 *  absent when the record holds none, and from a server a release behind. */
export interface DecisionRow extends DecisionPeople {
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

/** memory.chain's answer for a key with no served row the caller can read. */
const missing = (e: unknown) => e instanceof ApiError && e.code === "NOT_FOUND";

/** The decision recorded under `memoryKey`, as it reads now: the seed of its chain one edge
 *  deep. Null when the key holds no served decision row the caller can read, or no record. */
export async function readDecision(id: Caller, memoryKey: string): Promise<DecisionRow | null> {
  const read = () => readChain(id, memoryKey, { direction: "why", depth: 1 });
  // A replica that serves no memory.chain refuses the read (`isOpAbsent`); sent again, it
  // may reach one that serves the op. A key the caller cannot read answers as a missing one.
  const out = await read()
    .catch((e: unknown) => (isOpAbsent(e) ? read() : Promise.reject(e)))
    .catch((e: unknown) => (missing(e) ? null : Promise.reject(e)));
  return out?.seed_decision ?? null;
}

/** Read the record the reviewer can change by ID. A private decision's key belongs to
 *  its source, so reading the collection's chain can miss it or find a different row. */
export async function readDecisionForReview(
  target: Caller & {
    memoryId: string;
    memoryKey: string;
    contentSha256: string;
  },
): Promise<
  | (NonNullable<MemoryById["review_text"]> & DecisionPeople & { version_text: string; review_record_version: string })
  | null
> {
  const row = await getMemoryById(target.org, target.memoryId, { include_review_text: true });
  if (
    !row.found ||
    row.memory_type !== "decision" ||
    row.memory_id !== target.memoryId ||
    row.namespace !== target.namespace ||
    row.memory_key !== target.memoryKey ||
    !target.contentSha256 ||
    row.content_sha256 !== target.contentSha256 ||
    typeof row.version_text !== "string" ||
    !/^\d+$/.test(row.version_text) ||
    typeof row.review_record_version !== "string" ||
    !/^[a-f0-9]{64}$/.test(row.review_record_version) ||
    !row.review_actions?.includes("correct") ||
    !row.review_text
  )
    return null;
  const { owner, decision_maker, due } = row;
  return {
    ...row.review_text,
    owner,
    decision_maker,
    due,
    version_text: row.version_text,
    review_record_version: row.review_record_version,
  };
}
