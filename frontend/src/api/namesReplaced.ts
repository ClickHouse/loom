// A memory that names something a replaced or set-aside decision was about: what the drawer's
// read carries (`names_replaced`) and the Review queue's list of such memories. The types
// mirror `server/memory/api/models_replaced.py` and `server/identity/api/models_worklist.py`.
import { post } from "../api";
import type { RequestOpts } from "../api";

/** One name a memory uses that a decision was about, and the decision to open: the memory
 *  that took its place, or itself when its own text changed or it was set aside. */
export interface NamesReplaced {
  /** The name as the memory writes it, and as the decision wrote it. */
  name: string;
  about: string;
  /** `replaced` or `set_aside`; a kind a newer server sends is any other string. */
  change: string;
  changed_at: string;
  namespace: string;
  memory_key: string;
  memory_id: string;
  agent: string;
  user_id: string;
  session_id: string;
  /** The same as one line in Loom's words. */
  text: string;
}

/** One `names_replaced` worklist entry: a memory under the newest decision that marks it. */
export interface NamesReplacedEntry {
  kind: string;
  target_key: string;
  /** The memory's id. */
  ref: string;
  agent: string;
  user_id: string;
  session_id: string;
  replaced: NamesReplaced;
}

export interface NamesReplacedPage {
  entries: NamesReplacedEntry[];
  /** More memories wait than `entries` holds, or the read stopped before it found them all. */
  cut: boolean;
  /** A server a release behind does not know the kind. */
  unknownKind: boolean;
  /** The kind was not read: why (`unavailable`, `role`). */
  failed: string | null;
}

const KIND = "names_replaced";

/** POST /v1/namespace.worklist for the memories that name something of a replaced decision:
 *  the first 100, those of one decision together, the newest replacement first. */
export async function listNamesReplaced(
  scope: { org: string; namespace: string },
  opts: RequestOpts = {},
): Promise<NamesReplacedPage> {
  const r = await post<{
    kinds?: { kind: string; total: number; capped?: boolean }[];
    entries?: NamesReplacedEntry[];
    not_listed?: { kind: string; cause: string }[];
    unknown_kinds?: string[];
  }>("/v1/namespace.worklist", { org: scope.org, namespace: scope.namespace, kinds: [KIND], limit: 100 }, opts.signal);
  const kind = r.kinds?.find((k) => k.kind === KIND);
  const entries = (r.entries ?? []).filter((e) => e.kind === KIND && e.replaced);
  return {
    entries,
    cut: kind?.capped === true || (kind?.total ?? 0) > entries.length,
    unknownKind: (r.unknown_kinds ?? []).includes(KIND),
    failed: r.not_listed?.find((k) => k.kind === KIND)?.cause ?? null,
  };
}
