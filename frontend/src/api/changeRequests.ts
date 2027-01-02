// The Review queue's Suggestions tab: the changes agents ask a person to make to pinned and
// protected memories, listed and decided. The types hold the fields of
// `server/memory/api/models_change_requests.py` the tab reads. Only the tab imports this
// module, so it loads with the tab's chunk; `api/reviewWork.ts` counts the cards.
import { post, type RequestOpts } from "../api";
import { ApiError } from "../lib/errors";

type Scope = { org: string; namespace: string };

/** The memory as it is now, which a decision is bound to. */
export interface CurrentMemory {
  value?: unknown;
  /** A high-sensitivity memory: its text is not sent, nor is what agents ask to write over it. */
  withheld?: boolean;
  /** The version, as a decision sends it back: a JavaScript number would round it. */
  version_text: string;
  changed_by?: string;
  changed_at?: string | null;
}

/** One change asked of a memory. */
export interface ChangeSuggestion {
  fingerprint: string;
  /** `text`, or a change with no new text (`delete`, `unpin`, …). */
  action: string;
  value?: unknown;
  reason?: string;
  asked: number;
  agents: number;
  /** The last agent that asked; "" when it named itself nowhere. */
  asked_agent?: string;
  asked_at: string;
  /** Who changed the memory's text after that agent read it, and when; null while the text
   *  is the one it read. */
  changed_by?: string;
  changed_at?: string | null;
}

/** A memory and the changes asked of it, newest first. */
export interface ChangeRequest {
  memory_id: string;
  memory_key: string;
  current: CurrentMemory;
  suggestions: ChangeSuggestion[];
  /** How many more changes are asked of it than are listed. */
  more_suggestions?: number;
  /** Whether the caller is a person who may write to the namespace. */
  may_decide?: boolean;
}

export interface ChangeRequestsPage {
  cards?: ChangeRequest[];
  total?: number;
  next_cursor?: string;
  /** More memories wait than the list holds: it holds the ones asked about last. */
  truncated?: boolean;
}

/** The most memories one `memory.change_requests` call lists. */
export const LIST_MAX = 100;

/** POST /v1/memory.change_requests: a page of the memories agents ask to change, the one
 *  asked about last first, read with sequential consistency with `fresh`, as a read after a
 *  decision asks. */
export function listChangeRequests(
  { org, namespace }: Scope,
  page: { limit: number; cursor?: string; fresh?: boolean },
  opts: RequestOpts = {},
): Promise<ChangeRequestsPage> {
  return post<ChangeRequestsPage>("/v1/memory.change_requests", { org, namespace, ...page }, opts.signal);
}

/** POST /v1/memory.change_request_decide: accept a new text as the caller's own change, or
 *  reject a change, on the version the caller read. `decided` is false when the change no
 *  longer waited. */
export function decideChangeRequest(
  { org, namespace }: Scope,
  decision: { memory_id: string; fingerprint: string; decision: "accept" | "reject"; if_version: string },
): Promise<{ decided: boolean }> {
  return post<{ decided: boolean }>("/v1/memory.change_request_decide", { org, namespace, ...decision });
}

/** The memory as it is now, from the refusal of a decision on an older version of it; null
 *  for any other failure. */
export function movedTo(err: unknown): CurrentMemory | null {
  return err instanceof ApiError && err.code === "MEMORY_MOVED" ? (err.detail.current as CurrentMemory) : null;
}
