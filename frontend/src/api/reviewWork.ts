// What waits in the Review queue: namespace.worklist answers that count every kind and list
// none (`count_only`). The sidebar's badge and the Review queue's tabs both read them, so
// they say the same numbers. Apart from `api/assistant.ts`: the badge loads at boot, and
// the badge importing the assistant's client would put all of it in the boot chunk.
import { post } from "../api";
import type { Identity } from "../api";
import { allows, isMinRole } from "../lib/canCall";
import { ApiError } from "../lib/errors";
import type { HeldRole } from "../lib/namespaceRole";

/** Every kind the Review queue counts, in the worklist's order: the badge sums the kinds the
 *  caller's role settles, and each To decide tab sums its own, so each thing that waits is
 *  counted once. A decision waiting for a person counts under `discussion_decision`, a
 *  departed owner of open decisions under `decision_owner_inactive`, once per person, a
 *  collection's decisions no one can read under `decision_orphaned`, once per collection, and
 *  the private decisions whose owner can no longer read them under
 *  `decision_owner_unadmitted`, once per collection. A server a release behind names the
 *  kinds it does not know in `unknown_kinds`. */
export const REVIEW_KINDS = [
  "conflict",
  "definition_dispute",
  "user_contradicted",
  "misleading_memory",
  "evidence_changed",
  "upstream_changed",
  "stale_section",
  "stale_term",
  "skill_evidence_changed",
  "report",
  "answer_report",
  "stale_verification",
  "review",
  "discussion_decision",
  "decision_owner_inactive",
  "decision_orphaned",
  "decision_owner_unadmitted",
  "proposal",
  "change_request",
  "duplicate",
  "learning",
  "curator_draft",
  "live_operation",
  "skill_draft",
  "document_draft",
  "suite_draft",
  "extractor_audit_due",
  "channel_pending_notice",
  "question",
  "correction",
  "names_replaced",
];

/** The labelled outputs' kind, counted apart from `REVIEW_KINDS`: for a caller whose whoami
 *  says it reviews some (`WhoAmI.declassifies`), on any namespace it reads whole. */
export const LABELLED_KIND = "labelled_output";

/** The most kinds one namespace.worklist call names (`kinds`' bound), on a replica a release
 *  behind too, so the counts are read in calls of at most this many. */
export const KINDS_PER_READ = 20;

/** One kind's count: its decisions, whether the count is a floor, and the role that settles
 *  one. The decisions are the open conflicts (`open_conflicts`: two conflicted rows that
 *  name each other are one conflict), the changed upstreams and the replaced decisions
 *  (`groups_total`), else the rows (`total`); a server a release behind sends no
 *  `open_conflicts`, so there its conflicted rows count. */
export interface KindCount {
  n: number;
  capped: boolean;
  settleRole: string;
}

export interface ReviewWork {
  counts: Record<string, KindCount>;
  /** The kinds not shown to the caller's role: nothing says whether any waits. */
  hidden: string[];
  /** The kinds whose count is not known: the read failed, or the server does not know the
   *  kind. */
  unknown: string[];
}

interface Answer {
  kinds?: {
    kind: string;
    total: number;
    capped?: boolean;
    groups_total?: number | null;
    open_conflicts?: number | null;
    settle_role?: string;
  }[];
  not_listed?: { kind: string; cause: string }[];
  unknown_kinds?: string[];
  degraded?: string[];
}

/** Ownership and reviewer checks can fail independently on a successful worklist or queue read. */
export function decisionCheckFailed(notes: string[] | undefined, kind?: string): boolean {
  return !!notes?.some(
    (note) =>
      (note.startsWith("decision_people: person_unread") &&
        (!kind ||
          kind === "decision_owner_inactive" ||
          kind === "decision_owner_unadmitted" ||
          kind === "discussion_decision")) ||
      (note.startsWith("decision_people: owners_unjudged") && (!kind || kind === "decision_owner_unadmitted")) ||
      (note.startsWith("decision_trust: reviewers_unread") && (!kind || kind === "discussion_decision")),
  );
}

/** A split read can return counts and restrictions from one part. Reject it
 * so the next reader tries again instead of reusing a partial response. */
export class PartialWorklist extends Error {
  constructor(
    readonly partial: ReviewWork,
    cause: unknown,
  ) {
    super("Some queue counts are unavailable.", { cause });
  }
}

export function accessRefused(error: unknown) {
  return error instanceof ApiError && (error.status === 401 || error.status === 403);
}

/** The counts of `kinds`, every Review queue kind unless given, read in parallel calls of
 *  at most `KINDS_PER_READ` kinds; one failed call fails the read. `fresh` reads them with
 *  sequential consistency, so a count asked right after a decision holds it whichever
 *  replica answers. A server a release behind ignores it. */
export async function readReviewWork(
  id: Pick<Identity, "org" | "namespace">,
  opts: { fresh?: boolean } = {},
  kinds: readonly string[] = REVIEW_KINDS,
): Promise<ReviewWork> {
  const reads: Promise<Answer>[] = [];
  const failures: unknown[] = [];
  for (let at = 0; at < kinds.length; at += KINDS_PER_READ) {
    const part = kinds.slice(at, at + KINDS_PER_READ);
    reads.push(
      post<Answer>("/v1/namespace.worklist", {
        org: id.org,
        namespace: id.namespace,
        kinds: part,
        count_only: true,
        fresh: opts.fresh || undefined,
      }).catch((error: unknown) => {
        // Refuse immediately even if a different part is still pending or already failed.
        if (accessRefused(error)) throw error;
        failures.push(error);
        return { unknown_kinds: part };
      }),
    );
  }
  const work = worklistCounts(await Promise.all(reads));
  if (!failures.length) return work;
  if (work.hidden.length || Object.keys(work.counts).length) throw new PartialWorklist(work, failures[0]);
  throw failures[0];
}

function worklistCounts(answers: Answer[]): ReviewWork {
  const counts: Record<string, KindCount> = {};
  const hidden: string[] = [];
  const unknown: string[] = [];
  for (const answer of answers) {
    for (const k of answer.kinds ?? []) {
      if (decisionCheckFailed(answer.degraded, k.kind)) {
        unknown.push(k.kind);
        continue;
      }
      counts[k.kind] = {
        n: k.open_conflicts ?? k.groups_total ?? k.total,
        capped: !!k.capped,
        settleRole: k.settle_role ?? "",
      };
    }
    for (const k of answer.not_listed ?? []) (k.cause === "role" ? hidden : unknown).push(k.kind);
  }
  // Then the kinds a server does not know, after every kind whose read failed.
  return { counts, hidden, unknown: [...unknown, ...answers.flatMap((a) => a.unknown_kinds ?? [])] };
}

/** Whether `role` settles a kind whose settling role is `settleRole`: a role an op can ask
 *  for (`isMinRole`). Any other word the server sends settles nothing. */
export function settles(role: HeldRole | null, settleRole: string): boolean {
  return isMinRole(settleRole) && allows(settleRole, role);
}

/** What the badge counts: the decisions of every kind `role` settles. A role that settles
 *  none counts 0. */
export function reviewBadge(work: ReviewWork, role: HeldRole | null): number {
  return Object.values(work.counts).reduce((n, k) => n + (settles(role, k.settleRole) ? k.n : 0), 0);
}

/** The badge's name and tooltip: the Review queue's tabs count every kind, the badge only
 *  what the caller's role settles. */
export function reviewBadgeLabel(n: number): string {
  return `${n} item${n === 1 ? "" : "s"} you can decide`;
}
