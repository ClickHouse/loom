import type { Identity } from "../api";
import { accessRefused, PartialWorklist, type ReviewWork } from "../api/reviewWork";
import type { EarlierCheck } from "./earlierCheck";
import { useStore } from "./state";
import { forgetShared, sharedReviewWork } from "./sharedReads";

let reviewRead = 0;
export function nextReviewRead() {
  return ++reviewRead;
}

// A sidebar read can join a poll already in flight. Only the request has a start order.
const pollOrder = new WeakMap<Promise<ReviewWork>, { poll: number; pending?: number }>();

export function suggestionCountKey(scope: string, entityAdmin: boolean) {
  return `review_work:suggestions:${entityAdmin}:${scope}`;
}

/** A worklist refusal also invalidates both suggestion reads on this namespace.
 * The queue uses the same order to withhold counts already on the page. */
export function saveWorklist(
  scope: string,
  order: number,
  work: ReviewWork | "failed",
  check?: EarlierCheck,
  refusedAt = 0,
) {
  const prior = useStore.getState().reviewPolls[scope]?.refusal ?? 0;
  if (refusedAt > prior) {
    forgetShared(suggestionCountKey(scope, true));
    forgetShared(suggestionCountKey(scope, false));
  }
  useStore.setState((s) => ({
    reviewWork: { ...s.reviewWork, [scope]: work },
    reviewPolls: { ...s.reviewPolls, [scope]: { order, check, refusal: Math.max(prior, refusedAt) } },
  }));
}

/** The sidebar and queue share each namespace's worklist. An older full read may
 * refresh other counts while a reviewer rechecks earlier decisions. */
export function readReviewCounts(id: Pick<Identity, "org" | "namespace">): Promise<ReviewWork> {
  const { reviewDecisions: asked, reviewWork, reviewPolls } = useStore.getState();
  const scope = `${id.org}/${id.namespace}`;
  const current = reviewWork[scope];
  const checkAtStart = current ? reviewPolls[scope]?.check : undefined;
  let request = sharedReviewWork(id);
  const cached = pollOrder.get(request);
  // A refused manual check can leave an earlier successful read in the cache.
  // A newer poll already in flight is safe for the next visitor to join.
  if (current === "failed" && cached && cached.poll <= (reviewPolls[scope]?.order ?? 0)) {
    forgetShared(`review_work:${scope}`);
    request = sharedReviewWork(id);
  }
  const timing = pollOrder.get(request) ?? {
    poll: nextReviewRead(),
    pending: checkAtStart?.pending ? checkAtStart.order : undefined,
  };
  pollOrder.set(request, timing);
  const { poll, pending } = timing;
  const keep = (work: ReviewWork | "failed", refused = false) => {
    const state = useStore.getState();
    const latest = state.reviewPolls[scope]?.order ?? 0;
    if (state.reviewDecisions !== asked || latest === poll) return;
    const check = state.reviewPolls[scope]?.check;
    if (
      check?.decisions === asked &&
      (poll < check.order || check.order === pending || check.phase === "incomplete") &&
      check.afterPoll(poll, work, refused)
    )
      return;
    if (poll > latest) saveWorklist(scope, poll, work, undefined, refused ? poll : 0);
  };
  return request.then(
    (work) => {
      keep(work);
      return work;
    },
    (e: unknown) => {
      keep(e instanceof PartialWorklist ? e.partial : "failed", accessRefused(e));
      throw e;
    },
  );
}
