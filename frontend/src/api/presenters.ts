// Presenting your own connected account to an observed source: the sources you may present
// to (knowledge.source.list with `presentable`) and the present or stop itself
// (knowledge.source.presenter_set), which only your own sign-in session may call.
import { post, type RequestOpts } from "../api";
import { requireApplied } from "../lib/notApplied";

/** Your presenter state on a source: '' when you never presented to it. */
export type PresenterState = "presenting" | "waiting" | "stopped" | "";

/** Your first listing since you presented: '' when you never presented. */
export type FirstListingState = "in_progress" | "complete" | "failed" | "";

/** An observed source on a collection you read. A server a release behind answers no
 *  listing fields. */
export interface PresentableSource {
  id: string;
  name: string;
  kind: string;
  namespace: string;
  presenter_state: PresenterState;
  /** The current notice's version, which a present echoes. */
  notice_version: number;
  /** Your first listing since you presented, while you present; '' while you wait. */
  first_listing_state?: FirstListingState;
  /** When your last complete listing started. Its items are stored under your presenter
   *  set; an observed source's copies answer no read in this build. */
  readable_from?: string | null;
  /** Items your last complete listing holds that the source stores. */
  readable_count?: number;
  /** Items no other presenter lists, held back unstored because you did not opt in, or
   *  because the source does not offer the opt-in. */
  held_back_count?: number;
  single_presenter_opt_in?: boolean;
  /** Whether the source offers the opt-in to storing the items no other presenter lists. */
  single_presenter_offered?: boolean;
}

export interface PresentableList {
  presentable: PresentableSource[];
  /** The notice a person reads before presenting. */
  notice: string;
}

/** The observed sources on every collection you read. `namespace` is one you read, which
 *  the list's authorization takes. A server that ignores `presentable` throws
 *  NotAppliedError, never its namespace's sources in their place. */
export async function listPresentable(
  org: string,
  namespace: string,
  opts: RequestOpts = {},
): Promise<PresentableList> {
  const answer = requireApplied(
    "knowledge.source.list",
    await post<{ presentable?: PresentableSource[] | null; presenter_notice?: string | null; ignored_args?: string[] }>(
      "/v1/knowledge.source.list",
      { org, namespace, presentable: true },
      opts.signal,
    ),
    ["presentable"],
  );
  return { presentable: answer.presentable ?? [], notice: answer.presenter_notice ?? "" };
}

export interface PresenterSetResult {
  source_id: string;
  namespace: string;
  presenter_state: PresenterState;
  notice_version: number;
  consented_at: string;
  changed: boolean;
}

export interface PresentOpts extends RequestOpts {
  /** Store the items no other presenter lists, or that the provider reports private to
   *  one person: each is read through your presence alone. A stop sends none. */
  singlePresenterOptIn?: boolean;
}

/** Present to a source under the notice version you were shown, or stop presenting. */
export function setPresenting(
  org: string,
  sourceId: string,
  present: boolean,
  noticeVersion: number,
  opts: PresentOpts = {},
): Promise<PresenterSetResult> {
  const body = present
    ? {
        org,
        source_id: sourceId,
        present,
        notice_version: noticeVersion,
        single_presenter_opt_in: !!opts.singlePresenterOptIn,
      }
    : { org, source_id: sourceId, present };
  return post("/v1/knowledge.source.presenter_set", body, opts.signal);
}
