// The `memory.definitions.*` client, imported from here rather than through the `api.ts`
// barrel: only the Review queue's Definitions tab calls it.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

/** A name a governed definition loses to another governed definition that holds it. */
export interface LostName {
  /** The name as its definition writes it. */
  name: string;
  /** The key of the definition that serves the name. */
  winner: string;
}

export interface DefinitionEntry {
  memory_key: string;
  promoted_at: string;
  /** Past the ceiling: its source is not read, so it carries no term, verdict or names. */
  capped: boolean;
  term: string | null;
  aliases: string[];
  verdict: "governed" | "lapsed" | null;
  /** Why a lapsed one lapsed. A string, so a reason a newer server adds still renders. */
  lapse_reason: string | null;
  lost: LostName[];
}

export interface DefinitionList {
  /** The namespace's live shared definitions, those past the ceiling included. */
  count: number;
  /** How many of the most recently shared are checked. */
  ceiling: number;
  /** At most twice the ceiling, the most recently shared first. */
  definitions: DefinitionEntry[];
}

/** POST /v1/memory.definitions.list (admin): the namespace's shared definitions, each with
 *  whether it is governed. */
export async function listDefinitions(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts = {},
): Promise<DefinitionList> {
  return post<DefinitionList>("/v1/memory.definitions.list", { org: id.org, namespace: id.namespace }, opts.signal);
}

/** One live namespace-wide definition that holds a disputed name. */
export interface DefinitionClaim {
  memory_key: string;
  memory_id: string;
  version: number;
  content_sha256: string;
  /** As the definition writes them. */
  term: string;
  aliases: string[];
  /** The definition's `body`; null when it has none, and it is then compared by its whole value. */
  body: string | null;
}

export interface DefinitionDispute {
  /** Every name (case and spacing folded, sorted) exactly these definitions hold. */
  names: string[];
  /** Two or more, by key. */
  claims: DefinitionClaim[];
}

export interface DefinitionDisputes {
  disputes: DefinitionDispute[];
  /** Live namespace-wide definitions whose names were compared. */
  compared: number;
  /** Live rows under a definition key that were not compared. */
  skipped: number;
  /** More definitions exist than were compared. */
  capped: boolean;
  /** Names two or more definitions hold whose text was not read. */
  unread_names: string[];
}

/** POST /v1/memory.definitions.disputes (viewer): the names whose current definitions in the
 *  namespace differ, each with the definitions that disagree. */
export async function listDefinitionDisputes(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts = {},
): Promise<DefinitionDisputes> {
  return post<DefinitionDisputes>(
    "/v1/memory.definitions.disputes",
    { org: id.org, namespace: id.namespace },
    opts.signal,
  );
}
