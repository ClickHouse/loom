// Presenting your own connected account to an observed source: the sources you may present
// to (knowledge.source.list with `presentable`) and the present or stop itself
// (knowledge.source.presenter_set), which only your own sign-in session may call.
import { post, type RequestOpts } from "../api";
import { requireApplied } from "../lib/notApplied";

/** Your presenter state on a source: '' when you never presented to it. */
export type PresenterState = "presenting" | "waiting" | "stopped" | "";

/** An observed source on a collection you read. */
export interface PresentableSource {
  id: string;
  name: string;
  kind: string;
  namespace: string;
  presenter_state: PresenterState;
  /** The current notice's version, which a present echoes. */
  notice_version: number;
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

/** Present to a source under the notice version you were shown, or stop presenting. */
export function setPresenting(
  org: string,
  sourceId: string,
  present: boolean,
  noticeVersion: number,
  opts: RequestOpts = {},
): Promise<PresenterSetResult> {
  const body = present
    ? { org, source_id: sourceId, present, notice_version: noticeVersion }
    : { org, source_id: sourceId, present };
  return post("/v1/knowledge.source.presenter_set", body, opts.signal);
}
