// Rechecking one count starts on the Review queue. The sidebar can refresh the
// whole worklist while it runs, even after the reviewer leaves the page.
import type { Identity } from "../api";
import { accessRefused, type KindCount, readReviewWork, type ReviewWork } from "../api/reviewWork";
import { nextReviewRead, saveWorklist, useStore } from "./state";

export interface ReviewSnapshot extends ReviewWork {
  earlierCheck?: EarlierCheck;
}

/** A capped zero says the search ran out of time. A positive floor is still useful. */
export function usableEarlierCount(count: KindCount | undefined): count is KindCount {
  return !!count && (count.n > 0 || !count.capped);
}

/** A role restriction supersedes a count. An incomplete poll may omit it. */
function withEarlierCount(work: ReviewWork, earlierCheck: EarlierCheck, count: KindCount | undefined): ReviewSnapshot {
  const counts = { ...work.counts };
  if (count) counts.names_replaced = count;
  else delete counts.names_replaced;
  return {
    ...work,
    earlierCheck,
    counts,
    unknown: work.unknown.filter((k) => k !== "names_replaced"),
    hidden: !count && !work.hidden.includes("names_replaced") ? [...work.hidden, "names_replaced"] : work.hidden,
  };
}

/** The queue keeps the check with its snapshot. The sidebar can apply a poll
 * to that check without loading this module on every page. */
export class EarlierCheck {
  constructor(
    readonly order: number,
    readonly decisions: number,
    readonly phase: "checking" | "answered" | "incomplete" = "checking",
    readonly fallback?: KindCount,
  ) {}

  afterPoll(
    prior: ReviewWork,
    work: ReviewWork | "failed",
    poll: number,
    pending?: number,
  ): ReviewSnapshot | "failed" | null {
    if (work !== "failed" && work.hidden.includes("names_replaced")) return work;
    const held = prior.counts.names_replaced;
    if (this.order > poll) {
      if (work === "failed") return null;
      // Keep a useful result in reserve until the later retry answers.
      const found = work.counts.names_replaced;
      if (usableEarlierCount(found)) {
        if (this.phase === "checking") {
          const waiting = new EarlierCheck(this.order, this.decisions, "checking", found);
          return withEarlierCount(work, waiting, held);
        }
        if (this.phase === "incomplete") return withEarlierCount(work, this, found);
      }
      return withEarlierCount(work, this, held);
    }
    // The poll started during the retry, or the retry is still available.
    // Replace the count only when the poll has an answer.
    if (pending === this.order || (held?.capped && !held.n)) {
      const next: ReviewWork = work === "failed" ? { counts: {}, hidden: prior.hidden, unknown: [] } : work;
      if (!next.hidden.includes("names_replaced") && !usableEarlierCount(next.counts.names_replaced))
        return withEarlierCount(next, this, held);
    }
    return work;
  }
}

/** A decision or a later conclusive poll supersedes the manual check. */
export async function recheckEarlierCount(id: Pick<Identity, "org" | "namespace">): Promise<void> {
  const scope = `${id.org}/${id.namespace}`;
  const { reviewWork, reviewDecisions } = useStore.getState();
  const initial = reviewWork[scope];
  if (!initial || initial === "failed" || !initial.counts.names_replaced || initial.hidden.includes("names_replaced"))
    return;
  // The same request can still be in flight when the reviewer returns from another page.
  if (initial.earlierCheck?.phase === "checking" && initial.earlierCheck.decisions === reviewDecisions) return;
  const order = nextReviewRead();
  useStore.setState({
    reviewWork: {
      ...reviewWork,
      [scope]: { ...initial, earlierCheck: new EarlierCheck(order, reviewDecisions) },
    },
  });
  const result = await readReviewWork(id, { fresh: true }, ["names_replaced"]).catch((error: unknown) =>
    accessRefused(error) ? ("denied" as const) : null,
  );
  const state = useStore.getState();
  if (state.reviewDecisions !== reviewDecisions) return;
  const poll = state.reviewPolls[scope] ?? 0;
  const work = state.reviewWork[scope];
  if (!work || work === "failed" || (work.earlierCheck && work.earlierCheck.order > order)) return;
  if (result === "denied") {
    if (poll < order || work.earlierCheck?.order === order) saveWorklist(scope, Math.max(poll, order), "failed");
    return;
  }
  const check = work.earlierCheck;
  if (check?.order !== order || check.phase !== "checking") return;
  const hidden = result?.hidden.includes("names_replaced");
  const count = hidden ? undefined : result?.counts.names_replaced;
  const answered = hidden || usableEarlierCount(count);
  const next = withEarlierCount(
    work,
    new EarlierCheck(order, reviewDecisions, answered ? "answered" : "incomplete"),
    answered ? count : (check.fallback ?? work.counts.names_replaced),
  );
  useStore.setState({ reviewWork: { ...state.reviewWork, [scope]: next } });
}
