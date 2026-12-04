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
