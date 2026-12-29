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
    // A poll already on screen when the reviewer clicked cannot answer this check.
    readonly countedThrough: number,
    readonly phase: "checking" | "answered" | "incomplete" = "checking",
    readonly fallback?: KindCount,
    // A refused check may leave only the counts a later poll authorized.
    readonly newerPoll: ReviewWork | "failed" = "failed",
  ) {}

  afterPoll(
    prior: ReviewWork,
    work: ReviewWork | "failed",
    poll: number,
    pending: number | undefined,
    latest: number,
  ): ReviewSnapshot | "failed" | null {
    const held = prior.counts.names_replaced;
    const older = poll < this.order;
    const restricted = work !== "failed" && work.hidden.includes("names_replaced");
    // Two polls can overlap a manual check. Only the newest poll sets other
    // counts, but either can supply a missing count for earlier decisions.
    if (older && this.phase !== "answered" && poll > this.countedThrough && work !== "failed" && !restricted) {
      const found = work.counts.names_replaced;
      if (usableEarlierCount(found)) {
        const check = new EarlierCheck(this.order, this.decisions, poll, this.phase, found, this.newerPoll);
        return withEarlierCount(poll < latest ? prior : work, check, this.phase === "checking" ? held : found);
      }
    }
    if (poll < latest) return null;
    if (restricted) return work;
    if (older) return work === "failed" ? null : withEarlierCount(work, this, held);
    // The poll started during the retry, or the retry is still available.
    // Replace the count only when the poll has an answer.
    if (pending === this.order || (held?.capped && !held.n)) {
      const next: ReviewWork = work === "failed" ? { counts: {}, hidden: prior.hidden, unknown: [] } : work;
      if (!usableEarlierCount(next.counts.names_replaced)) {
        const check =
          this.phase === "checking"
            ? new EarlierCheck(this.order, this.decisions, this.countedThrough, this.phase, this.fallback, work)
            : this;
        return withEarlierCount(next, check, held);
      }
    }
    return work;
  }
}

/** A decision or a later conclusive poll supersedes the manual check. */
export async function recheckEarlierCount(id: Pick<Identity, "org" | "namespace">): Promise<void> {
  const scope = `${id.org}/${id.namespace}`;
  const { reviewWork, reviewDecisions, reviewPolls } = useStore.getState();
  const initial = reviewWork[scope];
  if (!initial || initial === "failed" || !initial.counts.names_replaced || initial.hidden.includes("names_replaced"))
    return;
  // The same request can still be in flight when the reviewer returns from another page.
  if (initial.earlierCheck?.phase === "checking" && initial.earlierCheck.decisions === reviewDecisions) return;
  const order = nextReviewRead();
  useStore.setState({
    reviewWork: {
      ...reviewWork,
      [scope]: { ...initial, earlierCheck: new EarlierCheck(order, reviewDecisions, reviewPolls[scope] ?? 0) },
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
  const check = work.earlierCheck;
  if (result === "denied") {
    if (poll < order) saveWorklist(scope, order, "failed");
    else if (check?.order === order) saveWorklist(scope, poll, check.newerPoll);
    return;
  }
  if (check?.order !== order || check.phase !== "checking") return;
  const hidden = result?.hidden.includes("names_replaced");
  const count = hidden ? undefined : result?.counts.names_replaced;
  const answered = hidden || usableEarlierCount(count);
  const next = withEarlierCount(
    work,
    new EarlierCheck(order, reviewDecisions, check.countedThrough, answered ? "answered" : "incomplete"),
    answered ? count : (check.fallback ?? work.counts.names_replaced),
  );
  useStore.setState({ reviewWork: { ...state.reviewWork, [scope]: next } });
}
