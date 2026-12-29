// Rechecking one count starts on the Review queue. The sidebar can refresh the
// whole worklist while it runs, even after the reviewer leaves the page.
import type { Identity } from "../api";
import { accessRefused, type KindCount, readReviewWork, type ReviewWork } from "../api/reviewWork";
import { useStore } from "./state";
import { nextReviewRead, saveWorklist } from "./reviewCounts";

/** A capped zero says the search ran out of time. A positive floor is still useful. */
export function usableEarlierCount(count: KindCount | undefined): count is KindCount {
  return !!count && (count.n > 0 || !count.capped);
}

/** A role restriction supersedes a count. An incomplete poll may omit it. */
function withEarlierCount(work: ReviewWork, count: KindCount | undefined): ReviewWork {
  const counts = { ...work.counts };
  if (count) counts.names_replaced = count;
  else delete counts.names_replaced;
  return {
    ...work,
    counts,
    unknown: work.unknown.filter((k) => k !== "names_replaced"),
    hidden: count
      ? work.hidden.filter((k) => k !== "names_replaced")
      : work.hidden.includes("names_replaced")
        ? work.hidden
        : [...work.hidden, "names_replaced"],
  };
}

/** Every poll that overlaps one click reports to that click. The snapshot
 * is immutable, even when a newer poll answers while the click is in flight. */
export interface EarlierCheck {
  order: number;
  decisions: number;
  phase: "checking" | "answered" | "incomplete";
  pending: boolean;
  // A retry continues an incomplete check. A later poll can omit this count.
  started: number;
  answeredAt: number;
  limitedAt: number;
  full: ReviewWork | "failed";
  afterPoll: (poll: number, work: ReviewWork | "failed", refused: boolean) => boolean;
}

/** Keep the newest full worklist and the newest usable answer independently.
 * A poll can finish its other counts but run out of time on earlier decisions. */
export async function recheckEarlierCount(id: Pick<Identity, "org" | "namespace">): Promise<void> {
  const scope = `${id.org}/${id.namespace}`;
  const { reviewWork, reviewDecisions: decisions, reviewPolls } = useStore.getState();
  const initial = reviewWork[scope];
  if (!initial || initial === "failed" || initial.hidden.includes("names_replaced")) return;
  const incomplete = initial.counts.names_replaced;
  if (!incomplete?.capped || incomplete.n) return;
  const previous = reviewPolls[scope]?.check;
  const active = previous?.decisions === decisions ? previous : undefined;
  if (active?.pending) return;

  const order = nextReviewRead();
  const started = active?.started ?? order;
  let latest = reviewPolls[scope]?.order ?? 0;
  const start = active?.answeredAt ?? latest;
  let full: ReviewWork | "failed" = active?.full ?? initial;
  let snapshot: ReviewWork | "failed" = initial;
  let pending = true;
  let answer: KindCount | "hidden" | "refused" | undefined;
  let answeredAt = start;
  let limitedAt = active?.limitedAt ?? latest;
  let limited: KindCount = incomplete;

  function current() {
    const now = useStore.getState();
    return (
      now.reviewDecisions === decisions &&
      now.reviewWork[scope] === snapshot &&
      (now.reviewPolls[scope]?.order ?? 0) === latest
    );
  }

  function accept(at: number, work: ReviewWork | "failed", refused: boolean) {
    if (at <= answeredAt) return;
    const count = work === "failed" ? undefined : work.counts.names_replaced;
    if (refused) answer = "refused";
    else if (work !== "failed" && work.hidden.includes("names_replaced")) answer = "hidden";
    else if (count?.capped && !count.n) {
      // A capped zero proves access without displacing a usable count.
      if (at > limitedAt) {
        limited = count;
        limitedAt = at;
      }
      return;
    } else if (usableEarlierCount(count)) answer = count;
    else return;
    answeredAt = at;
  }

  function publish(refusedAt = 0) {
    // An endpoint refusal clears the whole older worklist. A newer authorized
    // read of one kind can restore just that kind, with no other counts.
    const hidden = answer === "hidden" && limitedAt <= answeredAt;
    const found = typeof answer === "object" && (!pending || answeredAt > order) ? answer : undefined;
    // After a refusal only a later authorized read can restore any count.
    // A failed poll is not evidence that access returned.
    if (answer === "refused" && limitedAt <= answeredAt) snapshot = full;
    else {
      const work: ReviewWork = full === "failed" ? { counts: {}, hidden: [], unknown: [] } : full;
      snapshot = withEarlierCount(work, hidden ? undefined : (found ?? limited));
    }
    const count = snapshot !== "failed" && snapshot.counts.names_replaced;
    const phase = count && !usableEarlierCount(count) ? (pending ? "checking" : "incomplete") : "answered";
    const check: EarlierCheck = { order, decisions, pending, phase, afterPoll, started, answeredAt, limitedAt, full };
    saveWorklist(scope, latest, snapshot, check, refusedAt);
  }

  function afterPoll(poll: number, work: ReviewWork | "failed", refused: boolean) {
    if (!current() || poll <= start) return false;
    // Ignore transient failures from before the first click. A second click
    // cannot restore other counts that a later failed poll would clear.
    if (poll < started && work === "failed" && !refused) return true;
    if (poll > latest) {
      latest = poll;
      full = work;
    }
    accept(poll, work, refused);
    publish(refused ? poll : 0);
    return true;
  }

  publish();
  const result = await readReviewWork(id, { fresh: true }, ["names_replaced"]).catch((error: unknown) =>
    accessRefused(error) ? ("refused" as const) : ("failed" as const),
  );
  if (!current()) return;
  pending = false;
  if (result === "refused" && order > latest) {
    latest = order;
    full = "failed";
  }
  accept(order, result === "refused" ? "failed" : result, result === "refused");
  publish(result === "refused" ? order : 0);
}
