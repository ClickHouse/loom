// Finding, joining and leaving a namespace, and its guide, behind the `api.ts` barrel.
// The namespace reads the shell makes (`listMine`, `markNamespaceSeen`) stay in `api.ts`.
import { post } from "../api";
import type {
  BrowseEntry,
  GuideRevision,
  GuideSaveResult,
  HistoryCoverage,
  JoinResponse,
  NamespaceGuide,
  RequestOpts,
} from "../api";

/** What a read of `namespace` at the times given can answer for: where its memory
 *  history starts, the retention window, whether the time is settled, and the level of
 *  each kind of content. It reads no content. With no time it answers for now; `since`,
 *  with `until`, asks about a period in place of an instant. */
export async function namespaceHistoryCoverage(
  org: string,
  namespace: string,
  opts: { known_as_of?: string; as_of?: string; since?: string; until?: string } & RequestOpts = {},
): Promise<HistoryCoverage> {
  const body: Record<string, unknown> = { org, namespace };
  if (opts.known_as_of) body["known_as_of"] = opts.known_as_of;
  if (opts.as_of) body["as_of"] = opts.as_of;
  if (opts.since) body["since"] = opts.since;
  if (opts.until) body["until"] = opts.until;
  return post<HistoryCoverage>("/v1/namespace.history_coverage", body, opts.signal);
}

export async function browseNamespaces(
  org: string,
  opts: { query?: string; limit?: number; kinds?: string[]; includeClosed?: boolean } & RequestOpts = {},
): Promise<BrowseEntry[]> {
  const body: Record<string, unknown> = { org };
  if (opts.query) body["query"] = opts.query;
  if (opts.limit) body["limit"] = opts.limit;
  if (opts.kinds && opts.kinds.length) body["kinds"] = opts.kinds;
  if (opts.includeClosed) body["include_closed"] = true;
  const r = await post<{ rows: BrowseEntry[] }>("/v1/namespace.browse", body, opts.signal);
  return r.rows;
}

/** The guide's revisions, newest first, the current one among them. */
export async function guideHistory(
  org: string,
  namespace: string,
  limit: number,
  opts: RequestOpts = {},
): Promise<GuideRevision[]> {
  const r = await post<{ revisions: GuideRevision[] }>(
    "/v1/namespace.guide_history",
    { org, namespace, limit },
    opts.signal,
  );
  return r.revisions;
}

/** The current guide, or the past `revision` asked for: `found` is false for one that
 *  cleared the guide or is not recorded. */
export async function getNamespaceGuide(
  org: string,
  namespace: string,
  opts: { revision?: number } & RequestOpts = {},
): Promise<NamespaceGuide> {
  const body = { org, namespace, ...(opts.revision ? { revision: opts.revision } : {}) };
  return post<NamespaceGuide>("/v1/namespace.guide_get", body, opts.signal);
}

export async function saveNamespaceGuide(
  org: string,
  namespace: string,
  edit: { content: string; summary?: string; note: string; expected_revision: number },
): Promise<GuideSaveResult> {
  return post<GuideSaveResult>("/v1/namespace.guide_set", { org, namespace, ...edit });
}

export async function joinNamespace(
  org: string,
  namespace: string,
  opts: { role?: "viewer" | "writer" | "admin" } = {},
): Promise<JoinResponse> {
  const body: Record<string, unknown> = { org, namespace };
  if (opts.role) body.role = opts.role;
  return post<JoinResponse>("/v1/namespace.join", body);
}

/** Withdraw the caller's own pending elevation request. Keeps their
 *  base grant (typically viewer) intact; only clears pending_role. */
export async function cancelNamespaceRequest(
  org: string,
  namespace: string,
): Promise<{ cancelled: boolean; namespace: string; cleared_role: string | null; cancelled_at: string | null }> {
  return post("/v1/namespace.cancel_request", { org, namespace });
}

/** Give up the caller's own membership of a namespace (their grant is
 *  revoked; nothing else changes). Used by the Code view's Leave. */
export async function leaveNamespace(org: string, namespace: string): Promise<{ left: boolean; namespace: string }> {
  return post("/v1/namespace.leave", { org, namespace });
}
