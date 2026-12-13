/** The calls of the living-documents views: the confirm, a document's automatic-anchor
 *  switch, its anchors, its stale history and the repositories its namespace describes.
 *  Not re-exported by `api.ts`, so they load with the views that make them. */
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";
import type { ConfirmAnswer, ConfirmIn, DocumentAnchors, MarkOut, MetadataAnswer, RepoAnchorTotals } from "./knowledge";

/** The bounds of a confirm as `knowledge.update_metadata` takes it: its note's length, and
 *  how many sections one call confirms. */
export const CONFIRM_NOTE_MAX = 500;
export const CONFIRM_MAX = 50;

/** POST /v1/knowledge.update_metadata with `confirm`: close the marks of `confirm`'s
 *  sections, each at the commit read, with the person's note. All or nothing: a section
 *  whose code changed again since its commit is a conflict and nothing is written. */
export async function confirmSections(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
  body: { confirm: ConfirmIn[]; note: string; expected_revision?: number },
): Promise<ConfirmAnswer> {
  return post("/v1/knowledge.update_metadata", {
    org: id.org,
    namespace: id.namespace,
    source_uri: sourceUri,
    confirm: body.confirm,
    note: body.note,
    client_channel: "dashboard",
    ...(body.expected_revision ? { expected_revision: body.expected_revision } : {}),
  });
}

/** POST /v1/knowledge.update_metadata with `auto_anchors`: turn the names the document writes
 *  as code into anchors, or stop, over the revision read (none sent for revision 0, which
 *  no `expected_revision` names). */
export async function setAutoAnchors(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
  body: { auto_anchors: boolean; expected_revision: number },
): Promise<MetadataAnswer> {
  return post("/v1/knowledge.update_metadata", {
    org: id.org,
    namespace: id.namespace,
    source_uri: sourceUri,
    auto_anchors: body.auto_anchors,
    client_channel: "dashboard",
    ...(body.expected_revision ? { expected_revision: body.expected_revision } : {}),
  });
}

/** POST /v1/knowledge.outline: the document's anchors, its warnings and its automatic-anchor
 *  switch. */
export async function documentAnchors(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
  opts: RequestOpts = {},
): Promise<DocumentAnchors> {
  return post("/v1/knowledge.outline", { org: id.org, namespace: id.namespace, source_uri: sourceUri }, opts.signal);
}

/** Every episode of a document's marks, newest first (`knowledge.inspect`'s
 *  `stale_history` for the one document); null when the server serves none. */
export async function staleHistory(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
  opts: RequestOpts = {},
): Promise<{ marks: MarkOut[]; more: boolean } | null> {
  const r = await post<{ listed: { stale_history?: MarkOut[] | null; stale_history_more?: boolean }[] }>(
    "/v1/knowledge.inspect",
    { org: id.org, namespace: id.namespace, source_uri: sourceUri },
    opts.signal,
  );
  const doc = r.listed[0];
  return doc?.stale_history ? { marks: doc.stale_history, more: doc.stale_history_more ?? false } : null;
}

/** The repositories a namespace's documents describe, each with its check state and 30-day
 *  trend (`knowledge.inspect` with no sample); [] from a server that serves none. */
export async function repositoryChecks(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts = {},
): Promise<RepoAnchorTotals[]> {
  const r = await post<{ repositories?: RepoAnchorTotals[] }>(
    "/v1/knowledge.inspect",
    { org: id.org, namespace: id.namespace, sample_limit: 0 },
    opts.signal,
  );
  return r.repositories ?? [];
}
